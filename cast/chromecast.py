"""Control a Chromecast over the CASTV2 protocol and keep it close to live."""

import json
import logging
import socket
import ssl
import time

from cast import stream
from cast.wfd import Mode

log = logging.getLogger("chromecast")

MEDIA_RECEIVER = "CC1AD845"  # Google's Default Media Receiver.
CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
RECEIVER = "urn:x-cast:com.google.cast.receiver"
MEDIA = "urn:x-cast:com.google.cast.media"
SENDER_ID = "sender-xcast"
PLATFORM = "receiver-0"
MAX_MESSAGE = 1 << 20
FETCH_TIMEOUT = 15
FULL_HD = Mode(1920, 1080, 30, 128, 4, 2)  # H.264 High, level 4.0
HD = Mode(1280, 720, 30, 32, 1, 2)  # H.264 High, level 3.1


def varint(value):
    out = bytearray()
    while value > 127:
        out.append(value & 127 | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def encode(source, destination, namespace, payload):
    """Serialize a CastMessage protobuf with a UTF-8 payload."""
    body = b"\x08\x00"  # protocol_version = CASTV2_1_0
    for number, text in ((2, source), (3, destination), (4, namespace), (6, payload)):
        if number == 6:
            body += b"\x28\x00"  # payload_type = STRING
        data = text.encode()
        body += varint(number << 3 | 2) + varint(len(data)) + data
    return len(body).to_bytes(4, "big") + body


def decode(body):
    """Return source, destination, namespace and text payload of a CastMessage."""
    fields = {}
    position = 0

    def number():
        nonlocal position
        value = shift = 0
        while True:
            if position >= len(body) or shift > 63:
                raise RuntimeError("Malformed Chromecast message")
            byte = body[position]
            position += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7

    while position < len(body):
        tag = number()
        if tag & 7 == 0:
            number()
        elif tag & 7 == 2:
            size = number()
            if position + size > len(body):
                raise RuntimeError("Malformed Chromecast message")
            fields[tag >> 3] = body[position:position + size]
            position += size
        else:
            raise RuntimeError("Malformed Chromecast message")
    return tuple(fields.get(key, b"").decode("utf-8", "replace") for key in (2, 3, 4, 6))


class Channel:
    """One TLS connection. A single thread must own it and call pump() regularly."""

    def __init__(self, host, port, timeout=8):
        # Receivers present a self-signed device certificate, so there is no
        # name or public CA to verify.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((host, port), timeout)
        try:
            self.sock = context.wrap_socket(raw)
        except BaseException:
            raw.close()
            raise
        self.local = self.sock.getsockname()[0]
        self.buffer = bytearray()
        self.request_id = 0
        self.waiting = None
        self.reply = None
        self.answer = None  # Reply to a mirroring offer.
        self.peers = set()
        self.closed = set()
        self.receiver = {}
        self.media = {}
        self.media_at = 0.0
        self.heard = self.pinged = time.monotonic()
        self.connect(PLATFORM)

    def send(self, namespace, payload, destination=PLATFORM):
        if namespace != HEARTBEAT:
            log.debug("> %s %s", destination, payload)
        self.sock.settimeout(8)
        self.sock.sendall(encode(SENDER_ID, destination, namespace, json.dumps(payload)))

    def connect(self, destination):
        self.send(CONNECTION, {"type": "CONNECT", "origin": {}}, destination)
        self.peers.add(destination)

    def pump(self, wait=0.0):
        """Process incoming messages for up to `wait` seconds and keep the link alive."""
        now = time.monotonic()
        if now - self.heard > 20:
            raise RuntimeError("Chromecast stopped responding")
        if now - self.pinged >= 5:
            self.pinged = now
            self.send(HEARTBEAT, {"type": "PING"})
        self.sock.settimeout(max(wait, 0.001))
        try:
            data = self.sock.recv(65536)
        except (TimeoutError, socket.timeout, ssl.SSLWantReadError):
            return
        if not data:
            raise RuntimeError("Chromecast closed the connection")
        self.heard = time.monotonic()
        self.buffer += data
        while len(self.buffer) >= 4:
            size = int.from_bytes(self.buffer[:4], "big")
            if size > MAX_MESSAGE:
                raise RuntimeError("Oversized Chromecast message")
            if len(self.buffer) < 4 + size:
                break
            body = bytes(self.buffer[4:4 + size])
            del self.buffer[:4 + size]
            self.handle(*decode(body))

    def handle(self, source, _destination, namespace, text):
        try:
            message = json.loads(text)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if namespace == HEARTBEAT:
            if kind == "PING":
                self.send(HEARTBEAT, {"type": "PONG"}, source)
            return
        log.debug("< %s %s", source, message)
        if namespace == CONNECTION and kind == "CLOSE":
            self.closed.add(source)
        elif kind == "ANSWER":
            self.answer = message
        elif kind == "RECEIVER_STATUS":
            self.receiver = message.get("status") or {}
        elif kind == "MEDIA_STATUS" and message.get("status"):
            self.update_media(message["status"][0])
        if self.waiting and message.get("requestId") == self.waiting:
            self.reply = message

    def update_media(self, status):
        # Reloading reports the end of the old media after the new one exists.
        current, number = self.media.get("mediaSessionId", 0), status.get("mediaSessionId", 0)
        if number < current:
            return
        self.media = status if number > current else {**self.media, **status}
        self.media_at = time.monotonic()

    def notify(self, namespace, payload, destination):
        """Send a request without waiting. Its effect arrives as a status update."""
        self.request_id += 1
        self.send(namespace, {**payload, "requestId": self.request_id}, destination)

    def request(self, namespace, payload, destination=PLATFORM, timeout=15, check=lambda: None):
        self.reply = None
        self.waiting = self.request_id + 1
        self.notify(namespace, payload, destination)
        deadline = time.monotonic() + timeout
        while self.reply is None:
            check()
            if destination in self.closed:
                raise RuntimeError("The TV closed the cast session")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Chromecast did not answer {payload['type']}")
            self.pump(0.1)
        self.waiting = None
        return self.reply

    def close(self):
        try:
            for peer in self.peers - self.closed:
                self.send(CONNECTION, {"type": "CLOSE"}, peer)
        except OSError:
            pass
        finally:
            self.sock.close()


class App:
    """The receiver application showing our stream."""

    def __init__(self, channel, app_id=MEDIA_RECEIVER):
        self.channel = channel
        self.app_id = app_id
        self.session = self.transport = None

    def launch(self):
        reply = self.channel.request(RECEIVER, {"type": "LAUNCH", "appId": self.app_id}, timeout=30)
        if reply.get("type") != "RECEIVER_STATUS":
            raise RuntimeError(f"The TV refused to start casting ({reply.get('reason', reply.get('type'))})")
        deadline = time.monotonic() + 20
        while not (app := self.running()):
            if time.monotonic() >= deadline:
                raise TimeoutError("The TV did not start its cast receiver")
            self.channel.pump(0.1)
        self.session, self.transport = app["sessionId"], app["transportId"]
        self.channel.connect(self.transport)

    def running(self):
        for app in self.channel.receiver.get("applications", []):
            if app.get("appId") == self.app_id and app.get("transportId"):
                return app
        return None

    def load(self, url, content_type, check=lambda: None):
        # A receiver still busy with earlier media can cancel the first request.
        for _attempt in range(3):
            reply = self.channel.request(MEDIA, {
                "type": "LOAD", "sessionId": self.session, "autoplay": True,
                "media": {"contentId": url, "contentType": content_type, "streamType": "LIVE",
                          "metadata": {"metadataType": 0, "title": "xcast"}},
            }, self.transport, timeout=30, check=check)
            if reply.get("type") != "LOAD_CANCELLED":
                break
            self.channel.pump(1)
        if reply.get("type") != "MEDIA_STATUS":
            raise RuntimeError(f"The TV could not play the stream ({reply.get('type')})")

    def media_command(self, kind, **fields):
        self.channel.notify(MEDIA, {
            "type": kind, "mediaSessionId": self.channel.media.get("mediaSessionId"), **fields,
        }, self.transport)

    def check(self):
        """Raise once the TV has left our session, e.g. from its remote."""
        apps = self.channel.receiver.get("applications", [])
        if self.transport in self.channel.closed or all(
                app.get("sessionId") != self.session for app in apps):
            raise RuntimeError("Casting was stopped on the TV")
        media = self.channel.media
        if media.get("playerState") == "IDLE" and media.get("idleReason"):
            raise RuntimeError(f"The TV stopped playing ({media['idleReason'].lower()})")

    def stop(self):
        app = self.running()
        session = self.session or (app and app["sessionId"])
        if not session:
            return
        try:
            self.channel.request(RECEIVER, {"type": "STOP", "sessionId": session}, timeout=5)
        except (OSError, RuntimeError):
            pass


class Pace:
    """Choose a playback speed that trims buffered delay without running dry."""

    FAST = 1.1
    RESTART = 10.0

    def __init__(self):
        self.target = 1.5
        self.reset()

    def reset(self):
        self.rate = 1.0
        self.played = False

    def update(self, state, lag):
        """Return a new playback rate, "restart", or None to leave playback alone."""
        if state == "BUFFERING" and self.played:
            # The buffer ran dry, so this network needs a larger margin.
            self.target = min(self.target + 0.5, 4.0)
            self.played = False
        if state != "PLAYING":
            return None
        self.played = True
        if lag > self.RESTART:
            return "restart"
        rate = self.rate
        if lag > self.target + 0.5:
            rate = self.FAST
        elif lag <= self.target:
            rate = 1.0
        if rate == self.rate:
            return None
        self.rate = rate
        return rate


def mirror(tv, command, port=stream.HTTP_PORT):
    """Play the MP4 written by an FFmpeg command until stopped or disconnected."""
    channel = Channel(tv.host, tv.port)
    app = App(channel)
    try:
        with stream.Server(channel.local, port, tv.host, command) as server:
            try:
                print(f"Connecting to {tv.name!r} ({tv.host})")
                app.launch()
                play(channel, app, server)
            finally:
                app.stop()
    finally:
        channel.close()


def start(channel, app, server):
    """Load the stream and wait for the TV to fetch it."""
    server.started = None
    app.load(server.url, "video/mp4", server.check)
    deadline = time.monotonic() + FETCH_TIMEOUT
    while server.started is None:
        server.check()
        app.check()
        if time.monotonic() >= deadline:
            raise TimeoutError(f"The TV did not fetch the stream. Allow inbound TCP port "
                               f"{server.port} from {server.client} in your firewall.")
        channel.pump(0.1)


def play(channel, app, server):
    start(channel, app, server)
    print("Casting. The TV runs a few seconds behind. Press Ctrl+C to stop.")
    pace = Pace()
    seen = channel.media_at
    asked = time.monotonic()
    while True:
        channel.pump(0.25)
        server.check()
        app.check()
        now = time.monotonic()
        if now - asked >= 2:
            asked = now
            app.media_command("GET_STATUS")
        position = channel.media.get("currentTime") or 0
        if channel.media_at == seen or position <= 0:
            continue
        seen = channel.media_at
        state = channel.media.get("playerState")
        lag = seen - server.started - position
        log.debug("%s %.2fs behind, speed %s", state, lag, pace.rate)
        action = pace.update(state, lag)
        if action == "restart":
            # Usually a resumed pause. The TV cannot seek forward in this stream.
            print("Too far behind. Restarting the stream.")
            start(channel, app, server)
            pace.reset()
            seen = channel.media_at
        elif action:
            app.media_command("SET_PLAYBACK_RATE", playbackRate=action)
