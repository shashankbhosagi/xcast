"""Cast Streaming units and a synthetic receiver on a lossy link. Loopback only."""

import json
import socket
import struct
import subprocess
import time
import unittest
from unittest.mock import MagicMock, patch

from cast import chromecast, media, mirroring
from tests import test_chromecast


def decrypt(stream_offer, frame_id, data):
    cipher = mirroring.Cipher()
    cipher.key = bytes.fromhex(stream_offer["aesKey"])
    cipher.mask = bytes.fromhex(stream_offer["aesIvMask"])
    return cipher.encrypt(frame_id, data)  # CTR mode is its own inverse.


class TestUnits(unittest.TestCase):
    def test_cipher_matches_openssl(self):
        cipher = mirroring.Cipher()
        cipher.key, cipher.mask = bytes(range(16)), bytes(range(16, 32))
        nonce = bytearray(cipher.mask)
        for i, byte in enumerate((0x01, 0x02, 0x03, 0x04)):
            nonce[8 + i] ^= byte
        data = b"frame" * 50
        expected = subprocess.run(["openssl", "enc", "-aes-128-ctr", "-K", cipher.key.hex(),
                                   "-iv", nonce.hex()], input=data, capture_output=True, check=True)
        self.assertEqual(cipher.encrypt(0x01020304, data), expected.stdout)

    def test_video_reader_handles_any_split(self):
        def tag(kind, stamp, body):
            return (bytes([kind]) + len(body).to_bytes(3, "big") + (stamp & 0xFFFFFF).to_bytes(3, "big")
                    + bytes([stamp >> 24]) + bytes(3) + body + bytes(4))
        record = b"\x01\x64\0\x28\xff\xe1\0\x02SS\x01\0\x01P"
        data = (b"FLV\x01\x01\0\0\0\x09" + bytes(4) + tag(18, 0, b"metadata")
                + tag(9, 0, b"\x17\0\0\0\0" + record)
                + tag(9, 33, b"\x17\x01\0\0\0" + b"\0\0\0\x03IDR")
                + tag(9, 1 << 24, b"\x27\x01\0\0\0" + b"\0\0\0\x01P\0\0\0\x01Q"))
        start = b"\0\0\0\1"
        expected = [(0.033, True, start + b"SS" + start + b"P" + start + b"IDR"),
                    ((1 << 24) / 1000, False, start + b"P" + start + b"Q")]
        for size in (1, 7, len(data)):
            reader = mirroring.VideoReader()
            frames = [frame for i in range(0, len(data), size) for frame in reader.feed(data[i:i + size])]
            self.assertEqual(frames, expected)

    def stream(self, frames=0, size=3000):
        stream = mirroring.Stream([], None, 96, 90000, True)
        for number in range(frames):
            stream.add(number / 30, number == 0, b"x" * size, 100 + number / 30)
        return stream

    def feedback(self, checkpoint, losses=(), acks=b""):
        body = bytes(8) + b"CAST" + struct.pack(">BBH", checkpoint & 255, len(losses), 200)
        body += b"".join(struct.pack(">BHB", *loss) for loss in losses)
        return body + (b"CST2\0" + bytes([len(acks)]) + acks if acks else b"")

    def test_feedback_resends_only_lost_packets(self):
        stream = self.stream(5)
        sock = MagicMock()
        self.assertEqual(stream.send(sock, 100), 15)
        later = time.monotonic() + 1
        # Frame 3 arrived. Frame 1 lacks packets 0 and 2, and frame 2 lacks everything.
        message = self.feedback(0, [(1, 0, 0b10), (2, 0xFFFF, 0)], b"\x02\0")
        self.assertEqual(stream.feedback(message, later), 200)
        self.assertEqual(sorted(stream.frames), [1, 2, 4])
        self.assertEqual([(f.number, i) for f, i in stream.queue], [(1, 0), (1, 2), (2, 0), (2, 1), (2, 2)])
        stream.feedback(message, later)
        self.assertEqual(len(stream.queue), 5, "a repeated request must not queue twice")
        self.assertEqual(stream.send(sock, 100), 5)
        self.assertEqual(stream.resent, 5)

    def test_frame_numbers_wrap(self):
        stream = self.stream()
        sock = MagicMock()
        for number in range(600):
            stream.add(number / 30, number == 0, b"x", 100 + number / 30)
            stream.send(sock, 10)
            stream.feedback(self.feedback(number), 100)
            self.assertEqual((stream.checkpoint, len(stream.frames)), (number, 0))

    def test_congestion_skips_to_a_keyframe(self):
        stream = self.stream(2)
        stream.add(1.0, False, b"late", 101.0)
        stream.add(1.1, False, b"late", 101.1)
        self.assertEqual((stream.next_id, stream.dropped), (2, 2))
        stream.add(1.2, True, b"key", 101.2)
        self.assertEqual([frame.number for frame, _ in stream.queue], [2])
        stream.add(1.3, False, b"next", 101.3)
        stream.add(1.4, False, b"next", 101.4)
        self.assertEqual((stream.next_id, stream.dropped), (5, 2))
        # The abandoned frames are not sent again, even on request.
        stream.send(MagicMock(), 100)
        stream.feedback(self.feedback(-1, [(0, 0xFFFF, 0), (2, 0, 0)]), time.monotonic() + 1)
        self.assertEqual([frame.number for frame, _ in stream.queue], [2])

    def test_refused_offer(self):
        session = mirroring.Session(MagicMock(), None, [self.stream()], 200)
        with self.assertRaisesRegex(RuntimeError, "refused mirroring .no codec.*--buffered"):
            session.accept({"result": "error", "error": {"description": "no codec"}})
        with self.assertRaisesRegex(RuntimeError, "video format"):
            session.accept({"result": "ok", "answer": {"udpPort": 9, "sendIndexes": [], "ssrcs": []}})


