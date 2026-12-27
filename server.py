"""Local HTTP service for the central runbook.

Serves one page and a small JSON API on 127.0.0.1. It is the boundary between any web
page in the user's browser and a file agents act on, so every request is checked for
Host (DNS rebinding), and every write for Origin and the per-install token (CSRF).
Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

import ide
import rblib
import runbook

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DEFAULT_PORT = 8765
MAX_BODY = 1024 * 1024
DRAIN_LIMIT = 16 * 1024 * 1024
SWEEP_EVERY_S = 60.0
SWEEP_TAG = "found-by-sweep"
ITEM_PATH = re.compile(r"/api/items/([^/]+)")
DISMISS_PATH = re.compile(r"/api/items/([^/]+)/dismiss")


LOG_MAX_BYTES = 512 * 1024
_log_file: Path | None = None  # set by main(); stays None in tests that never call it


def log(msg: str) -> None:
    """stderr when there is one, and logs/server.log. Under pythonw stderr is None,
    so the file is the only record of a start, a stop, or the error that ended a run."""
    if sys.stderr is not None:
        try:
            print(msg, file=sys.stderr, flush=True)
        except OSError:
            pass
    path = _log_file
    if path is None:
        return
    try:
        path.parent.mkdir(exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_suffix(".log.1"))  # keep one old file
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{_now().isoformat(timespec='seconds')} pid={os.getpid()} {msg}\n")
    except OSError:
        pass


def page_build() -> str:
    """Short hash of the page file. A tab holding another build is running old code."""
    try:
        return hashlib.sha256((STATIC / "index.html").read_bytes()).hexdigest()[:12]
    except OSError:
        return "none"


def audit(line: str, state_path: Path | None = None) -> None:
    """One line per write in logs/writes.log: names and sizes, never text.
    The server runs under pythonw with no console, so this is its only trace."""
    try:
        d = (Path(state_path).parent if state_path else ROOT) / "logs"  # beside the state it describes
        d.mkdir(exist_ok=True)
        with open(d / "writes.log", "a", encoding="utf-8") as f:
            f.write(f"{_now().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


class HttpError(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _bump(state: dict) -> None:
    """Mark an owner-made write so the processor can tell it landed mid-run."""
    state["owner_rev"] = state.get("owner_rev", 0) + 1


def _find(state: dict, item_id: str) -> dict:
    for it in state["items"]:
        if it.get("id") == item_id:
            return it
    raise HttpError(404, "unknown item")


def _validate_fields(fields) -> dict:
    if not isinstance(fields, dict) or not fields:
        raise HttpError(400, "fields must be a non-empty object")
    bad = sorted(set(fields) - rblib.OWNER_ITEM_FIELDS)
    if bad:
        raise HttpError(400, "fields not editable: " + ", ".join(bad))
    if "state" in fields and fields["state"] not in rblib.ITEM_STATES:
        raise HttpError(400, "state must be one of " + ", ".join(rblib.ITEM_STATES))
    for k in ("output", "other"):
        if k in fields and not isinstance(fields[k], str):
            raise HttpError(400, f"{k} must be a string")
    if "chosen" in fields and fields["chosen"] is not None and not isinstance(fields["chosen"], str):
        raise HttpError(400, "chosen must be a string or null")
    return fields


def _version(body: dict) -> int:
    v = body.get("version")
    if isinstance(v, bool) or not isinstance(v, int):
        raise HttpError(400, "version must be an integer")
    return v


def _text(body: dict) -> str:
    t = body.get("text")
    if not isinstance(t, str):
        raise HttpError(400, "text must be a string")
    return t


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # one request per connection; no leftover body to desync on
    server_version = "runbook"

    # ---- plumbing
    def log_message(self, fmt, *args):  # request log off; errors go through log()
        pass

    def _send(self, status: int, payload, ctype: str = "application/json", extra: dict | None = None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Runbook-Build", page_build())
        self._status = status
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _check_host(self):
        if self.headers.get("Host", "") not in self.server.allowed_hosts:
            raise HttpError(403, "bad host")

    def _check_write(self):
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.allowed_origins:
            raise HttpError(403, "bad origin")
        sent = self.headers.get("X-Runbook-Token", "")
        if not hmac.compare_digest(sent.encode("utf-8"), self.server.token.encode("utf-8")):
            raise HttpError(403, "bad token")

    def _body(self) -> dict:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HttpError(400, "Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise HttpError(400, "bad Content-Length") from None
        if length < 0:
            raise HttpError(400, "bad Content-Length")
        if length > MAX_BODY:
            left = length if length <= DRAIN_LIMIT else 0  # let the client finish sending
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
            raise HttpError(413, "body too large")
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            raise HttpError(400, "invalid JSON") from None
        if not isinstance(body, dict):
            raise HttpError(400, "body must be an object")
        return body

    def _dispatch(self, method: str):
        try:
            self._check_host()
            path = self.path.split("?", 1)[0]
            if method == "GET":
                self._get(path)
            else:
                self._check_write()
                self._write(method, path)
        except HttpError as e:
            self._send(e.status, {"error": e.error})
        except rblib.StaleVersion:
            self._send(409, {"error": "stale"})
        except rblib.CorruptState:
            self._send(503, {"error": "corrupt"})
        except rblib.LockTimeout:
            self._send(503, {"error": "busy"})
        except Exception:  # never leak a trace to the client
            log(traceback.format_exc())
            self._send(500, {"error": "internal"})
        if method != "GET":
            tab = self.headers.get("X-Runbook-Page") or "old-page"
            audit(f"{method} {self.path.split('?', 1)[0]} -> {getattr(self, '_status', '?')} "
                  f"page={tab[:16]} {getattr(self, '_what', '')}".rstrip(), self.server.state_path)

    do_GET = lambda self: self._dispatch("GET")  # noqa: E731
    do_POST = lambda self: self._dispatch("POST")  # noqa: E731
    do_PUT = lambda self: self._dispatch("PUT")  # noqa: E731
    do_PATCH = lambda self: self._dispatch("PATCH")  # noqa: E731
    do_DELETE = lambda self: self._dispatch("DELETE")  # noqa: E731

    # ---- routes
    def _get(self, path: str):
        if path == "/":
            try:
                html = (STATIC / "index.html").read_text(encoding="utf-8")
            except OSError:
                raise HttpError(404, "page missing") from None
            html = html.replace("{{BUILD}}", page_build())
            self._send(200, html.replace("{{TOKEN}}", self.server.token).encode("utf-8"),
                       "text/html; charset=utf-8")
        elif path == "/api/state":
            st = rblib.load(self.server.state_path)
            st["excluded_repos"] = sorted(rblib.excluded_repos(self.server.state_path.parent))  # the page hides these
            self._send(200, st)
        else:
            raise HttpError(404, "not found")

    def _write(self, method: str, path: str):
        sp = self.server.state_path
        if method == "POST" and path == "/api/open-in-ide":
            body = self._body()
            try:
                which = self.server.open_in_ide(body.get("path"))
            except ide.OpenRefused as e:
                raise HttpError(400, str(e)) from None
            self._what = f"ide={which}"
            return self._send(200, {"ok": True, "ide": which})
        if method == "POST" and path == "/api/submit":
            self._body()
            try:
                self.server.spawn("submit")
            except OSError:
                # Seen when Python was uninstalled or upgraded under the running server
                # (2026-12-27). Submit writes nothing itself: the answers are already saved.
                log(f"submit: cannot start the processor with {sys.executable}:\n{traceback.format_exc()}")
                raise HttpError(500, "the processor could not be started, often because Python was "
                                     "moved or removed. Run install.py again with the Python you have "
                                     "now, then restart the service. Details: logs/server.log.") from None
            return self._send(202, {"ok": True})
        m = DISMISS_PATH.fullmatch(path)
        if method == "POST" and m:
            body = self._body()
            return self._dismiss(sp, m.group(1), _version(body))
        m = ITEM_PATH.fullmatch(path)
        if method == "PATCH" and m:
            body = self._body()
            return self._patch(sp, m.group(1), _version(body), _validate_fields(body.get("fields")))
        if method == "PUT" and path == "/api/notes_self":
            body = self._body()
            v, text = _version(body), _text(body)

            text, kinds = rblib.redact(text)

            def fn(state):
                state["notes_self"] = text
                _bump(state)
                return state
            return self._send(200, {"state": rblib.mutate(fn, sp, v), "redacted": kinds})
        if method == "POST" and path == "/api/notes_claude":
            body = self._body()
            # The version is validated but not enforced: an append overwrites nothing,
            # and the page's best-effort send on close cannot retry a 409 (2026-11-20).
            _version(body)
            text, kinds = rblib.redact(_text(body))
            self._what = f"text={len(text)}"

            def fn(state):
                state["notes_claude"].append({
                    "id": rblib.next_note_id(state), "text": text,
                    "at": _now().isoformat(timespec="seconds"), "status": "new", "reply": "",
                })
                _bump(state)
                return state
            return self._send(200, {"state": rblib.mutate(fn, sp), "redacted": kinds})
        raise HttpError(404, "not found")

    def _patch(self, sp: Path, item_id: str, version: int, fields: dict):
        fields = dict(fields)
        self._what = " ".join(
            f"{k}={len(v) if k in ('output', 'other') and isinstance(v, str) else v}"
            if k in ("output", "other", "state") else k for k, v in fields.items())
        kinds: list[str] = []
        for k in ("output", "other"):
            if k in fields:
                fields[k], found = rblib.redact(fields[k])
                kinds += [x for x in found if x not in kinds]

        def fn(state):
            it = _find(state, item_id)
            if it.get("state") == "done" and fields.get("state") not in ("open", "problem"):
                raise HttpError(423, "item is done; reopen it first")
            # The owner changed their part: a handoff written for the old answer is stale,
            # so the item comes back to the processor instead of the agent queue.
            if it.get("waiting_on") and any(it.get(k) != v for k, v in fields.items()):
                it["waiting_on"] = None
                it["handed_at"] = None
                it["seen_fp"] = None
                # If they then change it back, the hash equals the processed one again and
                # no run would ever look: the item would be answered, queued for nobody
                # and never processed (2026-12-01 audit, C07). Force the next run.
                state["processed_hash"] = ""
            it.update(fields)
            _bump(state)
            return state

        self._send(200, {"state": rblib.mutate(fn, sp, version), "redacted": kinds})

    def _dismiss(self, sp: Path, item_id: str, version: int):
        def fn(state):
            it = _find(state, item_id)
            if SWEEP_TAG not in (it.get("tags") or []):
                raise HttpError(400, "only items found by a sweep can be dismissed")
            rblib.move_to_done_log(state, item_id, "dismissed by the owner", "owner", _now())
            _bump(state)
            return state

        self._send(200, {"state": rblib.mutate(fn, sp, version)})


# ---------------------------------------------------------------- inbox sweep

_TEXT_KEYS = ("why", "kind", "verify", "rollback", "source", "agent_note", "added_by", "added")
_STEP_KEYS = ("shell", "cmd", "expect", "prompts")


def _strings(value):
    """Every string anywhere inside value (dict values, list items, nested)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _str_list(item: dict, key: str) -> None:
    v = item.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"{key} must be a list of strings")


