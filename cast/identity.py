"""Set the Wi-Fi Direct name that receivers see during discovery."""

import os
import pwd
import shutil
import subprocess
import sys


def default_name():
    username = pwd.getpwuid(os.getuid()).pw_name
    # WPS limits the complete name to 32 octets. Keep the suffix intact.
    prefix = username.encode("utf-8")[:26].decode("utf-8", "ignore")
    return prefix + "-xcast"


def valid_name(value):
    if (not value.strip() or value.startswith("-") or not value.isprintable()
            or len(value.encode("utf-8")) > 32):
        raise ValueError("Use 1–32 printable UTF-8 bytes without a leading dash")
    return value


def advertise(interface, name):
    """Change only the live supplicant setting, without saving a Wi-Fi config."""
    name = valid_name(name)
    # NetworkManager calls this p2p-dev-wlan0. The control socket and the
    # configuration used during discovery belong to the underlying wlan0.
    radio = interface.removeprefix("p2p-dev-")
    if not radio or "/" in radio or radio in (".", ".."):
        raise ValueError("Invalid Wi-Fi device name")
    arguments = ["-i", radio, "set", "device_name", name]
    tool = shutil.which("wpa_cli", path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin")
    if not tool:
        raise RuntimeError("wpa_cli is missing. Install the wpa_supplicant tools.")
    result = subprocess.run([tool, *arguments], capture_output=True, text=True,
                            env={**os.environ, "LC_ALL": "C"}, timeout=8)
    diagnostic = (result.stderr + result.stdout).strip()
    if "Permission denied" in diagnostic or "Operation not permitted" in diagnostic:
        if not sys.stdin.isatty() or not shutil.which("sudo"):
            raise RuntimeError("Wi-Fi name access denied. Run in a terminal with sudo available.")
        print(f"Administrator access required to set the Wi-Fi Direct name to {name!r} on {radio}.",
              flush=True)
        # Authenticate on the user's terminal. Only the fixed wpa_cli operation
        # runs with privileges. Leave command lookup to sudo's own search path.
        result = subprocess.run(["sudo", "--", "wpa_cli", *arguments],
                                stdout=subprocess.PIPE, text=True)
        diagnostic = result.stdout.strip()
    if result.returncode or result.stdout.strip() != "OK":
        raise RuntimeError(diagnostic or "wpa_cli could not set the Wi-Fi Direct name")
    print(f"Wi-Fi Direct name: {name}")
