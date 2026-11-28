"""Loopback fixture for classroom requests and interrupted HTTP replies."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, RemoteDisconnected
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread

from tests import Classroom, STATIONS, serve


@dataclass
class Pause:
    path: str | None
    phase: str
    drop: bool
    reached: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)

    def disconnect(self, phase):
        if phase != self.phase:
            return False
        self.reached.set()
        return not self.release.wait(10) or self.drop


class Relay:
    def __init__(self):
        self.target = None
        self._pause = None
        self._lock = Lock()

    @contextmanager
    def pause(self, path=None, *, phase="after", drop=False):
        if phase not in ("before", "after"):
            raise ValueError("phase must be before or after")
        gate = Pause(path, phase, drop)
        with self._lock:
            if self._pause is not None:
                raise RuntimeError("relay already has a pause")
            self._pause = gate
        try:
            yield gate
        finally:
            with self._lock:
                if self._pause is gate:
                    self._pause = None
            gate.release.set()

    def _take_pause(self, path):
        with self._lock:
            gate = self._pause
            if gate is not None and (gate.path is None or gate.path == path):
                self._pause = None
                return gate
        return None

    def handler(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.close_connection = True
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                gate = relay._take_pause(self.path)
                if gate is not None and gate.disconnect("before"):
                    return
                target = relay.target
                try:
                    if target is None:
                        raise OSError("upstream stopped")
                    conn = HTTPConnection("127.0.0.1", target, timeout=8)
                    try:
                        conn.request("POST", self.path, body, {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        status, payload = response.status, response.read()
                    finally:
                        conn.close()
                except (OSError, HTTPException):
                    status, payload = 503, b"{\"error\":\"fixture_upstream_unavailable\"}"
                if gate is not None and gate.disconnect("after"):
                    return
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        return Handler


@contextmanager
def serve_process(module, path, flags, env):
    argv = [sys.executable, "-B", "-m", module, "--db", str(path), "--port", "0", *flags]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=env) as process:
        started = Queue()
        reader = Thread(target=lambda: started.put(process.stdout.readline()), daemon=True)
        reader.start()
        try:
            line = started.get(timeout=10)
            if not line:
                raise RuntimeError(f"{module} exited before reporting its port")
            yield json.loads(line)["port"]
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            reader.join(timeout=5)


@contextmanager
def workshop():
    with tempfile.TemporaryDirectory(prefix="classroom-swap-") as folder, ExitStack() as lifetime:
        room = Classroom(Path(folder), False)
        relays = {node: Relay() for node in ("coach", *STATIONS)}
        ports = {node: lifetime.enter_context(serve(relay.handler())) for node, relay in relays.items()}
        room.coach_port = ports["coach"]
        room.ports = {role: ports[role] for role in STATIONS}
        env = os.environ.copy()
        env["POINTWISE_STATION_PORTS"] = json.dumps({station: ports[role] for role, station in STATIONS.items()})
        stores = {node: lifetime.enter_context(ExitStack()) for node in relays}

        def restart(node):
            relays[node].target = None
            stores[node].close()
            if node == "coach":
                module, filename, flags = "intake.http", "coach.sqlite", []
            else:
                station = STATIONS[node]
                module, filename = "pedal.http", station + ".sqlite"
                flags = ["--coach-port", str(room.coach_port), "--role", node, "--station", station]
            relays[node].target = stores[node].enter_context(serve_process(module, room.folder / filename, flags, env))

        for node in relays:
            restart(node)
        yield room, relays, restart


def main():
    with workshop() as (room, relays, restart), ThreadPoolExecutor(max_workers=1) as calls:
        room.start(14)
        with relays["B"].pause("/beat", drop=True) as gate:
            result = calls.submit(room.press, "B", 14)
            if not gate.reached.wait(5):
                raise RuntimeError("beta did not reply")
            unseen = room.read()
            assert unseen["state"] == "waiting" and unseen["cues"] == []
            restart("B")
        try:
            result.result(timeout=10)
        except RemoteDisconnected:
            pass
        else:
            raise AssertionError("expected transport to lose the station reply")
        saved = room.station("B", "/receipt", round_id="R", station_id="beta", request_id="b14")
        assert saved == {"round_id": "R", "station_id": "beta", "action": "press", "beat": 14,
                         "request_id": "b14", "from_beat": None}
        assert room.press("B", 14) == saved
        room.press("A", 14)
        room.send("B", [14])
        room.send("A", [14])
        known = room.read()
        assert known["cues"] == [{"sequence": 1, "kind": "pair", "members": [
            {"station_id": "alpha", "role": "A", "beat": 14, "event_id": "a14"},
            {"station_id": "beta", "role": "B", "beat": 14, "event_id": "b14"},
        ]}]
        print(json.dumps({"unseen": unseen, "recovered_receipt": saved, "issued": known}, ensure_ascii=False))


if __name__ == "__main__":
    main()
