"""Wi-Fi Display 1.0 source. RTSP runs in both directions on one TCP stream."""

from dataclasses import dataclass
from ipaddress import IPv4Address
import logging
import re
import secrets
import select
import socket
import time

LOG = logging.getLogger("rtsp")
URI = "rtsp://localhost/wfd1.0"
PUBLIC = "org.wfa.wfd1.0, SETUP, PLAY, PAUSE, TEARDOWN, GET_PARAMETER, SET_PARAMETER"
# Only request features we can negotiate. In particular, do not initiate HDCP.
QUERY = "wfd_video_formats\r\nwfd_audio_codecs\r\nwfd_client_rtp_ports\r\n"


@dataclass(frozen=True)
class Mode:
    width: int
    height: int
    fps: int
    cea: int
    level: int
    profile: int

    @property
    def description(self):
        return f"{self.width}x{self.height} at {self.fps} fps"

    @property
    def video_formats(self):
        return (f"00 00 {self.profile:02X} {self.level:02X} {self.cea:08X} "
                "00000000 00000000 00 0000 0000 00 none none")


def choose_mode(video, full_hd):
    # First descriptor has two extra fields (native display, preferred mode).
    descriptors = []
    for i, entry in enumerate(video.split(",")):
        fields = entry.split()[2 if i == 0 else 0:]
        if len(fields) < 3:
            continue
        descriptors.append(tuple(int(s, 16) for s in fields[:3]))

    # Wi-Fi Display CEA bits and minimum H.264 levels for progressive video.
    modes = []
    if full_hd:
        modes.extend([(1920, 1080, 30, 1 << 7, 4), (1920, 1080, 25, 1 << 12, 4),
                      (1920, 1080, 24, 1 << 16, 4)])
    modes.extend([(1280, 720, 30, 1 << 5, 1), (1280, 720, 25, 1 << 10, 1),
                  (640, 480, 60, 1, 1)])
    for width, height, fps, bit, level in modes:
        # Prefer High for better compression at Full HD, retaining Baseline fallback.
        for profile in ((2, 1) if height == 1080 else (1, 2)):
            for profiles, maximum, cea in descriptors:
                if profiles & profile and maximum >= level and cea & bit:
                    return Mode(width, height, fps, bit, level, profile)
    raise RuntimeError(f"No compatible H.264 CEA mode in {video!r}")


def negotiate(body, local, full_hd, audio):
    params = {}
    for line in body.splitlines():
        name, _, value = line.partition(":")
        params[name.strip().lower()] = value.strip()
    mode = choose_mode(params.get("wfd_video_formats", ""), full_hd)
    ports = params.get("wfd_client_rtp_ports", "")
    match = re.match(r"RTP/AVP/UDP;unicast\s+(\d{1,5})\s+", ports, re.I)
    if not match or not 1 <= int(match[1]) <= 65534:
        raise RuntimeError(f"Expected a UDP unicast RTP port, got {ports!r}")
    port = int(match[1])
    codecs = params.get("wfd_audio_codecs", "")
    aac = re.search(r"\bAAC\s+([0-9a-f]+)\b", codecs, re.I)
    if audio and not (aac and int(aac[1], 16) & 1):
        raise RuntimeError("TV did not offer stereo AAC. Retry without --audio.")
    # Video-only sessions omit the audio parameter entirely in M4.
    audio_param = "wfd_audio_codecs: AAC 00000001 00\r\n" if audio else ""
    selection = (
        f"wfd_video_formats: {mode.video_formats}\r\n{audio_param}"
        f"wfd_presentation_URL: rtsp://{local}/wfd1.0/streamid=0 none\r\n"
        f"wfd_client_rtp_ports: RTP/AVP/UDP;unicast {port} 0 mode=play\r\n"
    )
    return mode, port, selection


