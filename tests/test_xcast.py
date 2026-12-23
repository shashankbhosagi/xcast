import os
import time
import unittest
from unittest.mock import MagicMock, patch

from cast import media, network, wfd

CAPS = (
    "wfd_video_formats: 00 00 01 01 00000021 00000000 00000000 00 0000 0000 00 none none,"
    " 02 10 000000A1 00000000 00000000 00 0000 0000 00 none none\r\n"
    "wfd_client_rtp_ports: RTP/AVP/UDP;unicast 19000 0 mode=play\r\n"
    "wfd_audio_codecs: LPCM 00000002 00, AAC 00000001 00\r\n"
)


class TestParameters(unittest.TestCase):
    def test_webos_full_hd(self):
        video = ("40 00 01 10 000194FF 155575DF 00000555 00 0000 0000 1F none none,"
                 " 02 10 000194FF 155575DF 00000555 00 0000 0000 1F none none")
        mode = wfd.choose_mode(video, True)
        self.assertEqual(mode, wfd.Mode(1920, 1080, 30, 128, 4, 2))
        self.assertEqual(wfd.choose_mode(video, False).height, 720)
        with patch.dict(os.environ, {"DISPLAY": ":0"}):
            cmd = media.command(mode, media.Region(1920, 1080), None, "pipe:1")
        self.assertNotIn("-vf", cmd)
        self.assertEqual(cmd[cmd.index("-b:v") + 1], "12000k")
        self.assertEqual(cmd[cmd.index("-profile:v") + 1], "high")

    def test_full_hd_fallbacks(self):
        for mask, level, height, fps in (("00001021", "04", 1080, 25),
                                         ("00010021", "04", 1080, 24),
                                         ("000000A1", "01", 720, 30),
                                         ("00000021", "04", 720, 30)):
            with self.subTest(mask=mask, level=level):
                mode = wfd.choose_mode(f"00 00 01 {level} {mask}", True)
                self.assertEqual((mode.height, mode.fps, mode.profile), (height, fps, 1))

    def test_720p_limit(self):
        mode, port, body = wfd.negotiate(CAPS, "192.168.49.1", False, False)
        self.assertEqual(mode, wfd.Mode(1280, 720, 30, 32, 1, 1))
        self.assertEqual(port, 19000)
        self.assertIn("wfd_presentation_URL: rtsp://192.168.49.1/wfd1.0/streamid=0 none", body)
        self.assertNotIn("wfd_audio_codecs", body)
        self.assertIn("00 00 01 01 00000020", body)

    def test_secondary_descriptor(self):
        mode, _, body = wfd.negotiate(CAPS, "192.168.49.1", True, True)
        self.assertEqual(mode, wfd.Mode(1920, 1080, 30, 128, 4, 2))
        self.assertIn("wfd_audio_codecs: AAC 00000001 00", body)

    def test_vga(self):
        self.assertEqual(wfd.choose_mode("00 00 01 01 00000001", True).width, 640)

    def test_incompatible(self):
        for key, value in (("19000", "65536"), ("UDP", "TCP"), ("AAC", "AC3")):
            with self.assertRaises(RuntimeError):
                wfd.negotiate(CAPS.replace(key, value), "192.168.49.1", False, True)
        with self.assertRaises(RuntimeError):
            wfd.choose_mode("00 00 02 10 00000100", True)


