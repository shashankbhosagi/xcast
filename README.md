# xcast

Mirror your Linux X11 desktop to a Miracast TV over Wi-Fi Direct or a Chromecast on your network, with optional system audio.

I built xcast to share my screen on the office TV without leaving i3 or plugging in an HDMI cable. I tested it on Arch Linux with i3, Xorg, and an LG webOS TV. You can use other X11 window managers too.

**Already installed?** Open **Screen Mirroring** on your TV and run this to share your screen and sound.

```sh
xcast cast --audio
```

Pick your TV from the list, accept the prompt on the TV, and press **Ctrl+C** in the terminal when you're done.

## What you'll need

- A Linux **X11/Xorg** session and Python 3.9 or newer.
- A TV or receiver with **Miracast**. Look for **Screen Share**, **Screen Mirroring**, or **Wireless Display**. This also needs a Wi-Fi adapter that supports **Wi-Fi Direct**, managed by NetworkManager with wpa_supplicant.
- Or a **Chromecast**, or a TV with Google Cast built in, on the same network. This needs a running `avahi-daemon` but no Wi-Fi Direct. AirPlay or DLNA support alone won't work.

## Install

### 1. Get xcast

If you've already downloaded the repo, open a terminal in its folder and skip to step 2.

```sh
git clone https://github.com/shashankbhosagi/xcast.git
cd xcast
```

### 2. Install the dependencies

```sh
python3 install.py --deps
```

**`--deps` only prints the requirements and a suggested package command.** It doesn't install anything or check which packages you already have. Review the command it prints, then copy and run it in your terminal.

If Arch says `up to date -- skipping` and `there is nothing to do`, you're good to go. Continue to step 3.

<details>
<summary>Prefer to copy the package command directly? Pick your distro here.</summary>

#### Arch Linux, EndeavourOS, Manjaro

```sh
sudo pacman -S --needed python python-gobject libnm networkmanager wpa_supplicant dnsmasq ffmpeg xorg-xrandr avahi
```

#### Debian, Ubuntu, Linux Mint

```sh
sudo apt-get install python3 python3-gi gir1.2-nm-1.0 network-manager wpasupplicant dnsmasq-base ffmpeg x11-xserver-utils avahi-daemon
```

#### Fedora

```sh
sudo dnf install python3 python3-gobject NetworkManager-wifi NetworkManager-libnm wpa_supplicant dnsmasq xrandr avahi
```

#### openSUSE

```sh
sudo zypper install python3 python3-gobject typelib-1_0-NM-1_0 NetworkManager wpa_supplicant dnsmasq xrandr avahi
```

On Fedora and openSUSE, also install an FFmpeg build with `libx264` from your preferred codec repository.

For other distributions, look for Python with PyGObject, libnm with the NM 1.0 typelib, NetworkManager, wpa_supplicant with `wpa_cli`, dnsmasq, xrandr, and FFmpeg with `x11grab`, `libx264`, `libopus`, `rtp_mpegts`, `flv`, `ogg`, and `mp4`. Chromecast discovery also needs Avahi.

</details>

For sound, you'll also need `pactl` and either PulseAudio or PipeWire with `pipewire-pulse`. You can skip this for video-only casting.

### 3. Install xcast and check your setup

Run these as your regular user in an X11 terminal.

```sh
python3 install.py
export PATH="$HOME/.local/bin:$PATH"
xcast doctor
```

The installer puts a single executable in `~/.local/bin`. The `export` line makes it available in this terminal. If a new terminal can't find `xcast`, add that line to your shell's startup file.

`doctor` checks FFmpeg, lists your displays, and looks for a Wi-Fi Direct adapter. It won't connect to a TV or capture your screen.

**Want to try it without installing?** Once the dependencies are ready, use `./xcast` instead of `xcast` from the repo folder.

## Your first cast

1. Turn on Wi-Fi and open the TV's Miracast or Screen Share screen.
2. Try the moving color bars first. This keeps your desktop private. Add `--audio` if you want to hear a test tone too.

   ```sh
   xcast cast --pattern
   ```

