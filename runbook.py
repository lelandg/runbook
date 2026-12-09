"""Agent CLI for the central runbook: add items waiting on a human, verify, reopen.

Exit codes: 0 ok, 1 error, 2 refused (secret/placeholder/bad input/unknown id),
3 written to the repo inbox because the state file was not writable.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import rblib

OK, ERROR, REFUSED, INBOXED = 0, 1, 2, 3
PRIORITIES = ("urgent", "normal", "later")

# Keys a re-add may refresh on an existing item, and only when the caller passed
# them; `tags` is unioned. Everything else (id, state, output, chosen, other, added,
# added_by, agent_note, verified) belongs to the item, to the owner, or to the processor.
_AGENT_FIELDS = (
    "why", "kind", "steps", "verify", "rollback", "rollback_steps", "source", "due", "after",
    "priority", "tags", "with",
)
_ITEM_ID = re.compile(r"rb-\d{4,}")
# The answer to a decision lives only at item top level (`chosen`, `other`).
_DECISION_OWNER_KEYS = ("chosen", "other")
# Errors that mean "the state file is not writable here"; only these fall back to
# the repo inbox. Anything else (missing directory, disk full) is a plain error.
_NOT_WRITABLE = (errno.EACCES, errno.EROFS, errno.EPERM)


class Refused(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _agent() -> str:
    return os.environ.get("RUNBOOK_AGENT") or "unknown"


# ---------------------------------------------------------------- items

def _new_item(**kw) -> dict:
    item = {
        "id": None,
        "repo": "",
        "title": "",
        "why": "",
        "kind": "steps",
        "steps": [],
        "verify": "",
        "rollback": "",        # how to undo it, as text: shown as text, never in a copy box
        "rollback_steps": [],  # the commands that undo it, in the same form as `steps`
        "source": "",
        "added_by": _agent(),
        "added": _now().isoformat(timespec="seconds"),
        "due": None,
        "after": [],
        "with": None,          # id of the item this one is shown inside (a decision with its commands)
        "priority": "normal",
        "decision": None,
        "tags": [],
        "state": "open",
        "output": "",
        "chosen": None,
        "other": "",
        "agent_note": "",
        "agent_steps": [],     # commands that go with agent_note; set by `reopen --step`
        "waiting_on": None,    # "agent" when the owner is done and an agent must act (`handoff`)
        "handed_at": None,     # when it entered the agent queue; the page shows how long ago
        "seen_fp": None,       # rblib.item_fingerprint when `reopen` last answered their input
        "verified": None,
    }
    item.update(kw)
    return item


def _clean_decision(dec):
    if not isinstance(dec, dict):
        return dec
    return {k: v for k, v in dec.items() if k not in _DECISION_OWNER_KEYS}


_CONFIG_DIR: Path | None = None  # the state's folder for this CLI call (set by main)


def _upsert(state: dict, passed: dict) -> tuple[str, bool]:
    if rblib.is_excluded(passed.get("repo"), _CONFIG_DIR):
        raise Refused(f"{passed.get('repo')} is excluded from the runbook "
                      "(config.json excluded_repos); add nothing for it until the owner lifts that")
    """Add an item, or refresh the duplicate (same repo+title). Returns (id, is_new).

    `passed` holds only what the caller supplied. A new item gets the defaults for
    the rest; an existing one keeps every key the caller did not pass, and its tags
    are unioned, so a re-add never wipes a diagnosis, a tag, a priority or a date.
    """
    passed = dict(passed)
    if "decision" in passed:
        passed["decision"] = _clean_decision(passed["decision"])
    for existing in state["items"]:
        if existing.get("repo") == passed.get("repo") and existing.get("title") == passed.get("title"):
            for k in _AGENT_FIELDS:
                if k not in passed:
                    continue
                if k == "tags":
                    tags = list(existing.get("tags") or [])
                    tags += [t for t in passed["tags"] if t not in tags]
                    existing["tags"] = tags
                else:
                    existing[k] = passed[k]
            if passed.get("decision"):
                existing["decision"] = passed["decision"]
            return existing["id"], False
    item = _new_item(**{k: v for k, v in passed.items() if k != "id"})
    item["id"] = rblib.next_item_id(state)
    state["items"].append(item)
    return item["id"], True


def merge_inbox(state: dict, item: dict) -> str | None:
    """Merge an inbox item into state (caller holds the lock and saves).

    Returns the new id, or None when it duplicated an open item and only updated it.
    """
    item_id, is_new = _upsert(state, item)
    return item_id if is_new else None


def write_inbox(item: dict, repo_root: Path) -> Path:
    inbox = Path(repo_root) / ".runbook" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4()
    path, tmp = inbox / f"{name}.json", inbox / f"{name}.json.tmp"  # the sweep reads *.json only
    tmp.write_text(json.dumps(item, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _repo_root(cwd: Path) -> Path | None:
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip()
    return Path(out) if r.returncode == 0 and out else None


# ---------------------------------------------------------------- checks

def _check_text(texts: list[str]) -> None:
    secrets: list[str] = []
    placeholders: list[str] = []
    for t in texts:
        for k in rblib.find_secrets(t):
            if k not in secrets:
                secrets.append(k)
        for p in rblib.find_placeholders(t):
            if p not in placeholders:
                placeholders.append(p)
    msgs = []
    if secrets:
        msgs.append("looks like a secret (" + ", ".join(secrets) + ")")
    if placeholders:
        msgs.append("unfilled placeholder(s): " + ", ".join(placeholders))
    if msgs:
        raise Refused("refused: " + "; ".join(msgs))


# rb-0108: the shell says where the owner pastes the cmd, and the page draws each one its own
# way. `browser` is pasted nowhere: its cmd is the page to open (drawn as a link and nothing
# else) and its expect says what to do there. Old items used shell, editor and manual, and the
# page showed their prose as a command to copy, so an unknown shell is refused.
SHELLS_TEXT = "powershell, wsl, bash, bash-remote:<host> or browser"
_LOCAL_SHELLS = ("powershell", "wsl", "bash", "browser")
_REMOTE_SHELL = re.compile(r"bash-remote:[A-Za-z0-9._@-]+")
# No '|': `browser|https://x/a|Settings|Tokens` splits at the last '|' and would leave
# `|Settings` in the link (council, neon). The host must be a name or address, not `.` or ``.
_BARE_URL = re.compile(r"https?://[A-Za-z0-9\[][^\s<>\"'`|]*")


def _is_bare_url(cmd: str) -> bool:
    """One http(s) URL and nothing else, with a real host: `https://a@/` has none and
    `https://[` is malformed, though both start like one (CodeRabbit, PR #4)."""
    if not _BARE_URL.fullmatch(cmd):
        return False
    try:
        parts = urlsplit(cmd)
        parts.port  # raises on a malformed or out-of-range port
    except ValueError:
        return False
    return bool(parts.hostname) and any(c.isalnum() for c in parts.hostname)


def step_problem(shell: str, cmd: str, flag: str = "--step") -> str:
    """Why a step may not be stored, or "" when it may. The inbox sweep uses it too.

    `flag` names the step in the message (`--step`, `--rollback-step`). Neither `shell` nor
    `cmd` is echoed: a refusal must not print a step that may hold a secret.
    """
    if shell not in _LOCAL_SHELLS and not _REMOTE_SHELL.fullmatch(shell):
        prose = "--rollback" if flag == "--rollback-step" else "--why or --verify"
        return (f"{flag} has an unknown shell: use {SHELLS_TEXT}. A step done by hand in a "
                f"browser is browser|<url>|<what to do there>; anything else goes in {prose}.")
    if shell == "browser" and not _is_bare_url(cmd.strip()):
        return (f"{flag}: a browser step's cmd must be a bare http(s) URL (it becomes the link): "
                "put what to do on that page in the expect, as browser|<url>|<what to do there>.")
    return ""


def _parse_step(raw: str, flag: str = "--step") -> dict:
    """shell = before the first '|', expect = after the last unescaped '|', cmd = between.

    The cmd may hold '|'. The expect may not, unless written as '\\|' (rb-0076, CodeRabbit
    on PR #9): an expect holding " | " was split inside its prose, and most of it landed in
    the command box the owner copies.
    """
    if raw.count("|") < 2:
        raise Refused(f'{flag} must look like "shell|cmd|expect" (trailing |expect required)')
    shell, rest = raw.split("|", 1)
    last_unescaped = re.compile(r"(.*)(?<!\\)\|(.*)\Z", re.S)   # last '|' not after a backslash
    if rest.endswith("\\|"):
        # Either a cmd ending in '\' with an empty expect (`cd C:\|`) or an expect ending in an
        # escaped '|' (`echo ok|done\|`). Only the first is possible when no earlier unescaped
        # '|' exists; otherwise the two readings collide, so refuse (CodeRabbit, PR #9).
        if last_unescaped.match(rest[:-2]):
            raise Refused(f'{flag} ends in "\\|", which could close the cmd or the expect: '
                          'end the expect with something other than "|", or quote a cmd that ends in "\\"')
        cmd, expect = rest[:-1], ""
    else:
        m = last_unescaped.match(rest)
        if not m:
            raise Refused(f'{flag} has no unescaped "|" before the expect: write it as "shell|cmd|expect"')
        cmd, expect = m.group(1), m.group(2).replace("\\|", "|")
    if not shell.strip() or not cmd.strip():
        raise Refused(f'{flag} needs a shell and a cmd')
    # A split at " | " leaves a space on one side of the cut. No refusal echoes the raw step:
    # it may hold a secret, and the secret check runs after parsing (CodeRabbit, CWE-209).
    if expect[:1].isspace() or (expect and cmd[-1:].isspace()):
        raise Refused(
            f"{flag} was probably split at a ' | ' inside the expect text: write a '|' in the "
            "expect as '\\|', and put no space around the '|' before the expect.")
    shell = shell.strip()
    problem = step_problem(shell, cmd, flag)
    if problem:
        raise Refused(problem)
    if shell == "browser":
        cmd = cmd.strip()
    return {"shell": shell, "cmd": cmd, "expect": expect, "prompts": ""}


def _parse_option(raw: str) -> dict:
    label, _, detail = raw.partition("|")
    detail = detail.strip()
    recommended = detail.endswith("*")
    if recommended:
        detail = detail[:-1].rstrip()
    if not label.strip():
        raise Refused(f'--option must look like "label|detail", got: {raw!r}')
    return {"label": label.strip(), "detail": detail, "recommended": recommended}


def is_iso_date(s) -> bool:
    if not isinstance(s, str) or len(s) != 10:
        return False
    try:
        date.fromisoformat(s)
    except ValueError:
        return False
    return True


def _common(args, item: dict) -> dict:
    """Add the optional fields, but only the ones the caller actually passed."""
    if args.due is not None:
        if not is_iso_date(args.due):
            raise Refused(f"--due must be YYYY-MM-DD, got: {args.due!r}")
        item["due"] = args.due
    if args.priority is not None:
        if args.priority not in PRIORITIES:
            raise Refused(f"--priority must be one of {', '.join(PRIORITIES)}")
        item["priority"] = args.priority
    if args.after:
        item["after"] = list(args.after)
    if args.with_item is not None:
        if not _ITEM_ID.fullmatch(args.with_item):
            raise Refused(f"--with must be an item id like rb-0012, got: {args.with_item!r}")
        item["with"] = args.with_item
    if args.tag:
        item["tags"] = list(args.tag)
    if args.source is not None:
        item["source"] = args.source
    item["added_by"] = _agent()  # used for a new item only; a re-add keeps the original
    item["added"] = _now().isoformat(timespec="seconds")
    return item


def _shared_texts(args) -> list[str]:
    return [args.repo, args.title, args.why or "", args.source or ""] + list(args.tag)


# ---------------------------------------------------------------- verbs

def _build_add(args) -> dict:
    """The fields this call passed (not a full item: see `_upsert`)."""
    steps = [_parse_step(s) for s in args.step]
    if not steps:
        raise Refused("add needs at least one --step")
    rollback_steps = [_parse_step(s, "--rollback-step") for s in args.rollback_step]
    texts = _shared_texts(args) + [args.verify, args.rollback or ""]
    for s in steps + rollback_steps:
        texts += [s["shell"], s["cmd"], s["expect"], s["prompts"]]
    _check_text(texts)
    item = {"repo": args.repo, "title": args.title, "why": args.why, "kind": "steps",
            "steps": steps, "verify": args.verify}
    if args.rollback is not None:
        item["rollback"] = args.rollback
    if rollback_steps:  # none passed: a re-add keeps the ones the item has
        item["rollback_steps"] = rollback_steps
    return _common(args, item)


def _build_decision(args) -> dict:
    """The fields this call passed. The answer goes to top-level `chosen`/`other` only."""
    options = [_parse_option(o) for o in args.option]
    if len(options) < 2:
        raise Refused("add-decision needs at least two --option")
    _check_text(_shared_texts(args) + [o["label"] + " " + o["detail"] for o in options])
    item = {"repo": args.repo, "title": args.title, "kind": "decision",
            "decision": {"options": options}}
    if args.why:
        item["why"] = args.why
    return _common(args, item)


def _redacted(text: str) -> str:
    """Free text from the processor is redacted, not refused; say what was removed."""
    text, kinds = rblib.redact(text)
    if kinds:
        print("redacted: " + ", ".join(kinds), file=sys.stderr)
    return text


def _waited(handed_at, now: datetime | None = None) -> str:
    """How long an item has sat in the agent queue: "3h", "7d", or "age unknown"."""
    try:
        then = datetime.fromisoformat(str(handed_at))
    except ValueError:
        return "age unknown"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    hours = max(0, int(((now or _now()) - then).total_seconds() // 3600))
    return f"{hours}h" if hours < 48 else f"{hours // 24}d"


def _find(state: dict, item_id: str) -> dict:
    for it in state["items"]:
        if it.get("id") == item_id:
            return it
    raise Refused(f"unknown item id: {item_id}")


def _add_like(item: dict, state_path: Path, cwd: Path | None) -> int:
    def fn(state):
        return _upsert(state, item)[0]

    try:
        item_id = rblib.mutate(fn, state_path)
    except OSError as e:
        if not isinstance(e, PermissionError) and e.errno not in _NOT_WRITABLE:
            raise  # e.g. a missing state directory: an error, not an inbox case
        root = _repo_root(cwd or Path.cwd())
        if root is None:
            print(f"error: cannot write {state_path} ({e}) and {cwd or Path.cwd()} "
                  "is not inside a git repo, so no inbox fallback", file=sys.stderr)
            return ERROR
        path = write_inbox(item, root)
        print(f"state not writable; queued in inbox: {path}")
        return INBOXED
    print(item_id)
    return OK


def _mutating(fn, state_path: Path) -> int:
    rblib.mutate(fn, state_path)
    return OK


def _run(args, state_path: Path, cwd: Path | None) -> int:
    cmd = args.cmd
    if cmd == "add":
        return _add_like(_build_add(args), state_path, cwd)
    if cmd == "add-decision":
        return _add_like(_build_decision(args), state_path, cwd)
    if cmd == "list":
        want_repo = (args.repo or "").strip().lower()
        for it in rblib.load(state_path)["items"]:
            if args.state and it.get("state") != args.state:
                continue
            if args.waiting and not it.get("waiting_on"):
                continue
            if want_repo and str(it.get("repo") or "").strip().lower() != want_repo:
                continue
            line = f'{it["id"]}  {it.get("state")}  {it.get("repo")}  {it.get("title")}'
            if it.get("waiting_on"):
                # Trailing, so the first four columns stay as they were for every reader.
                line += f'  [waiting on {it["waiting_on"]}: {_waited(it.get("handed_at"))}]'
            print(line)
        return OK
    if cmd == "show":
        st = rblib.load(state_path)
        for it in st["items"] + st["done_log"]:
            if it.get("id") == args.id:
                print(json.dumps(it, indent=2, ensure_ascii=False))
                return OK
        raise Refused(f"unknown item id: {args.id}")
    if cmd == "verified":
        note = _redacted(args.note)

        def fn(state):
            try:
                rblib.move_to_done_log(state, args.id, f"verified: {note}", _agent(), _now())
            except KeyError:
                raise Refused(f"unknown item id: {args.id}") from None
        return _mutating(fn, state_path)
    if cmd == "reopen":
        note = _redacted(args.note)
        # A command is never redacted (that would leave a broken command): it is refused.
        steps = [_parse_step(s) for s in args.step]
        _check_text([t for s in steps for t in (s["shell"], s["cmd"], s["expect"])])

        def fn(state):
            it = _find(state, args.id)
            it["state"] = "open"
            it["agent_note"] = note
            it["agent_steps"] = steps  # always replaced: old commands never outlive their note
            it["waiting_on"] = None    # back on the owner's list
            it["handed_at"] = None
            # The note answers the input as it is now. Until they change it, this item is
            # not unhandled input (rblib.unhandled), so it does not force another run.
            it["seen_fp"] = rblib.item_fingerprint(it)
        return _mutating(fn, state_path)
    if cmd == "handoff":
        # The owner has done their part (answered, approved, pasted); the rest needs an agent
        # with more powers than the processor. The item leaves their to-do list and says so;
        # `list --waiting` is the queue an agent works from. Never "go find a session".
        note = _redacted(args.note)
        acted_on = sorted(a.strip() for a in args.answer if a.strip())

        def fn(state):
            it = _find(state, args.id)
            # Checked under the same lock as the write: if the owner changed their answer after
            # the caller read it, the approval in `note` is for an answer that is gone.
            current = sorted(a for a in ((it.get("chosen") or "").strip(),
                                         (it.get("other") or "").strip()) if a)
            if current and not acted_on:
                raise Refused(f"{args.id} has an answer: pass --answer with the answer you "
                              "acted on (once each for `chosen` and `other` when both are set)")
            if acted_on != current:
                raise Refused(f"{args.id}: the answer is not the one you acted on "
                              f"(now: {current or 'none'}). Not handed off: read the item again")
            # A second handoff (a better note) keeps the first date: the age the page
            # shows is how long the work has waited, not how fresh the note is.
            if not it.get("waiting_on") or not it.get("handed_at"):
                it["handed_at"] = _now().isoformat(timespec="seconds")
            it["state"] = "open"
            it["waiting_on"] = "agent"
            it["agent_note"] = note
            it["agent_steps"] = []
        return _mutating(fn, state_path)
    if cmd == "link":
        def fn(state):
            it = _find(state, args.id)
            if args.none:
                it["with"] = None
                return
            if args.with_item == args.id:
                raise Refused("an item cannot go with itself")
            _find(state, args.with_item)
            it["with"] = args.with_item
        return _mutating(fn, state_path)
    if cmd == "reply":
        text = _redacted(args.text)

        def fn(state):
            for n in state["notes_claude"]:
                if n.get("id") == args.note_id:
                    n["reply"] = text
                    n["status"] = "asked-back" if args.asked_back else "answered"
                    return
            raise Refused(f"unknown note id: {args.note_id}")
        return _mutating(fn, state_path)
    if cmd == "restore":
        def fn(state):
            try:
                it = rblib.restore_from_done_log(state, args.id)
            except KeyError:
                raise Refused(f"unknown done-log id: {args.id}") from None
            it["state"] = "open"
        return _mutating(fn, state_path)
    raise Refused(f"unknown command: {cmd}")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="runbook")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, why_required):
        sp.add_argument("--repo", required=True)
        sp.add_argument("--title", required=True)
        sp.add_argument("--why", required=why_required, default="")
        sp.add_argument("--due")
        sp.add_argument("--after", action="append", default=[])
        sp.add_argument("--with", dest="with_item")
        sp.add_argument("--priority")
        sp.add_argument("--tag", action="append", default=[])
        sp.add_argument("--source")

    a = sub.add_parser("add")
    common(a, True)
    a.add_argument("--step", action="append", default=[])
    a.add_argument("--verify", required=True)
    a.add_argument("--rollback", help="how to undo it, in words (shown as text; `backticks` copy)")
    a.add_argument("--rollback-step", action="append", default=[],
                   help='a command that undoes it, as "shell|cmd|expect" (same rules as --step)')

    d = sub.add_parser("add-decision")
    common(d, False)
    d.add_argument("--option", action="append", default=[])

    ls = sub.add_parser("list")
    ls.add_argument("--state", choices=rblib.ITEM_STATES)
    ls.add_argument("--waiting", action="store_true",
                    help="only items handed to an agent (`handoff`): the agent work queue")
    ls.add_argument("--repo", help="only this repo's items (case-insensitive)")
    sub.add_parser("show").add_argument("id")
    for name in ("verified", "reopen", "handoff"):
        v = sub.add_parser(name)
        v.add_argument("id")
        v.add_argument("--note", required=True)
        if name == "reopen":
            v.add_argument("--step", action="append", default=[])
        if name == "handoff":
            v.add_argument("--answer", action="append", default=[],
                           help="the answer you acted on (the item's `chosen` / `other`); "
                                "required when the item has one, refused if it has changed")
    ln = sub.add_parser("link")
    ln.add_argument("id")
    how = ln.add_mutually_exclusive_group(required=True)
    how.add_argument("--with", dest="with_item")
    how.add_argument("--none", action="store_true")
    r = sub.add_parser("reply")
    r.add_argument("note_id")
    r.add_argument("--text", required=True)
    r.add_argument("--asked-back", action="store_true")
    sub.add_parser("restore").add_argument("id")
    return p


def main(argv: list[str], state_path: Path = rblib.STATE, cwd: Path | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:  # argparse exits 2 on bad usage, 0 on --help
        return int(e.code or 0)
    global _CONFIG_DIR
    _CONFIG_DIR = Path(state_path).parent
    try:
        return _run(args, Path(state_path), cwd)
    except Refused as e:
        print(str(e), file=sys.stderr)
        return REFUSED
    except (rblib.LockTimeout, rblib.CorruptState, rblib.StaleVersion, OSError) as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return ERROR


if __name__ == "__main__":
    # UTF-8 whatever the console's code page: a piped stdout on Windows is cp1252, and one
    # check mark in a title would make `list` and `show` fail for the processor.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    # process.py sets RUNBOOK_STATE when it runs against a non-default state file.
    sys.exit(main(sys.argv[1:], Path(os.environ.get("RUNBOOK_STATE") or rblib.STATE)))
