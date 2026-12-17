"""A wake is only a hint to fetch from the authenticated source."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import hmac
import os
import threading

from .config import ConfigError


def listener(port, routes, events):
    keys = {}
    for name, route in routes.items():
        if "wake_token_env" not in route:
            continue
        secret = os.environ.get(route["wake_token_env"], "")
        if not secret.isascii() or len(secret) < 32 or any(c.isspace() for c in secret):
            raise ConfigError(
                f"Set a random wake token of at least 32 ASCII characters for {name}."
            )
        keys["/wake/" + name] = ("Bearer " + secret, events[name])
    if not keys:
        return None

    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass

        def do_POST(self):
            entry = keys.get(self.path)
            auth = self.headers.get("Authorization", "")
            if entry and auth.isascii() and hmac.compare_digest(auth, entry[0]):
                entry[1].set()
                self.send_response(202)
            else:
                self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True

    server = HTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
