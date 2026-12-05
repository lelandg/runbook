"""State library for the central runbook: locking, atomic I/O, scanners, done log."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")

ROOT = Path(__file__).resolve().parent  # the code checkout


_DRIVE = re.compile(r"^([A-Za-z]):[\\/]")
_WINDOWS = os.name == "nt"  # a flag, so tests can check the WSL mapping on Windows too


def wsl_path(p: str) -> str | None:
    """`D:/x` or its backslashed form as WSL names it (`/mnt/d/x`); None if not a drive path."""
    m = _DRIVE.match(p)
    if not m:
        return None
    return "/mnt/" + m.group(1).lower() + "/" + p[m.end():].replace("\\", "/")


def native_path(p: str | os.PathLike) -> Path:
    """A configured path as this OS names it.

    One config.json can serve Windows and WSL: under WSL a Windows path such as
    `D:/Code` or its backslashed form becomes `/mnt/d/Code`. Everything else is returned as is,
    with `~` expanded.
    """
    s = os.fspath(p)
    mapped = None if _WINDOWS else wsl_path(s)
    return Path(mapped) if mapped else Path(s).expanduser()


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _code_config(root: Path, environ=os.environ) -> dict:
    """The code dir's config.json. RUNBOOK_CONFIG names another file for this checkout
    (the test suite points it at nothing, so a developer's own config never leaks in)."""
    alt = environ.get("RUNBOOK_CONFIG")
    if alt and Path(root).resolve() == ROOT:
        return _read_json(native_path(alt))
    return _read_json(Path(root) / "config.json")


def home(root: Path = ROOT, environ=os.environ) -> Path:
    """Where the live data lives: RUNBOOK_HOME, else config.json "home", else the code dir."""
    env = environ.get("RUNBOOK_HOME")
    if env:
        return native_path(env)
    configured = _code_config(root, environ).get("home")
    if isinstance(configured, str) and configured.strip():
        return native_path(configured.strip())
    return Path(root)


def config(state_dir: Path | None = None, root: Path = ROOT) -> dict:
    """Settings: the code dir's config.json, then the home's, whose keys win."""
    cfg = _code_config(root)
    d = Path(state_dir) if state_dir is not None else home(root)
    if d.resolve() != Path(root).resolve():
        cfg.update(_read_json(d / "config.json"))
    return cfg


def code_roots(cfg: dict) -> list[Path]:
    """The folders the runbook may read and open files in (config `code_roots`)."""
    roots = cfg.get("code_roots")
    if isinstance(roots, str):
        roots = [roots]
    if not isinstance(roots, list):
        return []
    return [native_path(r) for r in roots if isinstance(r, str) and r.strip()]


def owner(cfg: dict) -> str:
    name = cfg.get("owner")
    return name.strip() if isinstance(name, str) and name.strip() else "the owner"


HOME = home()
STATE = HOME / "runbook.json"
LOCK = HOME / "runbook.json.lock"

OWNER_ITEM_FIELDS = frozenset({"state", "output", "chosen", "other"})
ITEM_STATES = ("open", "done", "problem")
DONE_LOG_DAYS = 30


class StaleVersion(Exception):
    """The caller's expected version no longer matches the file."""


class LockTimeout(Exception):
    """The lock stayed held by a live writer for the whole wait."""


class CorruptState(Exception):
    """The state file exists but is not valid state JSON."""


def empty_state() -> dict:
    return {
        "version": 0,
        "processed_hash": "",
        "last_processed": None,
        "last_run": None,
        "runs_today": {"date": None, "count": 0},
        "items": [],
        "item_seq": 0,
        "done_log": [],
        "notes_self": "",
        "notes_claude": [],
    }


def _read_token(lock: Path) -> str | None:
    try:
        return lock.read_text(encoding="utf-8").split(" ", 1)[0]
    except OSError:
        return None


BREAK_STALE_S = 30.0


def _acquire_guard(guard: Path) -> bool:
    """O_EXCL-create the break guard; a guard older than BREAK_STALE_S is cleared."""
    for _ in range(2):
        try:
            os.close(os.open(str(guard), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                age = time.time() - guard.stat().st_mtime
            except FileNotFoundError:
                continue
            if age <= BREAK_STALE_S:
                return False
            with contextlib.suppress(OSError):
                guard.unlink()  # a breaker crashed; retry the create once
    return False


def _break_stale(lock: Path, stale_s: float, seen: str | None) -> bool:
    """Remove a stale lock under the guard. False means the guard was busy.

    The lock path is never created or moved here: the caller loops back to the
    normal O_EXCL create like every other waiter.
    """
    guard = lock.with_name(lock.name + ".break")
    if not _acquire_guard(guard):
        return False
    try:
        try:
            age = time.time() - lock.stat().st_mtime
        except FileNotFoundError:
            return True
        if age > stale_s and _read_token(lock) == seen:
            lock.unlink()
        return True
    finally:
        with contextlib.suppress(OSError):
            guard.unlink()


@contextlib.contextmanager
def locked(lock: Path = LOCK, stale_s: float = 10.0, wait_s: float = 5.0):
    """Exclusive lock via O_EXCL create; a lock older than stale_s is broken."""
    lock = Path(lock)
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                stale = time.time() - lock.stat().st_mtime > stale_s
            except FileNotFoundError:
                continue  # released meanwhile; retry now
            if stale:
                seen = _read_token(lock)
                try:
                    if _break_stale(lock, stale_s, seen):
                        continue
                except OSError:
                    pass  # could not remove it: wait, honouring the deadline
            if time.monotonic() >= deadline:
                raise LockTimeout(f"lock {lock} held")
            time.sleep(0.02)
            continue
        try:
            os.write(fd, f"{token} {os.getpid()} {time.time()}\n".encode())
        finally:
            os.close(fd)
        break
    try:
        yield
    finally:
        if _read_token(lock) == token:
            with contextlib.suppress(OSError):
                lock.unlink()


def excluded_repos(root: Path | None = None) -> set[str]:
    """Repos kept off the runbook (config.json `excluded_repos`), lower-cased.

    A repo put on hold: written down here, the rule reaches every agent and sweep, not
    only the one session that was told.
    """
    cfg = config(root) if root is not None else config()
    names = cfg.get("excluded_repos")
    return {n.strip().lower() for n in names if isinstance(n, str) and n.strip()} if isinstance(names, list) else set()


def is_excluded(repo, root: Path | None = None) -> bool:
    return isinstance(repo, str) and repo.strip().lower() in excluded_repos(root)


def load(path: Path = STATE) -> dict:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_state()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise CorruptState(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise CorruptState(f"{path}: top level is not an object")
    old_rev = "leland" + "_rev"  # the name before the code was made general (2026-12-05)
    if old_rev in data:
        data.setdefault("owner_rev", data.pop(old_rev))
    return data


def _replace(src: str, dst: str) -> None:
    # Windows: replace can fail transiently while another process has dst open.
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)


def save(state: dict, path: Path = STATE) -> None:
    """Bump version and write atomically (temp file + os.replace)."""
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    old = state.get("version", 0)
    state["version"] = old + 1
    try:
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _replace(str(tmp), str(path))
    except BaseException:
        state["version"] = old
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def mutate(fn: Callable[[dict], T], path: Path = STATE, expect_version: int | None = None) -> T:
    """Load, apply fn, save, all under the lock. fn is not called on a stale version."""
    path = Path(path)
    with locked(path.with_name(path.name + ".lock")):
        state = load(path)
        if expect_version is not None and state.get("version", 0) != expect_version:
            raise StaleVersion(f"expected {expect_version}, file is at {state.get('version', 0)}")
        result = fn(state)
        save(state, path)
        return result


def _max_num(ids, prefix: str) -> int:
    top = 0
    for i in ids:
        m = re.fullmatch(re.escape(prefix) + r"(\d+)", str(i))
        if m:
            top = max(top, int(m.group(1)))
    return top


def _item_high_water(state: dict) -> int:
    ids = [i.get("id") for i in state.get("items", []) + state.get("done_log", [])]
    return max(_max_num(ids, "rb-"), int(state.get("item_seq") or 0))


def next_item_id(state: dict) -> str:
    """Allocate the next item id and record it in item_seq (caller saves).

    item_seq is a persistent high-water mark: an id that has been pruned out of
    the done log is never handed out again.
    """
    n = _item_high_water(state) + 1
    state["item_seq"] = n
    return f"rb-{n:04d}"


def next_note_id(state: dict) -> str:
    ids = [n.get("id") for n in state.get("notes_claude", [])]
    return f"n-{_max_num(ids, 'n-') + 1}"


_SECRET_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("stripe-live-key", re.compile(r"[rs]k_live_[A-Za-z0-9]{20,}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,}")),
    ("slack-token", re.compile(r"xox[abpr]-[A-Za-z0-9-]{10,}")),
    # The whole block, body included, up to its END line or, if that was cut off in a
    # paste, the end of the text: redacting only the header would keep the key.
    ("private-key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[^-]|-(?!----END))*(?:-----END [A-Z ]*PRIVATE KEY-----)?")),
    (
        "assigned-secret",
        re.compile(
            # Env-var style names count too (DB_PASSWORD=, GITHUB_TOKEN=,
            # AWS_SECRET_ACCESS_KEY=): \b would not split "_" from a letter.
            # CLI options too (--password=, --api-key=). The keyword must END
            # the name: SECRET_ID, TOKEN_ENDPOINT, PASSWORD_FILE are metadata.
            # Linear on long pastes: one start per token (the lookbehind
            # excludes "_" and "-"), a lookahead that walks "_"/"-"-terminated
            # components (empty ones too: --opt, _DB__PASSWORD; each alnum run
            # must reach its separator, so there is one way to split), then a
            # possessive match.
            r"""(?i)(?<![A-Za-z0-9_-])"""
            r"""(?=(?:[A-Za-z0-9]*[_-])*"""
            r"""(password|passwd|secret|token|api[_-]?key|secret[_-]access[_-]key)(?![A-Za-z0-9_-]))"""
            r"""[A-Za-z0-9_-]++\s*[=:]\s*['"]?(?!\$|<PASTE-)[^\s'"]{8,}"""
        ),
    ),
)

_PLACEHOLDER = re.compile(r"<[A-Za-z][\w.-]*>|\bYOUR_[A-Z_]+\b|\bTODO\b")


def find_secrets(text: str) -> list[str]:
    return [kind for kind, rx in _SECRET_PATTERNS if rx.search(text)]


def redact(text: str) -> tuple[str, list[str]]:
    kinds: list[str] = []
    for kind, rx in _SECRET_PATTERNS:
        text, n = rx.subn(f"[REDACTED:{kind}]", text)
        if n:
            kinds.append(kind)
    return text, kinds


def find_placeholders(text: str) -> list[str]:
    found: list[str] = []
    for m in _PLACEHOLDER.findall(text):
        if m.startswith("<PASTE-") or m in found:
            continue
        found.append(m)
    return found


def owner_hash(state: dict, today: date) -> str:
    """Hash of everything only the owner changes, plus items that came due."""
    today_s = today.isoformat()
    items = state.get("items", [])
    payload = {
        "items": sorted(
            [i.get("id"), i.get("state"), i.get("output"), i.get("chosen"), i.get("other")]
            for i in items
        ),
        "notes": sorted(
            [n.get("id"), n.get("text")]
            for n in state.get("notes_claude", [])
            if n.get("status") == "new"
        ),
        "due": sorted(i.get("id") for i in items if i.get("due") and str(i["due"]) <= today_s),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def item_fingerprint(item: dict) -> str:
    """Hash of the fields only the owner changes on one item (the per-item part of owner_hash)."""
    blob = json.dumps([item.get("state"), item.get("output"), item.get("chosen"), item.get("other")],
                      sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def unhandled(state: dict) -> list[str]:
    """Ids of the owner's input that nobody has acted on yet.

    A ticked or problem item, an answered decision and a new note are each something they
    handed in. A processor run must close it, send it back (`reopen` stamps `seen_fp`) or
    hand it to an agent (`waiting_on`). Whatever is still listed here after a run was
    skipped, and must not be absorbed into processed_hash (2026-12-01 audit, C03: a run
    that exited OK made every later run say "no changes" for input it never touched).
    """
    ids: list[str] = []
    for i in state.get("items", []):
        if i.get("waiting_on"):
            continue
        answered = i.get("kind") == "decision" and (
            str(i.get("chosen") or "").strip() or str(i.get("other") or "").strip())
        if i.get("state") not in ("done", "problem") and not answered:
            continue
        if i.get("seen_fp") == item_fingerprint(i):
            continue  # sent back to them with a note about exactly this input
        ids.append(i.get("id"))
    ids += [n.get("id") for n in state.get("notes_claude", []) if n.get("status") == "new"]
    return sorted(str(x) for x in ids if x)


def move_to_done_log(state: dict, item_id: str, reason: str, by: str, now: datetime) -> dict:
    for idx, item in enumerate(state["items"]):
        if item.get("id") == item_id:
            entry = dict(state["items"].pop(idx))
            entry.update(removed_at=now.isoformat(timespec="seconds"), reason=reason, by=by)
            state["done_log"].insert(0, entry)
            return entry
    raise KeyError(item_id)


def restore_from_done_log(state: dict, item_id: str) -> dict:
    for idx, entry in enumerate(state["done_log"]):
        if entry.get("id") == item_id:
            item = dict(state["done_log"].pop(idx))
            for k in ("removed_at", "reason", "by"):
                item.pop(k, None)
            state["items"].append(item)
            return item
    raise KeyError(item_id)


def prune_done_log(state: dict, now: datetime) -> int:
    # Remember the highest id before any entry leaves, so it is never reused.
    state["item_seq"] = _item_high_water(state)
    cutoff = now - timedelta(days=DONE_LOG_DAYS)

    def recent(e: dict) -> bool:
        # A hand-edited or imported entry may carry a naive or unreadable time: comparing it
        # with an aware `now` would raise and fail every processor run. Naive means UTC;
        # unreadable entries are kept.
        try:
            at = datetime.fromisoformat(str(e["removed_at"]))
        except ValueError:
            return True
        if (at.tzinfo is None) != (cutoff.tzinfo is None):
            at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.replace(tzinfo=None)
        return at > cutoff

    keep = [e for e in state["done_log"] if not e.get("removed_at") or recent(e)]
    removed = len(state["done_log"]) - len(keep)
    state["done_log"] = keep
    return removed
