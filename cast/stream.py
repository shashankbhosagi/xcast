"""Serve a live FFmpeg stream to one TV over HTTP."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import subprocess
import threading
import time

HTTP_PORT = 7237


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20  # Give up on a TV that stops reading, e.g. while paused.

    def log_message(self, *_args):
        pass

    def allowed(self):
        owner = self.server.owner
        if self.client_address[0] != owner.client or self.path != owner.path:
            self.send_error(404)
            return False
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        return True

    def do_HEAD(self):
        self.allowed()

    def do_GET(self):
        try:
            if self.allowed():
                self.server.owner.send(self.wfile)
        except OSError:
            pass  # The TV closed the connection or stopped reading.


class Server:
    """Run a fresh encoder for each request, so playback always begins live."""

    def __init__(self, host, port, client, command):
        self.client = client
        self.command = command
        self.path = f"/{secrets.token_urlsafe(16)}.mp4"
        self.started = None
        self.failure = None
        self.process = None
        self.closed = False
        self.lock = threading.Lock()
        self.http = ThreadingHTTPServer((host, port), Handler)
        self.http.daemon_threads = True
        self.http.owner = self
        self.port = self.http.server_port
        self.url = f"http://{host}:{self.port}{self.path}"
        self.thread = threading.Thread(target=self.http.serve_forever, args=(0.1,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        with self.lock:
            self.closed = True
            process = self.process
        if process:
            end(process)
        self.http.shutdown()
        self.http.server_close()

    def send(self, output):
        with self.lock:
            if self.closed:
                return
            previous = self.process
            # Handle Ctrl+C in xcast rather than in FFmpeg.
            process = self.process = subprocess.Popen(
                self.command, stdout=subprocess.PIPE, start_new_session=True)
            self.started = time.monotonic()
        if previous:
            end(previous)
        try:
            while data := process.stdout.read1(65536):
                output.write(data)
            with self.lock:
                # End of output is only a failure if nobody asked for it.
                if self.process is process and not self.closed:
                    self.failure = process.wait()
        finally:
            end(process)
            process.stdout.close()

    def check(self):
        if self.failure is not None:
            raise RuntimeError(f"FFmpeg exited ({self.failure}). See the encoder output above.")


def end(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