def _check_steps(item: dict, key: str, flag: str) -> None:
    """`steps` and `rollback_steps` meet the bar `runbook add` sets for --step / --rollback-step.
    Each message names `key`, so a refused file says which list was wrong."""
    steps = item.get(key, [])
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ValueError(f"{key} must be a list of objects")
    for s in steps:
        if not isinstance(s.get("shell"), str) or not isinstance(s.get("cmd"), str):
            raise ValueError(f"each of {key} needs string shell and cmd")
        if any(k in s and not isinstance(s[k], str) for k in _STEP_KEYS):
            raise ValueError(f"{key}: shell, cmd, expect and prompts must be strings")
        problem = runbook.step_problem(s["shell"], s["cmd"], flag)
        if problem:
            raise ValueError(problem)


def _check_inbox_item(item) -> dict:
    """Same bar as `runbook add`, because any local process can drop an inbox file."""
    if not isinstance(item, dict):
        raise ValueError("inbox item is not an object")
    # The owner's fields (state, output, chosen, other) and the id are never taken from a file.
    # `agent_steps` belongs to the processor (`reopen --step`), like `agent_note`'s diagnosis.
    # Nor is the handoff: `waiting_on`, `handed_at` and `seen_fp` are written only by the
    # CLI's `handoff` and `reopen`. A file that planted them could hide an item from the owner
    # as "with Claude", or mark an answer as already dealt with.
    item = {k: v for k, v in item.items()
            if k not in rblib.OWNER_ITEM_FIELDS
            and k not in ("id", "agent_steps", "waiting_on", "handed_at", "seen_fp")}
    if item.get("with") is not None and not isinstance(item["with"], str):
        raise ValueError("with must be an item id or null")
    for k in ("repo", "title"):
        if not isinstance(item.get(k), str) or not item[k].strip():
            raise ValueError(f"{k} must be a non-empty string")
    for k in _TEXT_KEYS:
        if k in item and not isinstance(item[k], str):
            raise ValueError(f"{k} must be a string")
    _str_list(item, "after")
    _str_list(item, "tags")
    if "priority" in item and item["priority"] not in runbook.PRIORITIES:
        raise ValueError("priority must be one of " + ", ".join(runbook.PRIORITIES))
    if item.get("due") is not None and not runbook.is_iso_date(item["due"]):
        raise ValueError("due must be YYYY-MM-DD or null")
    _check_steps(item, "steps", "--step")
    _check_steps(item, "rollback_steps", "--rollback-step")
    dec = item.get("decision")
    if dec is not None:
        if not isinstance(dec, dict) or not isinstance(dec.get("options", []), list):
            raise ValueError("decision must be an object with a list of options")
        # The answer lives only at item top level, and only the owner writes it.
        dec = {k: v for k, v in dec.items() if k not in ("chosen", "other")}
        item["decision"] = dec
        for o in dec.get("options", []):
            if not isinstance(o, dict) or not isinstance(o.get("label"), str):
                raise ValueError("decision options must be objects with a string label")
            if not isinstance(o.get("detail", ""), str):
                raise ValueError("decision option detail must be a string")
            if not isinstance(o.get("recommended", False), bool):
                raise ValueError("decision option recommended must be a boolean")
    problems = []
    for t in _strings(item):
        problems += [f"secret:{k}" for k in rblib.find_secrets(t)]
        problems += [f"placeholder:{p}" for p in rblib.find_placeholders(t)]
    if problems:
        raise ValueError("refused: " + ", ".join(dict.fromkeys(problems)))
    return item


