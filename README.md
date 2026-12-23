# xcast

Mirror an Xorg desktop or one physical output to a Miracast TV. Run this from
a terminal in your X11 session as your usual user. Keep your window manager, including i3. No desktop
portal, GNOME session, virtual display driver or changes to the i3 config are
required. This mirrors existing pixels. It does not extend your workspace.

## Install on Linux

Use Python 3.9 or newer from your distribution. From this folder run

```sh
./install.py --deps
./install.py
~/.local/bin/xcast doctor
```

The first command suggests native packages for your package manager. Review
and install any missing dependencies. The second builds one Python executable
at `~/.local/bin/xcast` without pip, root access or a background service.
Use `export PATH="$HOME/.local/bin:$PATH"` if your shell cannot find `xcast`.
Run `./install.py` again to upgrade or `./install.py --uninstall` to remove it.

To keep everything in the checkout, use `./xcast` in place of `xcast`.
To build a copy for another Linux machine, run `./install.py --bin-dir dist`
and copy just `dist/xcast`. Preserve the executable bit, or use `chmod +x xcast`
after copying. The target machine still needs the system packages below.

## First connection

1. Run `xcast doctor`. It lists the X11 outputs and checks FFmpeg and
   NetworkManager without scanning, pairing or starting capture.
2. Turn on Wi-Fi and open **Miracast**, **Wireless Display** or **Screen
   Mirroring** on the TV. Keep that screen open.
3. Run `xcast cast --pattern`, choose the TV number, and approve the request
   from `<username>-xcast` on the TV. Look for moving color bars. This mode never opens your display
   or captures sound. Press **Ctrl+C** to disconnect.
4. Reopen the TV's mirroring screen. Run `xcast cast --output eDP-1` with
   the output name from the doctor check, or `xcast cast` for the entire
   X11 desktop. Press **Ctrl+C** to end sharing.

The desktop includes notifications and every visible window in the selected
area. Verify the TV identity before sharing. Keep output positions and sizes
fixed during a session. A monitor selection captures a rectangle of the X
screen, so moving outputs can change what is shared.

## TV pairing name

Before discovery, `xcast cast` sets the live Wi-Fi Direct device name to your
login name followed by `-xcast`. For example, `alice` appears as `alice-xcast`.
Nearby Wi-Fi Direct peers can see this name. Use `--name "Meeting Room"` to
avoid sharing your username. Names are limited to 32 UTF-8 bytes. The default
shortens a long username to keep the suffix intact.

On systems that restrict the wpa_supplicant control socket, xcast asks for
sudo in your terminal to run only `wpa_cli -i <radio> set device_name <name>`.
Run xcast itself as your ordinary user. This leaves the live name in place
until another program changes it or the Wi-Fi service restarts. It does not
change the system hostname or save a Wi-Fi configuration. After setting it
once, `xcast cast --keep-name` reuses the current name without requesting sudo.
If automatic naming fails, xcast warns and continues with the existing name.
An explicit `--name` stops on failure so an unintended name is not broadcast by
the cast. Neither `scan` nor `doctor` sets a name.

## Linux prerequisites

X11, a Wi-Fi Direct adapter managed by NetworkManager, Python with PyGObject
and the NM 1.0 typelib, wpa_supplicant with wpa_cli, dnsmasq, xrandr and
FFmpeg with x11grab, libx264 and rtp_mpegts are required for all features.
Use `xcast doctor` to check your local setup. Distribution packages vary.
These commands cover common package families.

```sh
# Debian, Ubuntu, Mint
sudo apt-get install python3 python3-gi gir1.2-nm-1.0 network-manager wpasupplicant dnsmasq-base ffmpeg x11-xserver-utils

# Arch, EndeavourOS, Manjaro
sudo pacman -S --needed python python-gobject libnm networkmanager wpa_supplicant dnsmasq ffmpeg xorg-xrandr

# Fedora
sudo dnf install python3 python3-gobject NetworkManager-wifi NetworkManager-libnm wpa_supplicant dnsmasq xrandr

# openSUSE
sudo zypper install python3 python3-gobject typelib-1_0-NM-1_0 NetworkManager wpa_supplicant dnsmasq xrandr
```

On Fedora and openSUSE, also install a full FFmpeg build with libx264 from
your preferred codec repository. Optional sound requires `pactl` and a running
PulseAudio server or PipeWire with `pipewire-pulse`. Other distributions can
use equivalent packages. A Wayland-only desktop or Wi-Fi stack without
NetworkManager P2P support cannot use this X11 sender.

NetworkManager must already manage a Wi-Fi adapter with Wi-Fi Direct support.
The intended backend is wpa_supplicant. NetworkManager can use dnsmasq for
DHCP when your laptop owns the group. It manages that process itself.
Do not start a second supplicant or a standalone DHCP server for xcast.
Normal NetworkManager permissions apply. If you see an authorization error
in i3, check that a polkit authentication agent is running in your session.

## Examples

```sh
xcast scan
xcast cast --name 'Meeting Room'         # Advertise a custom name
xcast cast --keep-name                   # Reuse current Wi-Fi Direct name
xcast cast --pattern --audio           # Generated video and a 440 Hz tone
xcast cast 'Meeting Room' --output DP-1
xcast cast 02:11:22:33:44:55 --audio   # Mirror desktop and system playback
xcast cast --output eDP-1              # Prefer 1080p30 (default)
xcast cast --720p                      # Reduce bandwidth and CPU use
xcast cast --interface p2p-dev-wlan0 --seconds 20 --debug --pattern
```

