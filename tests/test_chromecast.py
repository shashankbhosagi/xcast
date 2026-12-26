"""Chromecast units and a synthetic receiver. Uses loopback only."""

from argparse import Namespace
import json
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

from cast import chromecast, discovery, media, stream
from tests.test_install import ROOT

TV = "127.0.0.2"


def load_cli():
    import types
    module = types.ModuleType("xcast_cli")
    exec(compile((ROOT / "xcast").read_text(), "xcast", "exec"), module.__dict__)
    return module


class TestProtocol(unittest.TestCase):
    def test_round_trip(self):
        text = json.dumps({"title": "é" * 200})
        packet = chromecast.encode("a", "b", "urn:x", text)
        self.assertEqual(int.from_bytes(packet[:4], "big"), len(packet) - 4)
        self.assertEqual(chromecast.decode(packet[4:]), ("a", "b", "urn:x", text))

    def test_malformed_message(self):
        for body in (b"\x12\x05a", b"\x12", b"\x80" * 12, b"\x15aaaa"):
            with self.subTest(body=body), self.assertRaisesRegex(RuntimeError, "Malformed"):
                chromecast.decode(body)

    def test_late_status_of_replaced_media_is_ignored(self):
        channel = chromecast.Channel.__new__(chromecast.Channel)
        channel.media = {}
        channel.update_media({"mediaSessionId": 2, "playerState": "PLAYING"})
        channel.update_media({"mediaSessionId": 1, "playerState": "IDLE", "idleReason": "INTERRUPTED"})
        self.assertEqual(channel.media, {"mediaSessionId": 2, "playerState": "PLAYING"})
        channel.update_media({"mediaSessionId": 2, "currentTime": 3})
        self.assertEqual(channel.media["playerState"], "PLAYING")

    def test_pace(self):
        pace = chromecast.Pace()
        self.assertIsNone(pace.update("BUFFERING", 3))  # Initial fill.
        self.assertEqual(pace.target, 1.5)
        self.assertEqual(pace.update("PLAYING", 3), pace.FAST)
        self.assertIsNone(pace.update("PLAYING", 1.8))
        self.assertEqual(pace.update("PLAYING", 1.4), 1.0)
        self.assertIsNone(pace.update("BUFFERING", 2))
        self.assertIsNone(pace.update("BUFFERING", 2))  # One stall counts once.
        self.assertEqual(pace.target, 2.0)
        self.assertIsNone(pace.update("PAUSED", 60))
        self.assertEqual(pace.update("PLAYING", 60), "restart")


class TestSelection(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        self.tv = discovery.Chromecast("DJ TV", TV, 8009, "abc")
        self.args = Namespace(command="cast", protocol="auto", interface=None, target="dj tv",
                              keep_name=True, name=None, seconds=1)
        self.browser = MagicMock()
        self.browser.receivers.return_value = [self.tv]
        patcher = patch.object(discovery, "Browser", return_value=self.browser)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_txt_record(self):
        def txt(**fields):
            return [list(f"{key}={value}".encode()) for key, value in fields.items()]
        found = discovery.receiver("svc", TV, 8009, txt(fn="Salon é", id="x", md="TV", ca=264197))
        self.assertEqual(found, discovery.Chromecast("Salon é", TV, 8009, "x", "TV"))
        self.assertIsNone(discovery.receiver("svc", TV, 8009, txt(fn="Speaker", ca=2052)))
        self.assertEqual(discovery.receiver("svc", TV, 8009, []).name, "svc")

    def test_matching(self):
        other = discovery.Chromecast("DJ TV", "127.0.0.3", 8009, "def")
        self.assertEqual(self.cli.matching([self.tv, other], TV), [self.tv])
        self.assertEqual(self.cli.matching([self.tv, other], "DEF"), [other])
        with self.assertRaisesRegex(RuntimeError, "Several"):
            self.cli.matching([self.tv, other], "DJ TV")

    def test_miracast_wins_a_shared_name(self):
        peer = MagicMock()
        network = self.cli.network
        with patch.object(network, "adapter", return_value=("client", MagicMock())), \
                patch.object(network, "discover", return_value=[peer]) as discover:
            self.assertEqual(self.cli.find(self.args)[2], [peer])
            discover.return_value = []
            self.assertEqual(self.cli.find(self.args)[2], [self.tv])
            discover.return_value = [peer]
            self.args.target = None
            self.assertEqual(self.cli.find(self.args)[2], [peer, self.tv])
        self.browser.close.assert_called_with()

    def test_chromecast_needs_no_wifi_direct(self):
        network = self.cli.network
        with patch.object(network, "adapter", side_effect=RuntimeError("none")) as adapter, \
                patch("sys.stderr"):
            self.assertEqual(self.cli.find(self.args), (None, None, [self.tv]))
            adapter.reset_mock()
            self.args.target = TV
            self.cli.find(self.args)
            self.args.target, self.args.protocol = "DJ TV", "chromecast"
            self.cli.find(self.args)
            adapter.assert_not_called()
            self.args.protocol = "miracast"
            with self.assertRaisesRegex(RuntimeError, "none"):
                self.cli.find(self.args)


class FakeTV:
    """Accept one sender, play its stream for a moment, then exit the app."""

    def __init__(self, folder, fetch=True):
        cert, key = Path(folder, "cert.pem"), Path(folder, "key.pem")
        if not cert.exists():
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                            "-subj", "/CN=tv", "-keyout", str(key), "-out", str(cert)],
                           check=True, capture_output=True)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        self.listener = socket.create_server((TV, 0))
        self.receiver = discovery.Chromecast("Fake", TV, self.listener.getsockname()[1])
        self.fetch = fetch
        self.received = []
        self.video = b""
        self.stranger = None
        self.error = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            with self.listener, self.listener.accept()[0] as raw:
                raw.settimeout(10)
                with self.context.wrap_socket(raw, server_side=True) as self.sock:
                    self.serve()
        except (ConnectionError, EOFError):
            pass
        except Exception as exc:
            self.error = exc

    def exactly(self, size):
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise EOFError
            data += part
        return data

    def reply(self, source, namespace, payload):
        self.sock.sendall(chromecast.encode(source, "*", namespace, json.dumps(payload)))

    def status(self, number, running=True):
        apps = [{"appId": self.app_id, "sessionId": "s", "transportId": "t"}]
        self.reply("receiver-0", chromecast.RECEIVER, {
            "type": "RECEIVER_STATUS", "requestId": number,
            "status": {"applications": apps if running else []}})

    def serve(self):
        cancelled = False
        while True:
            body = self.exactly(int.from_bytes(self.exactly(4), "big"))
            _, destination, namespace, text = chromecast.decode(body)
            message = json.loads(text)
            kind, number = message["type"], message.get("requestId")
            self.received.append((destination, kind))
            if kind == "LAUNCH":
                self.app_id = message["appId"]
                self.reply("receiver-0", chromecast.HEARTBEAT, {"type": "PING"})
                self.status(number)
            elif kind == "LOAD" and not cancelled:
                cancelled = True
                self.reply("t", chromecast.MEDIA, {"type": "LOAD_CANCELLED", "requestId": number})
            elif kind == "LOAD":
                self.reply("t", chromecast.MEDIA, {
                    "type": "MEDIA_STATUS", "requestId": number,
                    "status": [{"mediaSessionId": 1, "playerState": "PLAYING", "currentTime": 0}]})
                if self.fetch and self.play(message["media"]["contentId"]):
                    self.status(0, running=False)
            elif kind == "STOP":
                self.status(number, running=False)
            else:
                self.other(message)

    def other(self, message):
        pass

    def play(self, url):
        parts = urlsplit(url)
        request = f"GET {parts.path} HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode()
        address = parts.hostname, parts.port
        with socket.create_connection(address, 5) as other:  # From 127.0.0.1, not the TV.
            other.sendall(request)
            self.stranger = other.recv(100)
        with socket.create_connection(address, 10, source_address=(TV, 0)) as sock:
            sock.sendall(request)
            data = b""
            while len(data) < 1500000:
                part = sock.recv(65536)
                if not part:
                    return False
                data += part
        self.header, _, self.video = data.partition(b"\r\n\r\n")
        return True