class Wire:
    """Frame RTSP even when TCP splits a message or coalesces multiple messages."""

    def __init__(self, sock, check):
        self.sock = sock
        self.sock.settimeout(3)
        self.check = check
        self.buffer = bytearray()

    def send(self, line, seq, body="", **headers):
        headers["CSeq"] = seq
        if body:
            headers["Content-Type"] = "text/parameters"
            headers["Content-Length"] = len(body.encode("ascii"))
        elif line.startswith("GET_PARAMETER "):
            headers["Content-Length"] = 0
        message = line + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        LOG.debug(">> %s %r", line, (headers, body))
        self.sock.sendall((message + "\r\n" + body).encode("ascii"))

    def fill(self, deadline):
        while True:
            self.check()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Timed out waiting for RTSP")
            if select.select([self.sock], [], [], min(left, 0.3))[0]:
                chunk = self.sock.recv(8192)
                if not chunk:
                    raise ConnectionError("TV closed RTSP")
                self.buffer.extend(chunk)
                return

    def read(self, deadline):
        while b"\r\n\r\n" not in self.buffer:
            if len(self.buffer) > 16384:
                raise ValueError("RTSP headers too large")
            self.fill(deadline)
        raw, _, remainder = self.buffer.partition(b"\r\n\r\n")
        lines = raw.decode("ascii", "replace").split("\r\n")
        headers = {}
        for header in lines[1:]:
            key, sep, value = header.partition(":")
            key = key.lower().strip()
            if not sep or key in headers:
                raise ValueError("Malformed or duplicate RTSP header")
            headers[key] = value.strip()
        if not re.fullmatch("[0-9]{1,10}", headers.get("cseq", "")):
            raise ValueError("Missing or invalid CSeq")
        size = int(headers.get("content-length", 0))
        if not 0 <= size <= 65536:
            raise ValueError("Invalid RTSP body size")
        self.buffer = remainder
        while len(self.buffer) < size:
            self.fill(deadline)
        body = self.buffer[:size].decode("ascii", "replace")
        del self.buffer[:size]
        LOG.debug("<< %r", (lines[0], headers, body))
        return lines[0], headers, body


def accept_tv(listener, local, check):
    # The TV may call back during DHCP, before libnm reports activation.
    # Only service a connection to this group's address from its subnet.
    deadline = time.monotonic() + 40
    listener.settimeout(0.3)
    while time.monotonic() < deadline:
        check()
        try:
            sock, (peer, _) = listener.accept()
        except socket.timeout:
            continue
        if (sock.getsockname()[0] == str(local.ip) and IPv4Address(peer) in local.network
                and peer != str(local.ip)):
            return sock
        sock.close()
    raise TimeoutError("No RTSP callback. Check inbound TCP 7236 on the Wi-Fi Direct interface.")