A target may be an exact name or a Wi-Fi Direct MAC from `scan`. Without a
target, `cast` offers a menu. With `--audio`, xcast reads the monitor of the
default output selected at launch. Local speakers keep playing. It does not
open the microphone. Video only is the default.

Look for `Selected 1920x1080 at 30 fps` after pairing. Full HD uses a 12 Mb/s
video target and prefers H.264 High profile when offered. A 1920x1080 X11
output is sent at its native resolution in this mode. The older `--full-hd`
flag still works. Use `--720p` if the picture stutters on a busy Wi-Fi channel.

## Finding where a connection fails

| Last step | What to check |
| --- | --- |
| Doctor cannot see a P2P device | Check `nmcli device` for a device of type `wifi-p2p`. Check `iw list` for P2P-client, P2P-GO and valid interface combinations. A Wi-Fi connection alone does not establish P2P support. |
| No TV in the list | Reopen the TV's Miracast receiver and use `xcast scan --seconds 25`. WFD indicates advertised Wi-Fi Display data. Other P2P peers may be printers or phones. Google Cast, DLNA and AirPlay alone cannot receive this stream. |
| Pairing times out | Check TV approval and `journalctl -b -u NetworkManager -n 80`. Look for group negotiation or DHCP errors. Some radios cannot sustain normal Wi-Fi and P2P at once. If safe for your session, try disconnecting from the access point while leaving the radio on. |
| Wi-Fi Direct ready, no RTSP callback | The TV connects back to your computer. Check whether the firewall permits inbound TCP 7236 from the P2P group on the printed interface. DHCP must also work on that interface. Keep firewall access scoped to the group. |
| Negotiation stops | Run `xcast cast --debug --pattern`. The RTSP trace shows capabilities, selected mode, SETUP and PLAY. Redact addresses and device names before sharing logs. |
| Streaming, black screen or stutter | Test the pattern with default settings and no audio. Check outbound UDP to the reported TV address and port, overlapping VPN routes and CPU usage. If the pattern works, check the X11 output name and FFmpeg errors. |
| No compatible sound | Retry without `--audio`. Some receivers only support LPCM. |

## How it works

- `cast/network.py` asks libnm to discover peers and activate a volatile
  Wi-Fi Direct source profile. The profile advertises TCP 7236, avoids a
  default route and is tied to the lifetime of the D-Bus client. xcast requests
  deactivation on exit. It does not edit the firewall or existing Wi-Fi profiles.
- `cast/wfd.py` implements the two-way Wi-Fi Display RTSP handshake. The
  listener opens before DHCP to catch fast callbacks. It checks that the local
  address belongs to the new group and that the caller is on its subnet before
  starting RTSP, then closes the listener. These checks do not authenticate a
  TV independently of Wi-Fi Direct pairing. Use a trusted receiver.
- `cast/media.py` starts FFmpeg on PLAY. It captures X11 with x11grab, scales
  with letterboxing, encodes H.264 with libx264, and sends MPEG-TS in RTP
  payload type 33 over UDP. It prefers 1080p30, with 1080p25, 1080p24,
  720p30, 720p25 and 640x480p60 fallbacks. Stereo AAC at 48 kHz is optional.
  Periodic keyframes allow recovery after packet loss.

This is an experimental single-sink Wi-Fi Display 1.0 implementation. There
is no HDCP, PIN entry, TCP media transport, instant on-demand keyframe
generation, remote input or casting over an existing LAN. Actual compatibility
depends on the adapter, driver, NetworkManager backend and receiver firmware.

## Tests

```sh
python3 -B -m unittest discover -v
```

The tests use fake network state and a loopback TV on 127.0.0.2. They run the
RTSP exchange, inspect real FFmpeg RTP packets, check the stream IDs with
ffprobe and decode a video frame. They do not pair with a TV, capture the
desktop or change networking. For environments without loopback sockets,
run `python3 -B -m unittest tests.test_xcast` for the unit tests alone.

## Protocol references

- [wpa_supplicant P2P setup](https://sources.debian.org/src/wpa/2%3A2.9.0-21%2Bdeb11u2/wpa_supplicant/README-P2P) and the [WPS device name limit](https://www.w1.fi/wpa_supplicant/devel/structwps__device__data.html).
- [Fedora NetworkManager libraries](https://packages.fedoraproject.org/pkgs/NetworkManager/NetworkManager-libnm/) and [xrandr](https://packages.fedoraproject.org/pkgs/xrandr/xrandr/).

- [Wi-Fi Display Technical Specification 2.1](https://raw.githubusercontent.com/wiki/albfan/miraclecast/files/Wi-Fi_Display_Technical_Specification_v2.1_0.pdf), sections 5 and 6, for R1 mode bitmaps and RTSP procedures.
- NetworkManager's [Wi-Fi P2P discovery](https://networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.Device.WifiP2P.html) and [activation options](https://networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.html).
- [GNOME Network Displays](https://github.com/GNOME/gnome-network-displays) for Linux Wi-Fi Direct troubleshooting and [source profile conventions](https://sources.debian.org/src/gnome-network-displays/0.90.5-3/src/nd-wfd-p2p-sink.c/).
