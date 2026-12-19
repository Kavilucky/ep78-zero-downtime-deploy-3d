"""Демонстрационное HTTP-приложение: readiness после прогрева, счетчик запросов и SIGTERM."""
import json
import os
import queue
import signal
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SLOT = os.environ.get("SLOT", "blue")
WARMUP = float(os.environ.get("WARMUP_SECONDS", "3"))
cache = {}
pool = queue.Queue(maxsize=4)
ready = threading.Event()
stopping = threading.Event()
lock = threading.Lock()
active = 0


def warm_resources():
    # SQLite иллюстрирует пул: в реальном приложении здесь подключается его фактическая БД.
    time.sleep(WARMUP)
    for _ in range(pool.maxsize):
        connection = sqlite3.connect(":memory:", check_same_thread=False)
        connection.execute("SELECT 1").fetchone()
        pool.put(connection)
    cache["welcome"] = "Blue-Green demo"
    ready.set()


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Release-Slot", SLOT)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        global active
        path = urlparse(self.path)
        if path.path == "/health":
            healthy = ready.is_set() and not stopping.is_set() and bool(cache)
            con = None
            if healthy:
                try:
                    con = pool.get(timeout=0.5)
                    con.execute("SELECT 1").fetchone()
                except (queue.Empty, sqlite3.Error):
                    healthy = False
                finally:
                    if con is not None:
                        pool.put(con)
            self.reply(200 if healthy else 503, {"ready": healthy, "slot": SLOT})
            return
        if path.path == "/active":
            with lock:
                count = active
            self.reply(200, {"active": count, "slot": SLOT})
            return
        with lock:
            active += 1
        try:
            if not ready.is_set() or stopping.is_set():
                self.reply(503, {"error": "not ready", "slot": SLOT})
                return
            if path.path == "/slow":
                try:
                    delay = min(15, max(0, float(parse_qs(path.query).get("seconds", ["5"])[0])))
                except ValueError:
                    self.reply(400, {"error": "invalid seconds"})
                    return
                time.sleep(delay)
            elif path.path != "/":
                self.reply(404, {"error": "not found"})
                return
            self.reply(200, {"slot": SLOT, "message": cache["welcome"]})
        finally:
            with lock:
                active -= 1


class Server(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True


def main():
    server = Server(("0.0.0.0", 8000), Handler)

    def shutdown(_signum, _frame):
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    warmer = threading.Thread(target=warm_resources, daemon=True)
    warmer.start()
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
        warmer.join()
        while not pool.empty():
            pool.get_nowait().close()


if __name__ == "__main__":
    main()