def _quarantine(path: Path) -> None:
    """Rename a refused file to `<name>.bad`, or `<name>.2.bad` and up when that is taken:
    a later file of the same name must not replace the copy its owner may still recover
    (CodeRabbit, PR #4). Only the sweep renames here, so check-then-rename does not race."""
    try:
        for n in range(1, 1000):
            target = path.with_name(path.name + (".bad" if n == 1 else f".{n}.bad"))
            if not target.exists():
                os.replace(path, target)
                return
        log(f"sweep: {path}: 999 refused copies already; left in place")
    except OSError as e:
        log(f"sweep: cannot rename {path}: {e}")


def _inbox_refusal(path: Path, root: Path) -> str:
    """Why an inbox file must not be merged, or "" when it may be.

    Only a file a local agent just wrote belongs here. A symlink could point anywhere,
    and a file tracked by git arrived with a clone or a pull: someone else wrote it,
    and merging it would put their text in front of the processor unasked.
    """
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        return "is or sits under a symlink"
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return "resolves outside the code root"
    repo = path.parent.parent.parent
    if not (repo / ".git").exists():
        return ""  # not a git checkout: nothing there can be tracked
    try:
        r = subprocess.run(["git", "-C", str(repo), "ls-files", "--error-unmatch", "--",
                            str(path.relative_to(repo))],
                           capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        # git missing or hung: whether the file is tracked is unknown, so it stays
        # where it is and the next sweep asks again.
        return f"git could not say whether it is tracked ({type(e).__name__}); retried next sweep"
    if r.returncode == 0:
        return "is tracked by git (it came with the repo, not from a local agent)"
    if r.returncode == 1:  # --error-unmatch: the documented "not tracked" answer
        return ""
    return f"git could not say whether it is tracked (exit {r.returncode}); retried next sweep"


def sweep_inboxes(state_path: Path, roots: list[Path]) -> int:
    files: list[tuple[Path, Path]] = []
    for root in roots:
        root = Path(root)
        files += [(p, root) for p in sorted(root.glob("*/.runbook/inbox/*.json"))]
        files += [(p, root) for p in sorted(root.glob("*/*/.runbook/inbox/*.json"))]
    merged = 0
    for path, root in files:
        try:
            why = _inbox_refusal(path, root)
            if why:
                log(f"sweep: {path}: skipped: {why}")
                continue
            try:
                item = _check_inbox_item(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, UnicodeDecodeError) as e:  # JSONDecodeError is a ValueError
                log(f"sweep: {path}: {e}")
                _quarantine(path)
                continue
            if rblib.is_excluded(item.get("repo"), Path(state_path).parent):
                log(f"sweep: {path}: repo {item.get('repo')} is excluded; dropped")
                path.unlink()
                continue
            rblib.mutate(lambda st, it=item: runbook.merge_inbox(st, it), state_path)
            path.unlink()
            merged += 1
        except Exception as e:  # one bad file must not stop the rest
            log(f"sweep: {path}: {type(e).__name__}: {e}")
    return merged


# ---------------------------------------------------------------- server

class _Server(ThreadingHTTPServer):
    # HTTPServer defaults to SO_REUSEADDR, which on Windows lets a second socket bind the
    # same port and hijack the page's token and writes.
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(port: int, state_path: Path, token: str, inbox_roots: list[Path],
                spawn: Callable[[str], None]) -> ThreadingHTTPServer:
    srv = _Server(("127.0.0.1", port), Handler)
    bound = srv.server_address[1]
    srv.state_path = Path(state_path)
    srv.token = token
    srv.inbox_roots = list(inbox_roots)
    srv.spawn = spawn
    srv.open_in_ide = ide.open_in_ide  # tests replace this; it starts an IDE
    srv.allowed_hosts = {f"127.0.0.1:{bound}", f"localhost:{bound}"}
    srv.allowed_origins = {f"http://127.0.0.1:{bound}", f"http://localhost:{bound}"}
    return srv


def default_spawn(reason: str, state_path: Path | None = None) -> None:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe") if exe.name.lower() == "python.exe" else exe
    py = str(pyw if pyw.exists() else exe)
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    cmd = [py, str(ROOT / "process.py"), "--reason", reason]
    if state_path is not None:
        cmd += ["--state", str(state_path)]  # the processor must read the state this server serves
    subprocess.Popen(
        cmd,
        creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True,
    )


def _read_token(path: Path) -> str:
    try:
        tok = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        tok = ""
    if not tok:
        tok = secrets.token_urlsafe(32)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # owner-only on POSIX
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    return tok


def _sweep_loop(state_path: Path, roots: list[Path], stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            n = sweep_inboxes(state_path, roots)
            if n:
                log(f"sweep: merged {n} inbox item(s)")
        except Exception:
            log("sweep failed:\n" + traceback.format_exc())
        stop.wait(SWEEP_EVERY_S)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="server")
    cfg = rblib.config()
    port = cfg.get("port") if isinstance(cfg.get("port"), int) else DEFAULT_PORT
    ap.add_argument("--port", type=int, default=port)
    ap.add_argument("--state", type=Path, default=rblib.STATE)
    args = ap.parse_args(argv)
    cfg = rblib.config(Path(args.state).parent)
    global _log_file
    _log_file = Path(args.state).parent / "logs" / "server.log"  # beside the state, like writes.log
    roots = rblib.code_roots(cfg)  # where agents leave `.runbook/inbox` files
    try:
        srv = make_server(args.port, args.state, _read_token(Path(args.state).parent / ".token"), roots,
                          lambda reason: default_spawn(reason, args.state))
    except OSError as e:
        # The watchdog task starts a copy every few minutes; when a server already
        # holds the port, this copy says so and leaves.
        log(f"not started: cannot bind 127.0.0.1:{args.port}: {e}")
        return 1
    stop = threading.Event()
    threading.Thread(target=_sweep_loop, args=(args.state, roots, stop), daemon=True).start()
    log(f"runbook listening on http://127.0.0.1:{srv.server_address[1]}/ (parent pid {os.getppid()})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("stopped: KeyboardInterrupt")
    except BaseException:
        log("stopped by an error:\n" + traceback.format_exc())
        raise
    else:
        log("stopped: serve_forever returned")
    finally:
        stop.set()
        srv.server_close()
        _log_file = None
    return 0


if __name__ == "__main__":
    sys.exit(main())