class Session:
    def __init__(self, sock, media, check, full_hd=True):
        self.media = media
        self.local = sock.getsockname()[0]
        self.peer = sock.getpeername()[0]
        def check_stream():
            check()
            media.check()

        self.wire = Wire(sock, check_stream)
        self.full_hd = full_hd
        self.seq = 0
        self.session = str(secrets.randbelow(2**31 - 1) + 1)
        self.options = self.setup = self.played = self.done = False
        self.mode = None

    def transaction(self, method, body="", **headers):
        self.seq += 1
        uri = "*" if method == "OPTIONS" else URI
        self.wire.send(f"{method} {uri} RTSP/1.0", self.seq, body, **headers)
        deadline = time.monotonic() + 12
        while not self.done:
            line, fields, data = self.wire.read(deadline)
            if not line.startswith("RTSP/"):
                self.request(line, fields, data)
                continue
            if fields["cseq"] != str(self.seq) or not line.startswith("RTSP/1.0 200"):
                raise RuntimeError(f"Unexpected reply to {method} #{self.seq}: {line!r}")
            return data
        return ""

    def request(self, line, headers, body):
        method = line.partition(" ")[0]
        seq = headers["cseq"]

        def reply(status="200 OK", **extra):
            self.wire.send("RTSP/1.0 " + status, seq, **extra)

        if method == "OPTIONS":
            reply(Public=PUBLIC)
            self.options = True
        elif method == "SETUP" and self.mode and not self.setup:
            transport = headers.get("transport", "")
            match = re.search(r"\bclient_port=(\d{1,5})(?:-(\d{1,5}))?", transport, re.I)
            if ("TCP" in transport.upper() or "MULTICAST" in transport.upper()
                    or not match or not 1 <= int(match[1]) <= 65534):
                reply("461 Unsupported Transport")
                raise RuntimeError(f"Unsupported transport {transport!r}")
            self.port = int(match[1])
            server = self.media.reserve(self.local)
            ports = f"client_port={self.port};server_port={server}"
            if match[2]:
                if int(match[2]) != self.port + 1:
                    reply("461 Unsupported Transport")
                    raise RuntimeError("Expected consecutive RTP and RTCP ports")
                ports = f"client_port={self.port}-{self.port+1};server_port={server}-{server+1}"
            reply(Session=self.session + ";timeout=30", Transport="RTP/AVP/UDP;unicast;" + ports)
            self.setup = True
        elif headers.get("session", self.session).split(";")[0] != self.session:
            reply("454 Session Not Found")
        elif method == "TEARDOWN":
            reply(Session=self.session)
            self.done = True
        elif method in ("GET_PARAMETER", "SET_PARAMETER"):
            # Periodic IDR frames provide recovery within one second.
            reply(**({"Session": self.session} if self.setup else {}))
            if "wfd_trigger_method: TEARDOWN" in body:
                self.done = True
        elif method == "PLAY" and self.setup:
            reply(Session=self.session)
            self.media.start(self.mode, self.peer, self.port)
            self.played = True
        elif method == "PAUSE" and self.played:
            self.media.stop()
            reply(Session=self.session)
        else:
            reply("455 Method Not Valid in This State")

    def run(self):
        try:
            self.negotiate_and_stream()
        except KeyboardInterrupt:
            # Stop capture immediately, then ask the sink for a clean M8 teardown.
            self.media.stop()
            if self.setup and not self.done:
                try:
                    self.wire.send(f"SET_PARAMETER {URI} RTSP/1.0", self.seq + 1,
                                   "wfd_trigger_method: TEARDOWN\r\n", Session=self.session)
                    deadline = time.monotonic() + 1.5
                    while not self.done:
                        line, headers, body = self.wire.read(deadline)
                        if line.startswith("TEARDOWN "):
                            self.request(line, headers, body)
                except (OSError, ValueError, RuntimeError):
                    pass  # Peer or link may already have disappeared.
            raise

    def negotiate_and_stream(self):
        # M1/M2 are independent OPTIONS exchanges and can cross on the wire.
        print(f"Negotiating Miracast with {self.peer} ...")
        self.transaction("OPTIONS", Require="org.wfa.wfd1.0")
        deadline = time.monotonic() + 12
        while not self.options and not self.done:
            self.request(*self.wire.read(deadline))
        if self.done:
            return
        caps = self.transaction("GET_PARAMETER", QUERY)
        if self.done:
            return
        self.mode, self.port, selection = negotiate(caps, self.local, self.full_hd, self.media.audio)
        print(f"Selected {self.mode.description}")
        self.transaction("SET_PARAMETER", selection)
        if self.done:
            return
        self.transaction("SET_PARAMETER", "wfd_trigger_method: SETUP\r\n")
        deadline = time.monotonic() + 25
        while not self.played and not self.done:
            self.request(*self.wire.read(deadline))
        while not self.done:
            # Send M16 even if the receiver sends requests of its own.
            due = time.monotonic() + 15
            while not self.done and time.monotonic() < due:
                self.wire.check()
                if self.wire.buffer or select.select([self.wire.sock], [], [], 0.3)[0]:
                    self.request(*self.wire.read(time.monotonic() + 5))
            if not self.done:
                self.transaction("GET_PARAMETER", Session=self.session)