3. Enter your TV's number and accept the request on the TV. If your Linux username is `alice`, look for **alice-xcast**.
4. Press **Ctrl+C** to stop the test. Reopen Screen Share on the TV if needed.

Now choose what to share. **The whole desktop includes visible notifications and windows on every monitor.**

### Share the desktop with sound

```sh
xcast cast --audio
```

This shares playback from your default audio output at launch. Your local speakers keep playing. xcast never opens your microphone.

### Share the desktop without sound

```sh
xcast cast
```

### Share one monitor

Find the output name in `xcast doctor` and replace `eDP-1` below with yours. Keep your display layout fixed while casting because xcast captures that monitor's rectangle on the X11 desktop.

```sh
xcast cast --output eDP-1 --audio
```

### Cast to a Chromecast

Chromecasts appear in the same list as Miracast TVs. To skip the Wi-Fi Direct search and its sudo prompt, run:

```sh
xcast cast --protocol chromecast --audio
```

xcast mirrors the way Chrome does, with a delay of **200 ms** plus whatever your TV adds. If the picture or sound stutters, give the Wi-Fi more slack:

```sh
xcast cast --protocol chromecast --audio --delay 400
```

If your TV refuses mirroring, or you only want smooth video, use `--buffered`. The TV's media player then runs about 1.5 to 3 seconds behind. In this mode the TV fetches the stream from your computer, so your firewall must allow inbound TCP port 7237 from the TV. The stream uses a random address and only answers the TV's IP, but it **isn't encrypted**. Use it on a network you trust.

## Handy commands

| What you want to do | Command |
| --- | --- |
| Find nearby receivers | `xcast scan` |
| Connect by exact TV name | `xcast cast "Meeting Room TV"` |
| Connect to a Chromecast by IP address | `xcast cast 192.168.1.50` |
| Lower or raise the Chromecast delay | `xcast cast --delay 100` |
| Use the Chromecast's buffered player | `xcast cast --buffered` |
| Look for only one kind of TV | `xcast scan --protocol chromecast` or `miracast` |
| Connect by the Wi-Fi Direct MAC from a scan | `xcast cast 02:11:22:33:44:55` |
| Choose the name the TV sees for your laptop | `xcast cast --name "Demo Laptop"` |
| Reuse the current Wi-Fi Direct name without a sudo prompt | `xcast cast --keep-name` |
| Use less bandwidth | `xcast cast --720p` |
| Choose a specific Wi-Fi Direct adapter | `xcast cast --interface p2p-dev-wlan0` |
| See all casting options | `xcast cast --help` |

xcast prefers **1080p at 30 fps** and, on Miracast, falls back to a mode your TV offers. Look for `Selected 1920x1080 at 30 fps` in the terminal. You can combine options such as `xcast cast --720p --audio`.

### Why did xcast ask for sudo?

Some systems require administrator access to set the Wi-Fi Direct name. Only the `wpa_cli` naming command needs that access. Run xcast itself as your regular user.

Nearby Wi-Fi Direct peers can see the name. The default is `<username>-xcast`. Use `--name` for a custom name of up to 32 UTF-8 bytes, or `--keep-name` to leave the current name alone. The name can persist until the Wi-Fi service restarts. Your system hostname and saved Wi-Fi profiles stay unchanged.

If automatic naming fails, xcast warns you and continues with the current name. If you explicitly request a name and xcast can't set it, casting stops before discovery.

## Troubleshooting

