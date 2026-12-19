#!/usr/bin/env python3
"""Tiny HTTP status page (Railway health/debug only). Not used by the game."""
import json
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
BIND = int(sys.argv[2]) if len(sys.argv) > 2 else 8080
GAME_PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 7778
START = time.time()


def port_ok(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/health"):
            ok = port_ok(GAME_PORT)
            self._send(200 if ok else 503, b"ok\n" if ok else b"game port closed\n")
            return
        payload = json.dumps(
            {
                "server": "OxideRevival 5X",
                "game_port": GAME_PORT,
                "game_port_listening": port_ok(GAME_PORT),
                "uptime_sec": round(time.time() - START),
                "hint": "players connect to the Railway TCP proxy host:port, not here",
            },
            ensure_ascii=False,
            indent=2,
        ).encode()
        self._send(200, payload)

    def log_message(self, *a):  # keep logs quiet
        pass


if __name__ == "__main__":
    try:
        ThreadingHTTPServer((HOST, BIND), H).serve_forever()
    except OSError as exc:  # порт уже занят старым процессом — не роняем сервер
        print(f"health: {BIND} занят ({exc}); статус-страница отключена", flush=True)