class LossyTV(test_chromecast.FakeTV):
    """Lose every seventh packet once, ask for it again, and rebuild the frames."""

    FRAMES = 40

    def other(self, message):
        if message["type"] != "OFFER":
            return
        self.offer = message["offer"]
        streams = {item["ssrc"]: item for item in self.offer["supportedStreams"]}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 << 20)
            udp.bind((test_chromecast.TV, 0))
            udp.settimeout(5)
            self.reply("t", mirroring.WEBRTC, {
                "type": "ANSWER", "seqNum": message["seqNum"], "result": "ok", "answer": {
                    "udpPort": udp.getsockname()[1], "sendIndexes": list(range(len(streams))),
                    "ssrcs": [ssrc + 1 for ssrc in streams]}})
            self.collect(udp, streams)
        self.status(0, running=False)

    def collect(self, udp, streams):
        parts = {ssrc: {} for ssrc in streams}
        self.output = {item["type"]: [] for item in streams.values()}
        self.reports, self.lost, count = set(), set(), 0
        video = next(s for s, item in streams.items() if item["type"] == "video_source")
        done = dict.fromkeys(streams, 0)
        while done[video] < self.FRAMES:
            packet, sender = udp.recvfrom(2048)
            if packet[1] == 200:
                self.reports.add(int.from_bytes(packet[4:8], "big"))
                continue
            ssrc, flags, low, index, last, _ref = struct.unpack_from(">IBBHHB", packet, 8)
            count += 1
            if count % 7 == 0 and (ssrc, low, index) not in self.lost:
                self.lost.add((ssrc, low, index))
                continue
            number = done[ssrc] + ((low - done[ssrc] + 128) & 255) - 128
            if number < done[ssrc]:
                continue
            frame = parts[ssrc].setdefault(number, [last + 1, {}])
            frame[1][index] = packet[19:]
            while (ready := parts[ssrc].get(done[ssrc])) and len(ready[1]) == ready[0]:
                data = b"".join(ready[1][i] for i in range(ready[0]))
                item = streams[ssrc]
                self.output[item["type"]].append(decrypt(item, done[ssrc], data))
                del parts[ssrc][done[ssrc]]
                done[ssrc] += 1
            missing = []
            for number in range(done[ssrc], max(parts[ssrc], default=-1) + 1):
                if number not in parts[ssrc]:
                    missing.append((number & 255, 0xFFFF, 0))
                else:
                    total, have = parts[ssrc][number]
                    end = total if number < max(parts[ssrc]) else max(have)
                    missing += [(number & 255, i, 0) for i in range(end) if i not in have]
            body = struct.pack(">II4sBBH", ssrc + 1, ssrc, b"CAST", (done[ssrc] - 1) & 255,
                               len(missing[:50]), 200)
            body += b"".join(struct.pack(">BHB", *loss) for loss in missing[:50])
            udp.sendto(struct.pack(">BBH", 0x8F, 206, len(body) // 4) + body, sender)


class TestLossyMirror(test_chromecast.TestMirror):
    # Reuse only the certificate folder and helpers from the parent.
    test_video_and_audio = test_720p_video_only = None
    test_encoder_failure_stops_the_app = test_blocked_stream_mentions_the_firewall = None

    def mirror(self, mode, audio):
        tv = LossyTV(self.folder)
        with patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "stopped on the TV"):
            mirroring.mirror(tv.receiver, mode, *media.mirror_commands(mode, None, audio), 8000000)
        tv.thread.join(5)
        if tv.error:
            raise tv.error
        self.assertTrue(tv.lost)
        self.assertEqual(len(tv.reports), 2 if audio else 1)
        self.assertIn(("receiver-0", "STOP"), tv.received)
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
             "stream=codec_name,width,height,nb_read_frames", "-of", "json", "-f", "h264", "pipe:0"],
            input=b"".join(tv.output["video_source"]), capture_output=True, timeout=10)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(json.loads(result.stdout)["streams"], [{
            "codec_name": "h264", "width": mode.width, "height": mode.height,
            "nb_read_frames": str(len(tv.output["video_source"]))}])
        return tv

    def test_full_hd_with_audio(self):
        tv = self.mirror(chromecast.FULL_HD, "tone")
        packets = tv.output["audio_source"]
        self.assertGreater(len(packets), 50)
        # Every packet holds 10 ms of stereo audio in one Opus frame.
        for packet in packets:
            self.assertEqual(packet[0] & 3, 0)
            self.assertIn(packet[0] >> 3, (14, 18, 22, 26, 30, 0, 4, 8, 12))

    def test_720p_without_audio(self):
        self.mirror(chromecast.HD, None)


if __name__ == "__main__":
    unittest.main()
