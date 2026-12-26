"""Low-delay Chromecast mirroring using the Cast Streaming protocol.

Frames travel over UDP as encrypted RTP with Cast's own header. The TV answers
with RTCP feedback that acknowledges frames and lists packets to send again.
"""

from collections import deque
import ctypes
import ctypes.util
import errno
import logging
import os
import secrets
import select
import socket
import struct
import subprocess
import time

from cast import chromecast

log = logging.getLogger("mirroring")

MIRRORING_APP = "0F5096E8"
WEBRTC = "urn:x-cast:com.google.cast.webrtc"
DEFAULT_DELAY = 200  # Milliseconds from capture to display.
AUDIO_TYPE, VIDEO_TYPE = 127, 96  # Android TV expects these for every codec.
AUDIO_RATE, VIDEO_RATE = 48000, 90000
PAYLOAD = 1400
MAX_UNACKED = 100  # The protocol cannot express a gap of more than 120 frames.
MAX_LATE = 0.5  # Seconds without delivery before skipping to the next keyframe.
REPORT_INTERVAL = 0.5
BURST_INTERVAL = 0.004
BURST_PACKETS = 16  # About 45 Mbit/s, so keyframes do not flood the Wi-Fi queue.
NTP_EPOCH = 2208988800


class Cipher:
    """AES-128-CTR from the OpenSSL library that Python's ssl module needs anyway."""

    def __init__(self):
        name = ctypes.util.find_library("crypto")
        if not name:
            raise RuntimeError("OpenSSL's libcrypto was not found. Try --buffered.")
        lib = self.lib = ctypes.CDLL(name)
        pointer, data, number = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
        for function, result, arguments in (
                ("EVP_CIPHER_CTX_new", pointer, []),
                ("EVP_CIPHER_CTX_free", None, [pointer]),
                ("EVP_aes_128_ctr", pointer, []),
                ("EVP_EncryptInit_ex", number, [pointer, pointer, pointer, data, data]),
                ("EVP_EncryptUpdate", number, [pointer, data, ctypes.POINTER(number), data, number])):
            getattr(lib, function).restype = result
            getattr(lib, function).argtypes = arguments
        self.key = secrets.token_bytes(16)
        self.mask = secrets.token_bytes(16)

    def encrypt(self, frame_id, data):
        nonce = bytes(a ^ b for a, b in zip(struct.pack(">8xI4x", frame_id & 0xFFFFFFFF), self.mask))
        output = ctypes.create_string_buffer(len(data) + 16)
        size = ctypes.c_int()
        context = self.lib.EVP_CIPHER_CTX_new()
        try:
            if not (context
                    and self.lib.EVP_EncryptInit_ex(context, self.lib.EVP_aes_128_ctr(), None,
                                                    self.key, nonce)
                    and self.lib.EVP_EncryptUpdate(context, output, ctypes.byref(size),
                                                   data, len(data))):
                raise RuntimeError("OpenSSL could not encrypt the stream. Try --buffered.")
        finally:
            self.lib.EVP_CIPHER_CTX_free(context)
        return output.raw[:size.value]


class VideoReader:
    """Split FLV into H.264 frames. Its length prefixes end each frame without delay."""

    def __init__(self):
        self.buffer = bytearray()
        self.header = False
        self.parameters = b""

    def feed(self, data):
        """Yield (seconds, is_keyframe, Annex B data)."""
        self.buffer += data
        if not self.header:
            if len(self.buffer) < 13:
                return
            del self.buffer[:13]
            self.header = True
        while len(self.buffer) >= 11:
            size = int.from_bytes(self.buffer[1:4], "big")
            if len(self.buffer) < size + 15:
                return
            kind = self.buffer[0]
            stamp = int.from_bytes(self.buffer[4:7], "big") | self.buffer[7] << 24
            body = bytes(self.buffer[11:11 + size])
            del self.buffer[:size + 15]
            if kind != 9 or size < 5 or body[0] & 15 != 7:
                continue
            if body[1] == 0:
                self.parameters = parameter_sets(body[5:])
            elif body[1] == 1:
                key = body[0] >> 4 == 1
                units = b"".join(b"\0\0\0\1" + unit for unit in split_units(body[5:]))
                yield stamp / 1000, key, (self.parameters if key else b"") + units


def split_units(data):
    position = 0
    while position + 4 <= len(data):
        size = int.from_bytes(data[position:position + 4], "big")
        yield data[position + 4:position + 4 + size]
        position += 4 + size


def parameter_sets(record):
    """Convert the SPS and PPS of an avcC record to Annex B."""
    result, position = b"", 5
    for mask in (31, 255):
        count = record[position] & mask
        position += 1
        for _ in range(count):
            size = int.from_bytes(record[position:position + 2], "big")
            result += b"\0\0\0\1" + record[position + 2:position + 2 + size]
            position += 2 + size
    return result