| What happened | What to try |
| --- | --- |
| `xcast: command not found` | Run `~/.local/bin/xcast doctor`. If that works, add `~/.local/bin` to your PATH. |
| No Wi-Fi Direct device | Run `nmcli device` and look for `wifi-p2p`. Check `iw list` for `P2P-client`, `P2P-GO`, and supported interface combinations. |
| TV missing from the list | Keep Screen Share open and run `xcast scan --seconds 25`. Look for `Miracast` next to the TV. Printers and other nearby devices may also appear. |
| Chromecast missing from the list | Check that `avahi-daemon` is running and that the TV is on the same network. Guest networks and client isolation block discovery. |
| Chromecast stutters | Raise the delay with `--delay 400`, or try `--720p`. |
| The TV did not fetch the stream | With `--buffered`, allow inbound TCP port 7237 from the TV in your firewall. |
| Pairing times out | Check for a prompt on the TV. On systemd systems, run `journalctl -b -u NetworkManager -n 80` and look for Wi-Fi Direct or DHCP errors. |
| Wi-Fi Direct connects but the TV never calls back | Check that the firewall allows inbound TCP port 7236 from the Wi-Fi Direct group on the interface xcast prints. |
| Black screen or stuttering | Try `xcast cast --pattern --720p`. If the pattern works, check the selected X11 output and FFmpeg messages. |
| No sound | Audio is off by default. Try `xcast cast --pattern --audio` and check the audio source in `xcast doctor`. The TV needs stereo AAC support. |

For a detailed connection log without sharing your desktop, run the following command. Remove device names and addresses before posting logs.

```sh
xcast cast --pattern --debug
```

## Update or uninstall

To update a Git checkout and reinstall, run these commands from the repo folder.

```sh
git pull --ff-only
python3 install.py
```

To remove the installed executable, run this from the same folder. It leaves your system packages in place.

```sh
python3 install.py --uninstall
```

<details>
<summary>Build a portable copy, run tests, or explore the code</summary>

### Portable executable

```sh
python3 install.py --bin-dir dist
./dist/xcast doctor
```

Copy `dist/xcast` and [LICENSE](LICENSE) to the other machine. Preserve the executable bit or run `chmod +x xcast` after copying. The destination still needs the system dependencies.

### Tests

```sh
python3 -B -m unittest discover -v
```

The tests use a simulated TV on loopback, check the RTP packets, and decode a video frame. A simulated Chromecast checks casting and the MP4 stream, which needs the `openssl` command. They don't capture your desktop or pair with a real TV.

### How it works

- [identity.py](cast/identity.py) sets the Wi-Fi Direct sender name before discovery.
- [network.py](cast/network.py) uses NetworkManager to discover receivers and create a temporary Wi-Fi Direct connection.
- [wfd.py](cast/wfd.py) negotiates the video mode and optional audio with the TV over RTSP.
- [discovery.py](cast/discovery.py) finds Chromecasts through Avahi.
- [chromecast.py](cast/chromecast.py) controls the Chromecast and, with `--buffered`, keeps its media player close to live.
- [mirroring.py](cast/mirroring.py) sends encrypted video and audio to the Chromecast over RTP/UDP and resends lost packets.
- [stream.py](cast/stream.py) serves the live MP4 stream for `--buffered` over HTTP.
- [media.py](cast/media.py) captures X11 with FFmpeg and encodes H.264 video and optional stereo AAC, as MPEG-TS over RTP/UDP for Miracast and H.264 with Opus audio, or fragmented MP4, for Chromecast.

xcast mirrors an existing desktop to one receiver. It doesn't create an extended desktop or support HDCP, PIN pairing, remote input, or Miracast over an existing LAN.

Useful references include the [Wi-Fi Display specification](https://raw.githubusercontent.com/wiki/albfan/miraclecast/files/Wi-Fi_Display_Technical_Specification_v2.1_0.pdf), Google's [Open Screen](https://chromium.googlesource.com/openscreen/) Cast Streaming library, NetworkManager's [Wi-Fi Direct API](https://networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.Device.WifiP2P.html), and [GNOME Network Displays](https://github.com/GNOME/gnome-network-displays).

</details>

## Credits and license

I used [OpenAI Codex](https://openai.com/codex/) to help write and test xcast.

Copyright © 2026 Shashank Bhosagi. This project uses the [MIT License](LICENSE) from GitHub's license templates.
