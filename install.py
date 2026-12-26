#!/usr/bin/env python3
"""Install xcast as a single executable with no build tools or Python downloads."""

import argparse
import os
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent
MARKER = b"xcast Linux Miracast sender"
PACKAGES = {
    "apt-get": "install python3 python3-gi gir1.2-nm-1.0 network-manager wpasupplicant dnsmasq-base ffmpeg x11-xserver-utils avahi-daemon",
    "pacman": "-S --needed python python-gobject libnm networkmanager wpa_supplicant dnsmasq ffmpeg xorg-xrandr avahi",
    "dnf": "install python3 python3-gobject NetworkManager-wifi NetworkManager-libnm wpa_supplicant dnsmasq xrandr avahi",
    "zypper": "install python3 python3-gobject typelib-1_0-NM-1_0 NetworkManager wpa_supplicant dnsmasq xrandr avahi",
}


def prerequisites():
    print("Requires Python 3.9+, PyGObject, libnm with its NM 1.0 typelib, NetworkManager,")
    print("wpa_supplicant with wpa_cli, dnsmasq, xrandr and FFmpeg with libx264 and x11grab.")
    print("Chromecast discovery also needs Avahi with avahi-daemon running.")
    for manager, args in PACKAGES.items():
        if shutil.which(manager):
            print(f"Suggested packages for {manager} (review before running):")
            print(f"  sudo {manager} {args}")
            if manager in ("dnf", "zypper"):
                print("Also install a full FFmpeg build with libx264 from your preferred codec repository.")
            break


def is_xcast(target):
    if target.is_symlink() or not target.is_file():
        return False
    try:
        with zipfile.ZipFile(target) as package:
            return package.comment == MARKER
    except zipfile.BadZipFile:
        return False


def install(target):
    target.parent.mkdir(parents=True, exist_ok=True)
    # Build next to the destination so upgrades replace the entire file at once.
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        archive = Path(staging) / "xcast"
        with archive.open("wb") as stream:
            stream.write(b"#!/usr/bin/env python3\n")
            with zipfile.ZipFile(stream, "w") as package:
                package.comment = MARKER
                package.write(ROOT / "xcast", "__main__.py")
                for module in sorted((ROOT / "cast").glob("*.py")):
                    package.write(module, "cast/" + module.name)
        archive.chmod(0o755)
        archive.replace(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin",
                        help="installation directory (default: ~/.local/bin)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--uninstall", action="store_true", help="remove the installed executable")
    action.add_argument("--deps", action="store_true", help="show package suggestions without installing")
    args = parser.parse_args()
    if args.deps:
        prerequisites()
        return
    target = args.bin_dir.expanduser().resolve() / "xcast"
    if (target.exists() or target.is_symlink()) and not is_xcast(target):
        parser.error(f"Refusing to replace an unrelated file: {target}")
    if args.uninstall:
        if target.exists():
            target.unlink()
            print(f"Removed {target}")
        else:
            print(f"No xcast installed at {target}")
        return
    if sys.version_info < (3, 9):
        parser.error("xcast needs Python 3.9 or later")
    install(target)
    print(f"Installed {target}")
    if str(target.parent) not in os.get_exec_path():
        print(f"Add {target.parent} to PATH or use the full path.")
    print(f"Run {target} doctor in your X11 session.")
    if not all(shutil.which(tool) for tool in ("ffmpeg", "xrandr", "wpa_cli")):
        prerequisites()
    else:
        try:
            import gi
            gi.require_version("NM", "1.0")
        except (ImportError, ValueError):
            prerequisites()


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        sys.exit(f"Installation failed: {exc}")