class AudioReader:
    """Split Ogg into Opus packets of a fixed duration."""

    DURATION = 0.01

    def __init__(self):
        self.buffer = bytearray()
        self.packet = b""
        self.count = 0

    def feed(self, data):
        self.buffer += data
        while len(self.buffer) >= 27:
            if self.buffer[:4] != b"OggS":
                raise RuntimeError("Unexpected audio data from FFmpeg")
            segments = self.buffer[26]
            sizes = bytes(self.buffer[27:27 + segments])
            total = 27 + segments + sum(sizes)
            if len(sizes) < segments or len(self.buffer) < total:
                return
            position = 27 + segments
            for size in sizes:
                self.packet += self.buffer[position:position + size]
                position += size
                if size < 255:
                    packet, self.packet = self.packet, b""
                    if not packet.startswith((b"OpusHead", b"OpusTags")):
                        yield self.count * self.DURATION, True, packet
                        self.count += 1
            del self.buffer[:total]


def transmit(sock, data):
    """Return False if the packet has to wait for room in the network queue."""
    try:
        sock.send(data)
    except ConnectionRefusedError:
        pass  # The TV closed its port. The control channel will say why.
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.ENOBUFS):
            return False
        raise
    return True


class Frame:
    def __init__(self, number, packets, captured):
        self.number = number
        self.packets = packets
        self.captured = captured
        self.sent = [None] * len(packets)
        self.requested = set()


class Stream:
    """Packetize one encoder's output and track what the TV has received."""

    def __init__(self, command, reader, kind, rate, video):
        self.command = command
        self.reader = reader
        self.kind = kind
        self.rate = rate
        self.video = video
        self.cipher = Cipher()
        # Lower numbers have priority on receivers that care.
        self.ssrc = secrets.randbelow(50000) + (50001 if video else 1)
        self.receiver_ssrc = None
        self.process = None
        self.base = None
        self.next_id = 0
        self.checkpoint = -1
        self.sequence = secrets.randbelow(65536)
        self.frames = {}
        self.queue = deque()
        self.packets = self.octets = self.resent = self.dropped = 0
        self.skipping = False
        self.resume = 0  # Frames before this one were given up on.
        self.reported = 0.0
        self.round_trip = 0.02

    def start(self):
        # Handle Ctrl+C in xcast rather than in FFmpeg.
        self.process = subprocess.Popen(self.command, stdout=subprocess.PIPE, start_new_session=True)
        os.set_blocking(self.process.stdout.fileno(), False)

    def read(self):
        """Queue every frame the encoder has finished."""
        now = time.monotonic()
        while True:
            try:
                data = os.read(self.process.stdout.fileno(), 1 << 18)
            except BlockingIOError:
                return
            if not data:
                raise RuntimeError(f"FFmpeg exited ({self.process.wait()}). See the encoder output above.")
            for stamp, key, frame in self.reader.feed(data):
                self.add(stamp, key, frame, now)

    def add(self, stamp, key, data, now):
        # The least delayed frame so far gives the best estimate of capture time.
        self.base = now - stamp if self.base is None else min(self.base, now - stamp)
        waiting = self.next_id - 1 - self.checkpoint
        if self.video:
            late = any(now - frame.captured > MAX_LATE
                       for number, frame in self.frames.items() if number >= self.resume)
            if key:
                if late or self.skipping:
                    # The TV can jump to a keyframe, so stop sending what precedes it.
                    self.resume = self.next_id
                    self.queue.clear()
                self.skipping = False
            elif late:
                self.skipping = True
        if waiting >= MAX_UNACKED or self.skipping:
            self.skipping = self.video
            self.dropped += 1
            return
        number = self.next_id
        self.next_id += 1
        data = self.cipher.encrypt(number, data)
        chunks = [data[i:i + PAYLOAD] for i in range(0, len(data), PAYLOAD)] or [b""]
        reference = number if key else number - 1
        timestamp = round(stamp * self.rate) & 0xFFFFFFFF
        packets = []
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            packets.append((
                bytes((0x80, self.kind | (0x80 if last else 0))),
                struct.pack(">IIBBHHB", timestamp, self.ssrc, 0xC0 if key else 0x40,
                            number & 255, index, len(chunks) - 1, reference & 255) + chunk))
        frame = self.frames[number] = Frame(number, packets, now)
        self.queue.extend((frame, index) for index in range(len(packets)))

    def send(self, sock, limit):
        """Send up to `limit` packets and return how many were sent."""
        count = 0
        while self.queue and count < limit:
            frame, index = self.queue[0]
            if frame.number in self.frames and index < len(frame.packets):
                head, tail = frame.packets[index]
                if not transmit(sock, head + self.sequence.to_bytes(2, "big") + tail):
                    break
                self.sequence = (self.sequence + 1) & 0xFFFF
                self.packets += 1
                self.octets += len(tail)
                self.resent += frame.sent[index] is not None
                frame.sent[index] = time.monotonic()
                frame.requested.discard(index)
                count += 1
            self.queue.popleft()
        return count

    def report(self, sock, now):
        """Tell the TV which RTP timestamp belongs to the current time."""
        if self.base is None or now - self.reported < REPORT_INTERVAL:
            return
        self.reported = now
        ntp = int((time.time() + NTP_EPOCH) * (1 << 32))
        timestamp = round((now - self.base) * self.rate) & 0xFFFFFFFF
        transmit(sock, struct.pack(">BBHIQIII", 0x80, 200, 6, self.ssrc, ntp & (1 << 64) - 1, timestamp,
                                   self.packets & 0xFFFFFFFF, self.octets & 0xFFFFFFFF))

    def acknowledge(self, checkpoint, received):
        for number in [n for n in self.frames if n <= checkpoint or n in received]:
            del self.frames[number]
        self.checkpoint = max(self.checkpoint, checkpoint)

    def feedback(self, payload, now):
        """Handle a Cast feedback message. Return the TV's playout delay in ms."""
        if len(payload) < 16 or payload[8:12] != b"CAST":
            return None
        low, losses, delay = struct.unpack_from(">BBH", payload, 12)
        latest = self.next_id - 1
        checkpoint = latest - ((latest - low) & 255)
        if checkpoint < self.checkpoint:
            return delay
        position = 16 + 4 * losses
        received = set()
        if payload[position:position + 4] == b"CST2" and len(payload) >= position + 6:
            bits = payload[position + 6:position + 6 + payload[position + 5]]
            received = {checkpoint + 2 + 8 * i + bit
                        for i, byte in enumerate(bits) for bit in range(8) if byte >> bit & 1}
        self.acknowledge(checkpoint, received)
        again = []
        for offset in range(16, min(position, len(payload) - 3), 4):
            low, packet, bits = struct.unpack_from(">BHB", payload, offset)
            frame = self.frames.get(checkpoint + 1 + ((low - checkpoint - 1) & 255))
            if not frame or frame.number < self.resume:
                continue
            if packet == 0xFFFF:
                wanted = range(len(frame.packets))
            else:
                wanted = [packet] + [packet + 1 + bit for bit in range(8) if bits >> bit & 1]
            for index in wanted:
                # Skip packets still queued or too recent for the TV to have seen.
                if (index < len(frame.packets) and frame.sent[index] and index not in frame.requested
                        and now - frame.sent[index] > max(self.round_trip * 1.5, 0.015)):
                    frame.requested.add(index)
                    again.append((frame, index))
        self.queue.extendleft(reversed(again))
        return delay

    def stop(self):
        if self.process:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process.stdout.close()


