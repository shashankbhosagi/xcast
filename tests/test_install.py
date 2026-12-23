import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cast import identity

ROOT = Path(__file__).resolve().parents[1]


class TestIdentity(unittest.TestCase):
    @patch("cast.identity.pwd.getpwuid")
    def test_name_uses_local_login(self, user):
        user.return_value.pw_name = "alice"
        self.assertEqual(identity.default_name(), "alice-xcast")
        user.assert_called_with(os.getuid())
        user.return_value.pw_name = "用" * 20
        name = identity.default_name()
        self.assertTrue(name.endswith("-xcast"))
        self.assertLessEqual(len(name.encode()), 32)

    def test_validate(self):
        for name in ("", " ", "bad\nname", "a" * 33, "用" * 11, "-B"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                identity.valid_name(name)
        self.assertEqual(identity.valid_name("Meeting Room"), "Meeting Room")

    @patch("cast.identity.shutil.which", return_value="/usr/bin/wpa_cli")
    @patch("cast.identity.subprocess.run")
    def test_normal_access(self, run, which):
        run.return_value = subprocess.CompletedProcess([], 0, "OK\n", "")
        identity.advertise("p2p-dev-wlp2s0", "alice-xcast")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/wpa_cli", "-i", "wlp2s0",
                                                "set", "device_name", "alice-xcast"])
        self.assertEqual(run.call_count, 1)

    @patch("cast.identity.sys.stdin.isatty", return_value=True)
    @patch("cast.identity.shutil.which", return_value="/usr/bin/wpa_cli")
    @patch("cast.identity.subprocess.run")
    def test_only_name_command_elevated(self, run, which, tty):
        run.side_effect = [subprocess.CompletedProcess([], 255, "", "Permission denied"),
                           subprocess.CompletedProcess([], 0, "OK\n", "")]
        identity.advertise("p2p-dev-wlan0", "alice-xcast")
        self.assertEqual(run.call_args.args[0], ["sudo", "--", "wpa_cli", "-i", "wlan0",
                                                "set", "device_name", "alice-xcast"])

    @patch("cast.identity.sys.stdin.isatty", return_value=False)
    @patch("cast.identity.shutil.which", return_value="/usr/bin/wpa_cli")
    @patch("cast.identity.subprocess.run")
    def test_no_auth_prompt_in_background(self, run, which, tty):
        run.return_value = subprocess.CompletedProcess([], 255, "", "Permission denied")
        with self.assertRaisesRegex(RuntimeError, "access denied"):
            identity.advertise("p2p-dev-wlan0", "alice-xcast")
        self.assertEqual(run.call_count, 1)

    @patch("cast.identity.shutil.which", return_value="/usr/bin/wpa_cli")
    @patch("cast.identity.subprocess.run")
    def test_supplicant_can_report_failure_with_success_exit(self, run, which):
        run.return_value = subprocess.CompletedProcess([], 0, "FAIL\n", "")
        with self.assertRaisesRegex(RuntimeError, "FAIL"):
            identity.advertise("p2p-dev-wlan0", "alice-xcast")


class TestInstall(unittest.TestCase):
    def test_portable_install_upgrade_and_remove(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            target = Path(temp) / "my programs" / "xcast"
            install = [sys.executable, "-B", ROOT / "install.py", "--bin-dir", target.parent]
            for _ in range(2):
                subprocess.check_output(install, cwd=temp)
                self.assertTrue(os.access(target, os.X_OK))
                help_text = subprocess.check_output([target, "cast", "--help"], cwd=temp, text=True)
                self.assertIn("--name", help_text)
                self.assertIn("--keep-name", help_text)
            subprocess.check_output(install + ["--uninstall"], cwd=temp)
            self.assertFalse(target.exists())
            target.write_text("unrelated program")
            for extra in ([], ["--uninstall"]):
                result = subprocess.run(install + extra, cwd=temp, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(target.read_text(), "unrelated program")
