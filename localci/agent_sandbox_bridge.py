"""Standard-library loopback adapter copied to the networkless review image.

This entire process is untrusted. Only the worker decides which requests to send.
The CLI's output goes to stderr, leaving stdout exclusively for inference frames.
"""

import base64
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class Bridge(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            size = -1
        if not 0 <= size <= 10 * 1024 * 1024:
            self.send_error(413)
            return
        encoded = base64.b64encode(self.rfile.read(size)).decode()
        frame = [self.path, encoded]
        session = self.headers.get("x-opencode-session")
        if session and self.path.startswith("/opencode-go/"):
            frame.append(session)  # The worker validates it; no other header is passed on.
        print(json.dumps(frame), flush=True)
        try:
            status, mime, payload = json.loads(sys.stdin.buffer.readline())
            body = base64.b64decode(payload, validate=True)
        except (ValueError, TypeError):
            self.send_error(502, "Worker relay unavailable")
            return
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with HTTPServer(("127.0.0.1", 18765), Bridge) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        result = subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=sys.stderr)
        raise SystemExit(result.returncode)
