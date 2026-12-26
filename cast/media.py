"""X11 region selection and FFmpeg encoding for RTP/MPEG-TS and MP4 output."""

from dataclasses import dataclass
import os
import re
import secrets
import socket
import subprocess


def output(*args):
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, timeout=8)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{args[0]}: {exc.output.strip()}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{args[0]} did not respond") from exc


def check_ffmpeg(*muxers, encoders=()):
    for flag, required in [("-devices", ("x11grab",)), ("-encoders", ("libx264 ", *encoders)),
                           ("-muxers", muxers or ("rtp_mpegts",))]:
        available = output("ffmpeg", "-hide_banner", flag)
        for name in required:
            if name not in available:
                raise RuntimeError(f"FFmpeg lacks {name.strip()}")


@dataclass(frozen=True)
class Region:
    width: int
    height: int
    x: int = 0
    y: int = 0


def regions(query):
    size = re.search(r"current (\d+) x (\d+)", query)
    if not size:
        raise RuntimeError("Cannot determine X11 framebuffer size from xrandr")
    result = {"desktop": Region(int(size[1]), int(size[2]))}
    for match in re.finditer(
        r"^(\S+) connected (?:primary )?(\d+)x(\d+)\+(\d+)\+(\d+)", query, re.M
    ):
        result[match[1]] = Region(*map(int, match.groups()[1:]))
    return result


def screens():
    if not os.environ.get("DISPLAY"):
        raise RuntimeError("DISPLAY is unset. Run from a terminal in your i3 session.")
    return regions(output("xrandr", "--current"))


def capture(name):
    available = screens()
    if name not in available:
        raise RuntimeError("Select --output from " + ", ".join(available))
    region = available[name]
    print(f"Sharing {name} ({region.width}x{region.height} at +{region.x}+{region.y})")
    return region


def monitor():
    sink = output("pactl", "get-default-sink").strip()
    name = f"{sink}.monitor"
    if name not in output("pactl", "list", "short", "sources").split():
        raise RuntimeError(f"No monitor for {sink}. Retry without --audio.")
    return name


def encoder(mode, region, audio, rate, x264_params):
    """FFmpeg inputs and H.264/AAC encoding shared by both kinds of receiver."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning"]
    fps = str(mode.fps)
    size = f"{mode.width}x{mode.height}"
    # Use FFmpeg's input defaults. Some builds only accept -thread_queue_size
    # on the output muxer, so setting it on either capture device fails at startup.
    if region:
        cmd += ["-f", "x11grab", "-framerate", fps,
                "-video_size", f"{region.width}x{region.height}", "-i",
                f"{os.environ['DISPLAY']}+{region.x},{region.y}"]
    else:
        cmd += ["-re", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}"]
    if audio:
        if region:
            cmd += ["-f", "pulse", "-i", audio]
        else:
            cmd += ["-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
        cmd += ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "160k",
                "-af", "aresample=async=1"]
    # Keep native desktop pixels when the capture and negotiated mode match.
    if region and (region.width, region.height) != (mode.width, mode.height):
        vf = (f"scale={mode.width}:{mode.height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
              f"pad={mode.width}:{mode.height}:(ow-iw)/2:(oh-ih)/2,setsar=1")
        cmd += ["-vf", vf]
    return cmd + [
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-profile:v", "baseline" if mode.profile == 1 else "high",
        "-level:v", "4.0" if mode.level == 4 else "3.1",
        "-preset", "veryfast", "-tune", "zerolatency",
        "-g", fps, "-bf", "0", "-x264-params", x264_params,
        "-b:v", f"{rate}k", "-maxrate", f"{rate}k", "-bufsize", f"{rate//2}k",
    ]


def command(mode, region, audio, destination):
    rate = 12000 if mode.height == 1080 else 4500
    cmd = encoder(mode, region, audio, rate, "aud=1:repeat-headers=1:scenecut=0")
    if audio:
        cmd += ["-streamid", "1:4352"]
    return cmd + [
        "-streamid", "0:4113", "-muxdelay", "0", "-flush_packets", "1",
        "-f", "rtp_mpegts", "-rtp_muxer_options", "payload_type=33",
        "-mpegts_muxer_options", "mpegts_pmt_start_pid=256:mpegts_start_pid=4113:pcr_period=20",
        destination,
    ]


def mp4_command(mode, region, audio):
    """Encode a live fragmented MP4 to stdout."""
    rate = 8000 if mode.height == 1080 else 4000
    # The TV buffers by size as well as time. Padding to a constant bitrate
    # stops a mostly still desktop from falling several seconds further behind.
    cmd = encoder(mode, region, audio, rate, "nal-hrd=cbr:force-cfr=1:scenecut=0")
    return cmd + [
        "-minrate", f"{rate}k", "-movflags", "empty_moov+default_base_moof+frag_keyframe",
        "-frag_duration", "500000", "-flush_packets", "1", "-f", "mp4", "pipe:1",
    ]


def mirror_rate(mode):
    return 8000 if mode.height == 1080 else 4000


def mirror_commands(mode, region, audio):
    """Encode video as FLV and audio as Ogg Opus, each to its own stdout.

    Separate processes keep either one from holding the other back.
    """
    rate = mirror_rate(mode)
    video = encoder(mode, region, None, rate, "scenecut=0:ref=1")
    # A small rate buffer keeps keyframes short enough to arrive in time.
    video[video.index("-bufsize") + 1] = f"{rate//5}k"
    video += ["-flush_packets", "1", "-flvflags", "no_duration_filesize", "-f", "flv", "pipe:1"]
    if not audio:
        return video, None
    sound = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning"]
    if region:
        sound += ["-f", "pulse", "-fragment_size", "1920", "-i", audio]
    else:
        sound += ["-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    sound += ["-af", "aresample=async=1", "-c:a", "libopus", "-ac", "2", "-ar", "48000",
              "-b:a", "128k", "-frame_duration", "10", "-page_duration", "10000",
              "-flush_packets", "1", "-f", "ogg", "pipe:1"]
    return video, sound


class Sender:
    def __init__(self, region, audio):
        self.region = region
        self.audio = audio
        self.process = None
        self.ports = []

    def reserve(self, local):
        # Hold an even RTP/odd RTCP pair between SETUP and FFmpeg taking over.
        for attempt in range(20):
            port = 20000 + 2 * secrets.randbelow(6000)
            try:
                for number in (port, port + 1):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    self.ports.append(sock)
                    sock.bind((local, number))
                self.local, self.port = local, port
                return port
            except OSError:
                self.release()
                if attempt == 19:
                    raise

    def release(self):
        for sock in self.ports:
            sock.close()
        self.ports.clear()

    def start(self, mode, peer, port):
        if self.process:
            return
        # Check for a competing LAN or VPN route before starting capture.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((peer, port))
            if probe.getsockname()[0] != self.local:
                raise RuntimeError("Route to TV does not use Wi-Fi Direct. Check VPN and subnet overlap.")
        url = (f"rtp://{peer}:{port}?pkt_size=1328&localaddr={self.local}"
               f"&localrtpport={self.port}&localrtcpport={self.port+1}")
        cmd = command(mode, self.region, self.audio, url)
        self.release()
        # Handle Ctrl+C in xcast and let stop() signal FFmpeg just once.
        self.process = subprocess.Popen(cmd, start_new_session=True)
        print(f"Starting stream to {peer}:{port}. Press Ctrl+C to stop.")

    def check(self):
        if self.process and self.process.poll() is not None:
            raise RuntimeError(f"FFmpeg exited ({self.process.returncode}). See the encoder output above.")

    def stop(self):
        self.release()
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None
