"""Launcher-side comparison. Standard library only. No activation or status writes."""

import http.client
import json
import math
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .. import control, store, supervisor
from ..paths import Paths
from ..secrets import frame
from . import ASSERTIONS, CHECKS, DEFAULT_BUDGET, STOPS, Corpus, load
from .proof import Challenge, pipe

CASE_PATH = "/v0/corpus/case"
STAGE = ["-P", "-m", "frankenweb.corpus.stage"]
GENERATION = re.compile("[0-9a-f]{16}")
TIMEOUT = DEFAULT_BUDGET + 10
type Fetch = Callable[[dict], tuple[int, dict]]


@dataclass(frozen=True)
class Endpoint:
    fetch: Fetch
    key: bytes = field(repr=False)


def ready(paths: Paths, generation: str) -> bool:
    code, body = control.core_request(paths.core_sock, "GET", "/health", timeout=5)
    return code == 200 and body.get("ok") is True and body.get("generation") == generation


def reserve(paths: Paths, cap: int) -> bool:
    """Count starts in UTC across restarts and callers. Failures still count."""
    paths.data.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(paths.data / "corpus.sqlite")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS starts(day TEXT PRIMARY KEY,n INTEGER NOT NULL)")
        cur = db.execute(
            "INSERT INTO starts VALUES (?,1) ON CONFLICT(day) DO UPDATE SET n=n+1 WHERE n<?",
            (datetime.now(UTC).date().isoformat(), cap),
        )
        return cur.rowcount == 1


def staged(port: int, key: str, body: dict) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
    with closing(conn):
        conn.request(
            "POST",
            CASE_PATH,
            json.dumps(body),
            {"x-fw-corpus": key, "content-type": "application/json"},
        )
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read(4097))


def checked(
    endpoint: Endpoint, generation: str, digest: str, case_id: str, session: str = "none"
) -> dict:
    request = {
        "generation": generation,
        "digest": digest,
        "id": case_id,
        "nonce": secrets.token_hex(32),
    }
    challenge = Challenge(endpoint.key, request)
    started = time.monotonic()
    code, out = endpoint.fetch(request.copy())
    if (
        code != 200
        or time.monotonic() - started > TIMEOUT
        or not isinstance(out, dict)
        or set(out) != {"generation", "id", "status", "wall_s", "failed", "stop", "proof"}
        or out["generation"] != generation
        or out["id"] != case_id
        or out["status"] not in ("ok", "partial", "blocked", "error")
        or type(out["wall_s"]) not in (int, float)
        or not math.isfinite(out["wall_s"])
        or not 0 <= out["wall_s"] <= TIMEOUT
        or not isinstance(out["failed"], list)
        or any(
            name not in ASSERTIONS | CHECKS | {"profile"}
            and not re.fullmatch(r"(?:blocks|must_contain|must_not_contain)\[[0-9]{1,3}\]", name)
            for name in out["failed"]
        )
        or (out["stop"] is not None and out["stop"] not in STOPS)
    ):
        raise ValueError("invalid corpus reply")
    result = challenge.verify(out, session)
    return {k: result[k] for k in ("status", "wall_s", "failed", "stop")}


def compare(
    corpus: Corpus, report: dict, candidate: Endpoint, live: Endpoint, stop: threading.Event
) -> None:
    """Space both generations together, including repeated signed-in and guest cases."""
    due: dict[str, float] = {}
    report.update(ok=False, parity_ok=False, complete=False)
    green = bool(corpus.cases)
    clean = True
    for key, case in corpus.cases.items():
        host = urlsplit(case["url"]).hostname or ""
        domain = max(
            (d for d in corpus.pace if host == d or host.endswith("." + d)), key=len, default=host
        )
        gap = corpus.pace.get(domain, corpus.pace["default"])
        row: dict = {"id": key}
        report["cases"].append(row)
        for side, fetch in (("candidate", candidate), ("live", live)):
            if stop.wait(max(0, due.get(domain, 0) - time.monotonic())):
                raise InterruptedError
            session = case.get("session", "none")
            result = checked(fetch, report[side], corpus.digest, key, session)
            if (
                result["wall_s"] > case["expect"].get("max_wall_s", DEFAULT_BUDGET)
                and "max_wall_s" not in result["failed"]
            ):
                result["failed"].append("max_wall_s")
            if (
                result["status"] not in case["expect"]["status"]
                and "status" not in result["failed"]
            ):
                result["failed"].append("status")
            row[side] = result
            due[domain] = time.monotonic() + gap
            if result["stop"] or "cost" in result["failed"]:
                report["error"] = result["stop"] or "cost"
                return
            if "profile" in result["failed"] or (
                session != "none"
                and (result["status"] != "ok" or "whose-prices-line" in result["failed"])
            ):
                report["error"] = "profile"
                return
        new, old = row["candidate"], row["live"]
        regression = sorted(set(new["failed"]) - set(old["failed"]))
        rank = {"ok": 3, "partial": 2, "blocked": 1, "error": 0}
        if rank[new["status"]] < rank[old["status"]] and "status" not in regression:
            regression.append("status")
        row["regressions"] = regression
        green &= not regression and "max_wall_s" not in new["failed"]
        clean &= not new["failed"] and not old["failed"]
    if stop.is_set():
        raise InterruptedError
    report.update(ok=green, parity_ok=green and clean, complete=bool(corpus.cases))


