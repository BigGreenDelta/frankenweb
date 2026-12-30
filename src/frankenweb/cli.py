"""fw: the frankenweb command line.

fw engines config --show        merged config (in memory, never written)
fw engines lock [--local]       resolve pins, run the native lockers, write the lock
fw engines sync --locked        fill the store for the lock in use
fw engines verify               rehash the live generation (offline)
fw engines use <genid|previous> flip the live generation
fw engines status               engines, versions, rules, health, generations
fw engines gc [--keep N]        drop old generations
fw engines health --browser ID  launch one browser headless (child process), render a page
fw secrets load                 1Password Connect token on stdin to the launcher
                                (memory only)
fw secrets status               locked or unlocked, Connect vaults, sessions
fw fetch <url>                  one page through the core
fw stats [--days N] [--recent N]
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import config as config_mod
from . import control, hardening, lock, stats, store
from .corpus import RUN_TIMEOUT
from .kinds import browsers
from .mcp import probe
from .paths import Paths, resolve
from .util import ToolError


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cmd_config(paths: Paths, args) -> int:
    cfg = config_mod.load(paths)
    _print({"config_sha256": cfg.sha256, "has_local": cfg.has_local, "merged": cfg.merged})
    return 0


def cmd_lock(paths: Paths, args) -> int:
    out = lock.make(paths, local=args.local)
    print(f"wrote {out}")
    return 0


def cmd_sync(paths: Paths, args) -> int:
    if not args.locked:
        print("only --locked is supported: the lock is the truth", file=sys.stderr)
        return 2
    activate = "yes" if args.activate else ("no" if args.no_activate else "if-none")
    res = store.sync(paths, activate=activate)
    state = "built" if res.created else "already in the store"
    is_live = res.activated or store.read_pointer(paths, "current") == res.genid
    live = "live" if is_live else "not live (fw engines use " + res.genid + ")"
    print(f"generation {res.genid}: {state}, {live}")
    if res.live_problems:
        cur = store.read_pointer(paths, "current")
        print(f"the live generation {cur} fails verify:", file=sys.stderr)
        for problem in res.live_problems:
            print(f"  {problem}", file=sys.stderr)
        print(
            "it stays live; to switch: fw engines sync --locked --activate"
            f" (or fw engines use {res.genid})",
            file=sys.stderr,
        )
    return 0


def cmd_verify(paths: Paths, args) -> int:
    problems = store.verify(
        paths, args.generation, engines=set(args.engine) if args.engine else None
    )
    for p in problems:
        print(p, file=sys.stderr)
    if not problems:
        print("ok: every tree matches what sync recorded")
    return 1 if problems else 0


def cmd_use(paths: Paths, args) -> int:
    try:
        reply = control.call(paths.control_sock, {"cmd": "use", "target": args.target})
        if not reply.get("ok"):
            print(reply.get("error"), file=sys.stderr)
            return 1
        print(f"live generation {reply['generation']} (core restarted)")
    except control.Unreachable:
        genid = store.use(paths, args.target, check_files=False)
        print(
            f"live generation {genid} (no launcher running; pointer only, the files are"
            " checked when it starts)"
        )
    return 0


def cmd_status(paths: Paths, args) -> int:
    cur = store.read_pointer(paths, "current")
    out: dict = {
        "current": cur,
        "previous": store.read_pointer(paths, "previous"),
        "generations": [g.name for g in store.generations(paths)],
    }
    if cur:
        problems = store.verify(paths, cur)
        out["live_verify"] = {"ok": not problems, "problems": problems}
        if problems:
            print(
                f"the live generation {cur} fails verify; the launcher will not start the core"
                f" from it. {store.fix_hint(cur)}",
                file=sys.stderr,
            )
    try:
        cfg, lk = lock.choose(paths)
        out["lock"] = lk.path.name
        locked = lk.data.get("engines", {})
        out["engines"] = [
            {
                "id": s.id,
                "kind": s.kind,
                "enabled": s.enabled,
                "update": s.update,
                "run_mode": s.run_mode,
                "resolved": locked.get(s.id, {}).get("resolved"),
            }
            for s in cfg.specs()
        ]
    except (lock.LockError, config_mod.ConfigError) as exc:
        out["lock_error"] = str(exc)
    try:
        _code, body = control.core_request(paths.core_sock, "GET", "/v0/status", timeout=5)
        out["health"] = body.get("health")
        out["sessions"] = body.get("sessions")
    except control.Unreachable, OSError:
        out["health"] = "core not running"
    _print(out)
    return 0


def cmd_health(paths: Paths, args) -> int:
    """fw engines health --browser <id>: launch it headless in a child, render one page."""
    genid = args.generation or store.read_pointer(paths, "current")
    if not genid:
        raise store.StoreError("no live generation; run fw engines sync --locked")
    doc = store.resolved(paths, genid)
    entries = doc.get("browsers", {}).get("entries", {})
    if args.browser not in entries:
        raise store.StoreError(
            f"generation {genid} has no browser {args.browser!r} (it has {sorted(entries)})"
        )
    env = dict(os.environ)
    for k in ("defaults", "local", "store", "cache", "data", "run"):
        env[f"FW_{k.upper()}"] = str(getattr(paths, k))
    core_python = Path(doc["groups"]["core"]["venv"]) / "bin" / "python"
    res = browsers.health(core_python, entries[args.browser]["kind"], genid, env)
    _print({"browser": args.browser, "generation": genid, **res})
    return 0 if res.get("ok") else 1


def cmd_gc(paths: Paths, args) -> int:
    for d in store.gc(paths, args.keep):
        print(f"dropped {d}")
    return 0


def cmd_secrets_load(paths: Paths, args) -> int:
    # The token passes through this process: keep it from other processes of our uid
    # (and from core dumps) before it is read.
    hardening.no_dumps()
    data = sys.stdin.buffer.read()
    reply = control.call(paths.control_sock, {"cmd": "token"}, payload=data)
    del data
    if not reply.get("ok"):
        print(f"not loaded: {reply.get('error')}", file=sys.stderr)
        return 1
    print("token loaded; sessions unlocked")
    return 0


def cmd_secrets_status(paths: Paths, args) -> int:
    reply = control.call(paths.control_sock, {"cmd": "status"})
    out = {
        "sessions": reply.get("sessions"),
        "connect": reply.get("connect"),
        "generation": reply.get("generation"),
    }
    if args.check:
        try:
            _c, who = control.core_request(paths.core_sock, "GET", "/v0/secrets")
            out["connect_check"] = who
            _c, ses = control.core_request(paths.core_sock, "GET", "/v0/sessions")
            out["site_sessions"] = ses.get("sessions")
        except control.Unreachable as exc:
            out["connect_check"] = str(exc)
    if not args.quiet:
        _print(out)
    if out["sessions"] != "unlocked":
        return 3
    # Unlocked, but FW_OP_CONNECT_HOST is not set: nothing can be read.
    return 4 if out["connect"] == "off" else 0


def cmd_secrets_lock(paths: Paths, args) -> int:
    control.call(paths.control_sock, {"cmd": "lock"})
    print("token dropped; sessions locked")
    return 0


def cmd_fetch(paths: Paths, args) -> int:
    fmt = args.format if len(args.format) > 1 else args.format[0]
    body: dict = {"url": args.url, "format": fmt}
    if args.max_chars:
        body["max_chars"] = args.max_chars
    if args.server:
        hardening.no_dumps()
        try:
            code, out = probe.fetch(args.server, sys.stdin.buffer.read(probe.MAX_TOKEN + 1), body)
        except Exception:
            print(
                "Public fetch failed. Use HTTPS or loopback HTTP and pipe the bearer on stdin.",
                file=sys.stderr,
            )
            return 1
    else:
        code, out = control.core_request(paths.core_sock, "POST", "/v0/fetch", body)
    if code != 200:
        print(out.get("error", f"HTTP {code}"), file=sys.stderr)
        return 1
    print("\n\n".join(out["blocks"]))
    return 0


def cmd_stats(paths: Paths, args) -> int:
    if args.recent:
        _print(stats.recent(paths.stats_db, args.recent))
    else:
        _print(stats.summary(paths.stats_db, args.days))
    return 0


def cmd_corpus(paths: Paths, args: argparse.Namespace) -> int:
    """Weekly and host entry point. Only the host associates a status with a PR."""
    if args.commit is not None and not re.fullmatch("[0-9a-f]{40}", args.commit):
        print("expected a full commit SHA", file=sys.stderr)
        return 2
    try:
        report: dict = control.call(paths.control_sock, {"cmd": "corpus"}, timeout=RUN_TIMEOUT)
    except control.Unreachable, OSError, ValueError:
        report = {"ok": False, "parity_ok": False, "complete": False, "error": "launcher"}
    ok = report.get("ok") is True
    if args.commit:
        report["commit"] = args.commit
        report["commit_status"] = {
            "context": "frankenweb/corpus",
            "state": "success" if ok else "failure",
            "description": "No corpus regressions within budget"
            if ok
            else "Corpus update check failed",
        }
    if args.report:
        try:
            with NamedTemporaryFile(dir=args.report.parent, delete_on_close=False) as tmp:
                tmp.write((json.dumps(report, indent=2) + "\n").encode())
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, args.report)
        except OSError:
            print("could not write corpus report", file=sys.stderr)
            return 1
    _print(report)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fw", description="frankenweb")
    sub = ap.add_subparsers(dest="cmd", required=True)

    corpus = sub.add_parser("corpus").add_subparsers(dest="sub", required=True)
    p = corpus.add_parser("run", help="compare the locked candidate with current")
    p.add_argument("--report", type=Path, help="write the JSON report here")
    p.add_argument("--commit", help="include a commit status payload for this full SHA")
    p.set_defaults(fn=cmd_corpus)

    eng = sub.add_parser("engines").add_subparsers(dest="sub", required=True)
    p = eng.add_parser("config")
    p.add_argument("--show", action="store_true")
    p.set_defaults(fn=cmd_config)
    p = eng.add_parser("lock")
    p.add_argument("--local", action="store_true")
    p.set_defaults(fn=cmd_lock)
    p = eng.add_parser("sync")
    p.add_argument("--locked", action="store_true")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--activate", action="store_true", help="make the new generation live")
    g.add_argument("--no-activate", action="store_true", help="never make it live")
    p.set_defaults(fn=cmd_sync)
    p = eng.add_parser("verify")
    p.add_argument("--generation")
    p.add_argument("--engine", action="append", help="verify one engine and its shared artifacts")
    p.set_defaults(fn=cmd_verify)
    p = eng.add_parser("use")
    p.add_argument("target")
    p.set_defaults(fn=cmd_use)
    eng.add_parser("status").set_defaults(fn=cmd_status)
    p = eng.add_parser("health", help="launch one browser headless and render a page")
    p.add_argument("--browser", required=True)
    p.add_argument("--generation")
    p.set_defaults(fn=cmd_health)
    p = eng.add_parser("gc")
    p.add_argument("--keep", type=int, default=5)
    p.set_defaults(fn=cmd_gc)

    sec = sub.add_parser("secrets").add_subparsers(dest="sub", required=True)
    sec.add_parser("load", help="read the token from stdin").set_defaults(fn=cmd_secrets_load)
    sec.add_parser("load-mcp", help="read the web bearer from stdin").set_defaults(fn=probe.command)
    p = sub.add_parser("mcp-check", help="verify web readiness with the bearer on stdin")
    p.add_argument("--server", required=True)
    p.add_argument("--generation")
    p.add_argument("--search", action="store_true", help="also require fresh SearXNG results")
    p.set_defaults(fn=probe.command)
    p = sec.add_parser("status")
    p.add_argument("--check", action="store_true", help="also check Connect and the site sessions")
    p.add_argument(
        "--quiet",
        action="store_true",
        help="exit 0 unlocked, 3 locked, 4 Connect off (FW_OP_CONNECT_HOST not set)",
    )
    p.set_defaults(fn=cmd_secrets_status)
    sec.add_parser("lock").set_defaults(fn=cmd_secrets_lock)

    p = sub.add_parser("fetch")
    p.add_argument("url")
    p.add_argument("--format", nargs="+", choices=("markdown", "json"), default=["markdown"])
    p.add_argument("--max-chars", type=int)
    p.add_argument("--server", help="public URL, bearer on stdin (default: core.sock)")
    p.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("stats")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--recent", type=int, default=0)
    p.set_defaults(fn=cmd_stats)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = resolve()
    try:
        return args.fn(paths, args)
    except (
        config_mod.ConfigError,
        lock.LockError,
        store.StoreError,
        control.Unreachable,
        FileNotFoundError,
        ToolError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