class TestWire(unittest.TestCase):
    @patch("cast.wfd.select.select", return_value=([1], [], []))
    def test_framing(self, _):
        sock = MagicMock()
        sock.recv.side_effect = [b"RTSP/1.0 200 OK\r", b"\nCSeq: 1\r\ncontent-length: 4\r\n\r\n12",
                                 b"34OPTIONS * RTSP/1.0\r\nCSeq: 8\r\n\r\n"]
        wire = wfd.Wire(sock, lambda: None)
        self.assertEqual(wire.read(time.monotonic() + 1)[2], "1234")
        self.assertEqual(wire.read(time.monotonic() + 1)[1]["cseq"], "8")

    def test_bad_length(self):
        wire = wfd.Wire(MagicMock(), lambda: None)
        wire.buffer.extend(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nContent-Length: -2\r\n\r\n")
        with self.assertRaises(ValueError):
            wire.read(time.monotonic() + 1)


class TestSystem(unittest.TestCase):
    def test_profile(self):
        mac = "12:34:56:78:90:AB"
        conn = network.profile(mac)
        self.assertTrue(conn.verify())
        self.assertTrue(conn.get_setting_ip4_config().get_never_default())
        self.assertFalse(conn.get_setting_connection().get_autoconnect())
        setting = conn.get_setting_by_name("wifi-p2p")
        self.assertEqual(setting.get_peer(), mac)
        self.assertEqual(int.from_bytes(setting.get_wfd_ies().get_data()[5:7]), network.RTSP_PORT)

    @patch.dict(os.environ, {"DISPLAY": ":0"})
    def test_monitor(self):
        screens = media.regions("Screen 0: minimum 8 x 8, current 3840 x 1080, maximum 8192 x 8192\n"
                                "eDP-1 connected primary 1920x1080+0+0 (normal left)\n"
                                "DP-1 connected 1920x1080+1920+0 (normal left)\n"
                                "DP-2 disconnected (normal left)\n")
        self.assertEqual(list(screens), ["desktop", "eDP-1", "DP-1"])
        cmd = media.command(wfd.Mode(1280, 720, 30, 32, 1, 1), screens["DP-1"], None, "pipe:1")
        self.assertIn(":0+1920,0", cmd)
        self.assertIn("1920x1080", cmd)
        self.assertNotIn("pulse", cmd)

    @patch.dict(os.environ, {"DISPLAY": ":0"})
    def test_live_inputs_use_default_queues(self):
        mode = wfd.Mode(1280, 720, 30, 32, 1, 1)
        for audio in (None, "speakers.monitor"):
            with self.subTest(audio=audio):
                cmd = media.command(mode, media.Region(1920, 1080), audio, "pipe:1")
                inputs = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-i"]
                self.assertEqual(inputs, [":0+0,0"] + ([audio] if audio else []))
                self.assertNotIn("-thread_queue_size", cmd)


class TestNetwork(unittest.TestCase):
    @patch("cast.network.call")
    def test_ambiguous_name_stops_scan(self, call):
        device = MagicMock()
        peers = [MagicMock(), MagicMock()]
        for index, peer in enumerate(peers):
            peer.get_hw_address.return_value = f"02:00:00:00:00:0{index}"
            peer.get_name.return_value = "Meeting Room"
        device.get_peers.return_value = peers
        with self.assertRaisesRegex(RuntimeError, "Several peers"):
            network.discover(device, 0, "meeting room")
        self.assertEqual(call.call_args.args[0], device.stop_find)
        self.assertEqual(network.discover(device, 10, "02:00:00:00:00:01"), peers[1:])

    def active_link(self):
        client, device, peer, active = (MagicMock() for _ in range(4))
        device.get_active_connection.return_value = None
        peer.get_hw_address.return_value = "12:34:56:78:90:AB"
        active.get_state.return_value = network.NM.ActiveConnectionState.ACTIVATED
        addr = MagicMock()
        addr.get_address.return_value = "192.168.49.1"
        addr.get_prefix.return_value = 24
        active.get_ip4_config.return_value.get_addresses.return_value = [addr]
        return client, device, peer, active

    @patch("cast.network.call")
    def test_failure_deactivates_only_our_profile(self, call):
        client, device, peer, active = self.active_link()
        call.return_value = active, None
        with self.assertRaisesRegex(RuntimeError, "encoder failure"):
            with network.connect(client, device, peer) as (local, check):
                check()
                self.assertEqual(str(local), "192.168.49.1/24")
                raise RuntimeError("encoder failure")
        options = call.call_args_list[0].args[-1].unpack()
        self.assertEqual(options, {"persist": "volatile", "bind-activation": "dbus-client"})
        call.assert_called_with(client.deactivate_connection_async,
                                client.deactivate_connection_finish, active)

    @patch("cast.network.call")
    def test_tv_disconnect_during_cleanup(self, call):
        client, device, peer, active = self.active_link()
        errors = network.NM.ManagerError
        for code in (errors.CONNECTIONNOTACTIVE, errors.PERMISSIONDENIED):
            error = network.GLib.Error.new_literal(network.NM.manager_error_quark(), "cleanup", code)
            call.side_effect = [(active, None), error]
            with self.subTest(code=code), patch("sys.stderr") as stderr:
                with network.connect(client, device, peer):
                    pass
                self.assertEqual(stderr.write.called, code == errors.PERMISSIONDENIED)