class Session:
    def __init__(self, channel, app, streams, delay):
        self.channel = channel
        self.app = app
        self.streams = streams
        self.delay = delay
        self.sock = None
        self.heard = None

    def offer(self, mode, bit_rate):
        described = []
        for index, stream in enumerate(self.streams):
            item = {
                "index": index, "type": "video_source" if stream.video else "audio_source",
                "codecName": "h264" if stream.video else "opus", "rtpProfile": "cast",
                "rtpPayloadType": stream.kind, "ssrc": stream.ssrc, "targetDelay": self.delay,
                "aesKey": stream.cipher.key.hex(), "aesIvMask": stream.cipher.mask.hex(),
                "timeBase": f"1/{stream.rate}", "receiverRtcpEventLog": False,
                "channels": 1 if stream.video else 2, "codecParameter": "",
            }
            if stream.video:
                item.update(maxFrameRate=f"{mode.fps}000/1000", maxBitRate=bit_rate,
                            profile="high", level="4" if mode.height == 1080 else "3.1",
                            protection="", errorRecoveryMode="castv2",
                            resolutions=[{"width": mode.width, "height": mode.height}])
            else:
                item["bitRate"] = 128000
            described.append(item)
        number = secrets.randbelow(1 << 20) + 1
        self.channel.answer = None
        self.channel.send(WEBRTC, {"type": "OFFER", "seqNum": number, "offer": {
            "castMode": "mirroring", "receiverGetStatus": True, "supportedStreams": described,
        }}, self.app.transport)
        deadline = time.monotonic() + 15
        while not self.channel.answer or self.channel.answer.get("seqNum") != number:
            self.app.check()
            if time.monotonic() >= deadline:
                raise TimeoutError("The TV did not answer the mirroring request. Try --buffered.")
            self.channel.pump(0.1)
        self.accept(self.channel.answer)

    def accept(self, message):
        answer = message.get("answer") or {}
        if message.get("result") != "ok" or not answer.get("udpPort"):
            reason = (message.get("error") or {}).get("description") or "no reason given"
            raise RuntimeError(f"The TV refused mirroring ({reason}). Try --buffered.")
        accepted = []
        for index, ssrc in zip(answer.get("sendIndexes", []), answer.get("ssrcs", [])):
            if 0 <= index < len(self.streams):
                self.streams[index].receiver_ssrc = ssrc
                accepted.append(self.streams[index])
        if not any(stream.video for stream in accepted):
            raise RuntimeError("The TV does not accept this video format. Try --buffered.")
        if len(accepted) < len(self.streams):
            print("Warning: the TV accepted the picture but not the sound.")
        self.streams = accepted
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        self.sock.connect((self.channel.sock.getpeername()[0], answer["udpPort"]))
        self.sock.setblocking(False)

    def receive(self):
        while True:
            try:
                data = self.sock.recv(2048)
            except (BlockingIOError, ConnectionRefusedError):
                return
            self.heard = now = time.monotonic()
            while len(data) >= 8:
                count, kind, size = data[0] & 31, data[1], 4 * int.from_bytes(data[2:4], "big")
                payload, data = data[4:4 + size], data[4 + size:]
                if len(payload) == size:
                    self.control(kind, count, payload, now)

    def control(self, kind, count, payload, now):
        author = int.from_bytes(payload[:4], "big")
        stream = next((s for s in self.streams if s.receiver_ssrc == author), None)
        if not stream:
            return
        if kind == 206 and count == 15:
            delay = stream.feedback(payload, now)
            if delay and stream.video:
                self.delay = delay
        elif kind == 206 and count == 1:
            # The next keyframe is at most a second away.
            log.debug("The TV asked for a keyframe")
        elif kind == 201 and count and len(payload) >= 28:
            last, held = struct.unpack_from(">II", payload, 20)
            if last:
                middle = int((time.time() + NTP_EPOCH) * 65536) & 0xFFFFFFFF
                measured = ((middle - last - held) & 0xFFFFFFFF) / 65536
                if measured < 2:
                    stream.round_trip += (measured - stream.round_trip) / 8

    def run(self):
        for stream in self.streams:
            stream.start()
        self.heard = started = time.monotonic()
        pipes = {stream.process.stdout: stream for stream in self.streams}
        checked = logged = burst = 0.0
        while True:
            now = time.monotonic()
            pending = any(stream.queue for stream in self.streams)
            wait = max(burst + BURST_INTERVAL - now, 0) if pending else 0.05
            ready, _, _ = select.select([self.sock, self.channel.sock, *pipes], [], [], wait)
            if self.sock in ready:
                self.receive()
            for pipe in ready:
                if pipe in pipes:
                    pipes[pipe].read()
            now = time.monotonic()
            for stream in self.streams:
                stream.report(self.sock, now)
            if now - burst >= BURST_INTERVAL:
                burst = now
                left = BURST_PACKETS
                for stream in self.streams:  # Audio comes first and is tiny.
                    left -= stream.send(self.sock, left)
            if self.channel.sock in ready or now - checked >= 0.5:
                checked = now
                self.channel.pump()
                self.app.check()
                if now - self.heard > 10:
                    raise RuntimeError("The TV stopped responding to the stream. Try --buffered.")
            if now - logged >= 2:
                logged = now
                for stream in self.streams:
                    log.debug("%5.1fs %s frames %d, waiting %d, resent %d of %d, dropped %d, "
                              "round trip %.0f ms, delay %d ms", now - started,
                              "video" if stream.video else "audio", stream.next_id,
                              len(stream.frames), stream.resent, stream.packets, stream.dropped,
                              stream.round_trip * 1000, self.delay)

    def close(self):
        for stream in self.streams:
            stream.stop()
        if self.sock:
            self.sock.close()


def mirror(tv, mode, video, audio, bit_rate, delay=DEFAULT_DELAY):
    """Mirror until stopped. `video` writes FLV and `audio`, if any, writes Ogg Opus."""
    streams = [Stream(audio, AudioReader(), AUDIO_TYPE, AUDIO_RATE, False)] if audio else []
    streams.append(Stream(video, VideoReader(), VIDEO_TYPE, VIDEO_RATE, True))
    channel = chromecast.Channel(tv.host, tv.port)
    app = chromecast.App(channel, MIRRORING_APP)
    session = Session(channel, app, streams, delay)
    try:
        print(f"Connecting to {tv.name!r} ({tv.host})")
        app.launch()
        session.offer(mode, bit_rate)
        print(f"Mirroring {mode.width}x{mode.height} with {session.delay} ms delay. Press Ctrl+C to stop.")
        session.run()
    finally:
        try:
            session.close()
            app.stop()
        finally:
            channel.close()