class Runner:
    def __init__(
        self,
        paths: Paths,
        env: Callable[[Paths], dict[str, str]],
        handoff: Callable[[socket.socket], None],
    ) -> None:
        self.paths = paths
        self.env = env
        self.handoff = handoff
        self.busy = threading.Lock()
        self.lock = threading.Lock()
        self.child: subprocess.Popen | None = None
        self.cancel = threading.Event()
        self.closed = False
        self._instance: bytes | None = None

    def new_instance(self) -> int:
        """Rotate on every live child start, even for the same generation."""
        self._instance = secrets.token_bytes(32)
        return pipe(self._instance)

    def live_endpoint(self) -> Endpoint:
        instance = self._instance
        if not instance:
            raise RuntimeError("no live instance")

        def fetch(body: dict) -> tuple[int, dict]:
            if self._instance != instance:
                raise RuntimeError("live instance changed")
            result = self.live(body)
            if self._instance != instance:
                raise RuntimeError("live instance changed")
            return result

        return Endpoint(fetch, instance)

    def interrupt(self, *, close: bool = False) -> None:
        """Shutdown or a token change must also stop the child holding its copy."""
        with self.lock:
            self.closed |= close
            self.cancel.set()
            if self.child:
                supervisor.kill_group(self.child)

    @contextmanager
    def process(
        self, argv: list[str], paths: Paths, fds: tuple[int, ...] = ()
    ) -> Generator[subprocess.Popen]:
        with self.lock:
            if self.cancel.is_set() or self.closed:
                raise InterruptedError
            proc = supervisor.spawn(
                argv,
                self.env(paths),
                pass_fds=fds,
                stdout=subprocess.DEVNULL if fds else subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self.child = proc
        try:
            yield proc
        finally:
            with self.lock:
                supervisor.kill_group(proc)
                if proc.stdout:
                    proc.stdout.close()
                self.child = None

    def sync(self, paths: Paths, live: str) -> str:
        # A child owns uv and other installers so the launcher reaper sees one known pid.
        with self.process([sys.executable, *STAGE, "sync", live], paths) as proc:
            out, _ = proc.communicate(timeout=900)
            genid = out.decode().strip()
            if proc.returncode or not GENERATION.fullmatch(genid):
                raise RuntimeError("sync failed")
            return genid

    @contextmanager
    def candidate(self, paths: Paths, genid: str) -> Generator[Endpoint]:
        if store.verify(paths, genid):
            raise RuntimeError("candidate failed verify")
        venv = Path(store.resolved(paths, genid)["groups"]["core"]["venv"])
        parent, child = socket.socketpair()
        with parent, child, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            key = secrets.token_hex(32)
            fds = (listener.fileno(), child.fileno())
            argv = [str(venv / "bin" / "python"), *STAGE, genid, *map(str, fds)]
            with self.process(argv, paths, fds) as proc:
                child.close()
                parent.settimeout(60)
                parent.sendall(frame(key.encode()))
                self.handoff(parent)
                instance = secrets.token_bytes(32)
                parent.sendall(frame(instance))
                if parent.recv(1) != b"1":
                    raise RuntimeError("startup failed")

                def fetch(body: dict) -> tuple[int, dict]:
                    if proc.poll() is not None:
                        raise RuntimeError("candidate exited")
                    return staged(port, key, body)

                yield Endpoint(fetch, instance)
                if proc.poll() is not None:
                    raise RuntimeError("candidate exited")
            # A forced kill or failed cleanup must not certify a comparison.
            if parent.recv(1) != b"0":
                raise RuntimeError("candidate cleanup failed")

    def run(self) -> dict:
        if not self.busy.acquire(blocking=False):
            return {"ok": False, "complete": False, "parity_ok": False, "error": "busy"}
        report: dict = {"ok": False, "parity_ok": False, "complete": False, "cases": []}
        phase = "policy"
        try:
            with self.lock:
                if self.closed:
                    raise InterruptedError
                self.cancel.clear()
            corpus = load(self.paths.defaults)
            report["digest"] = corpus.digest
            phase = "live"
            endpoint = self.live_endpoint()
            live = store.read_pointer(self.paths, "current")
            if not live or not GENERATION.fullmatch(live) or not ready(self.paths, live):
                raise ValueError("no live generation")
            report["live"] = live
            if not reserve(self.paths, corpus.cap):
                return {**report, "error": "daily-limit"}
            phase = "sync"
            with TemporaryDirectory(dir=self.paths.run) as tmp:
                paths = replace(self.paths, run=Path(tmp), cache=Path(tmp) / "cache")
                genid = self.sync(paths, live)
                report["candidate"] = genid
                phase = "startup"
                # Pin both trees against gc and pointer changes until cleanup.
                with store.locked(paths), self.candidate(paths, genid) as fetch:
                    if live != store.read_pointer(paths, "current"):
                        raise RuntimeError("live changed")
                    phase = "comparison"
                    compare(corpus, report, fetch, endpoint, self.cancel)
            if self._instance != endpoint.key:
                raise RuntimeError("live instance changed")
            return report
        except Exception:  # noqa: BLE001 - never export process output, paths or exception text
            return {
                **report,
                "ok": False,
                "parity_ok": False,
                "complete": False,
                "error": "interrupted" if self.cancel.is_set() else phase,
            }
        finally:
            self.busy.release()

    def live(self, body: dict) -> tuple[int, dict]:
        return control.core_request(self.paths.core_sock, "POST", CASE_PATH, body, timeout=TIMEOUT)