class TestMirror(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = folder.name

    def cast(self, tv, mode, audio, error):
        # Connect to 127.0.0.2 so the sender's own address is 127.0.0.1.
        with patch("builtins.print"), self.assertRaisesRegex(RuntimeError, error):
            chromecast.mirror(tv.receiver, media.mp4_command(mode, None, audio), port=0)
        tv.thread.join(5)
        if tv.error:
            raise tv.error

    def probe(self, data):
        info = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,profile,width,height",
             "-of", "json", "-f", "mp4", "pipe:0"], input=data, capture_output=True, timeout=10)
        return json.loads(info.stdout)["streams"]

    def test_video_and_audio(self):
        tv = FakeTV(self.folder)
        self.cast(tv, chromecast.FULL_HD, "tone", "stopped on the TV")
        self.assertIn(b" 404 ", tv.stranger)
        self.assertIn(b" 200 ", tv.header)
        streams = self.probe(tv.video)
        self.assertEqual(streams[0], {"codec_name": "h264", "profile": "High",
                                      "width": 1920, "height": 1080})
        self.assertEqual(streams[1]["codec_name"], "aac")
        self.assertIn(("receiver-0", "PONG"), tv.received)
        self.assertEqual([kind for _, kind in tv.received].count("LOAD"), 2)
        self.assertIn(("receiver-0", "STOP"), tv.received)

    def test_720p_video_only(self):
        tv = FakeTV(self.folder)
        self.cast(tv, chromecast.HD, None, "stopped on the TV")
        streams = self.probe(tv.video)
        self.assertEqual([(s["width"], s["height"]) for s in streams], [(1280, 720)])

    def test_encoder_failure_stops_the_app(self):
        tv = FakeTV(self.folder)
        with patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "FFmpeg exited"):
            chromecast.mirror(tv.receiver, ["false"], port=0)
        tv.thread.join(5)
        self.assertIn(("receiver-0", "STOP"), tv.received)


    def test_blocked_stream_mentions_the_firewall(self):
        tv = FakeTV(self.folder, fetch=False)
        with patch.object(chromecast, "FETCH_TIMEOUT", 0.3), patch("builtins.print"), \
                self.assertRaisesRegex(TimeoutError, "firewall"):
            chromecast.mirror(tv.receiver, ["false"], port=0)
        tv.thread.join(5)
        self.assertIn(("receiver-0", "STOP"), tv.received)


class TestServer(unittest.TestCase):
    def test_new_request_replaces_encoder_and_exit_stops_it(self):
        command = ["sh", "-c", "echo ready; exec sleep 60"]
        with stream.Server("127.0.0.1", 0, "127.0.0.1", command) as server:
            socks = []
            processes = []
            for _ in range(2):
                sock = socket.create_connection(("127.0.0.1", server.port), 5)
                self.addCleanup(sock.close)
                socks.append(sock)
                sock.sendall(f"GET {server.path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                data = b""
                while b"ready" not in data:
                    data += sock.recv(1000)
                processes.append(server.process)
            processes[0].wait(5)
            self.assertIsNone(processes[1].poll())
            server.check()
        processes[1].wait(5)
        server.check()


if __name__ == "__main__":
    unittest.main()
