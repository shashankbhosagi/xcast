"""A synthetic Miracast sink. Uses loopback only, no display or Wi-Fi needed."""

from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Interface
import json
import socket
import subprocess
import time
import unittest

from cast import media, wfd
from tests.test_xcast import CAPS


def source(listener, audio):
    sender = media.Sender(None, audio)
    with wfd.accept_tv(listener, IPv4Interface("127.0.0.1/8"), lambda: None) as conn:
        try:
            wfd.Session(conn, sender, lambda: None).run()
        finally:
            sender.stop()


class TestLoopback(unittest.TestCase):
    def test_video(self):
        self.exchange(None, CAPS, 1920, 1080)

    def test_audio_video(self):
        self.exchange("tone", CAPS, 1920, 1080)

    def test_720p_receiver(self):
        self.exchange(None, CAPS.replace("000000A1", "00000021"), 1280, 720)

    def exchange(self, audio, caps, width, height):
        host = "127.0.0.2"
        with (socket.create_server(("127.0.0.1", 0)) as listener,
              ThreadPoolExecutor(1) as executor,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
              socket.socket() as sock):
            # Full HD keyframes arrive as a burst of UDP packets.
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
            udp.bind((host, 0))
            udp.settimeout(5)
            port = udp.getsockname()[1]
            sock.bind((host, 0))
            sock.connect(listener.getsockname())
            task = executor.submit(source, listener, audio)
            wire = wfd.Wire(sock, lambda: None)

            def receive(prefix):
                line, headers, body = wire.read(time.monotonic() + 5)
                self.assertTrue(line.startswith(prefix), line)
                return headers, body

            ok = "RTSP/1.0 200 OK"
            headers, _ = receive("OPTIONS *")
            self.assertEqual(headers["require"], "org.wfa.wfd1.0")
            # Cross the two OPTIONS requests.
            wire.send("OPTIONS * RTSP/1.0", 9)
            wire.send(ok, headers["cseq"], Public="org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER")
            self.assertEqual(receive(ok)[0]["cseq"], "9")
            headers, body = receive("GET_PARAMETER")
            self.assertIn("wfd_video_formats", body)
            wire.send(ok, headers["cseq"], caps.replace("19000", str(port)))
            headers, body = receive("SET_PARAMETER")
            self.assertIn("02 04 00000080" if height == 1080 else "01 01 00000020", body)
            url = body.split("wfd_presentation_URL: ")[1].split()[0]
            wire.send(ok, headers["cseq"])
            headers, body = receive("SET_PARAMETER")
            self.assertIn("wfd_trigger_method: SETUP", body)
            wire.send(ok, headers["cseq"])
            wire.send(f"SETUP {url} RTSP/1.0", 10,
                      Transport=f"RTP/AVP/UDP;unicast;client_port={port}")
            headers, _ = receive(ok)
            server = int(headers["transport"].split("server_port=")[1])
            session = headers["session"].split(";")[0]
            wire.send(f"PLAY {url} RTSP/1.0", 11, Session=session)
            receive(ok)

            data = bytearray()
            next_seq = None
            deadline = time.monotonic() + 6
            while True:
                self.assertLess(time.monotonic(), deadline)
                packet, addr = udp.recvfrom(2048)
                self.assertEqual(addr, ("127.0.0.1", server))
                self.assertEqual(packet[1] & 127, 33)
                seq = int.from_bytes(packet[2:4])
                if next_seq is not None:
                    self.assertEqual(seq, next_seq, "missing RTP packet")
                next_seq = (seq + 1) % 65536
                self.assertEqual(len(packet), 1328)
                self.assertEqual(packet[12::188], b"\x47" * 7)
                # Cut the sample before the next video PES start (PID 0x1011)
                # so ffmpeg never has to decode a partially received frame.
                for offset in range(12, len(packet), 188):
                    header = int.from_bytes(packet[offset + 1:offset + 3])
                    if len(data) >= 300000 and header & 0x5FFF == 0x5011:
                        break
                    data.extend(packet[offset:offset + 188])
                else:
                    continue
                break
            wire.send(f"GET_PARAMETER {url} RTSP/1.0", 12, Session=session)
            receive(ok)
            wire.send(f"TEARDOWN {url} RTSP/1.0", 13, Session=session)
            receive(ok)
            task.result(timeout=5)

        info = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height,id",
            "-of", "json", "-f", "mpegts", "pipe:0",
        ], input=data, timeout=5)
        streams = json.loads(info)["streams"]
        self.assertEqual(streams[0], {"codec_name": "h264", "width": width,
                                     "height": height, "id": "0x1011"})
        if audio:
            self.assertEqual(streams[1], {"codec_name": "aac", "id": "0x1100"})
        else:
            self.assertEqual(len(streams), 1)
        # Require an actual decoded frame, not just a valid PMT.
        frame = subprocess.check_output([
            "ffmpeg", "-v", "error", "-xerror", "-f", "mpegts", "-i", "pipe:0", "-frames:v", "1",
            "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1",
        ], input=data, timeout=5)
        self.assertEqual(len(frame), width * height * 3 // 2)
