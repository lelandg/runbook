"""Session-start hook: show a Claude Code session the runbook items waiting on an agent.

Claude Code adds whatever a SessionStart hook prints to the session's starting context.
This prints the agent queue (`runbook list --waiting`) for the session's repo, oldest
first, with how long each item has waited, and a one-line count for other repos.

2026-12-01: six items the owner had finished sat "with Claude" for up to a week because
no session read the queue. A written rule depends on the session following it; this puts
the list in front of every session.

Read-only. It never writes state, prints nothing when the queue is empty, and exits 0
whatever happens, so it cannot block or slow a session. It prints nothing inside the
runbook processor's own run, whose procedure is to skip these items.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rblib  # noqa: E402
import runbook  # noqa: E402

TITLE_MAX = 100
GIT_TIMEOUT_S = 3
# process.py sets these on the processor's `claude -p` run. That run has less power than
# the admin agent and is told to skip items already waiting; this text would contradict it.
PROCESSOR_ENV = ("RUNBOOK_PROCESSOR", "RUNBOOK_STATE")


def repo_name(cwd: str | None) -> str | None:
    """The session's repo as the runbook names it: the origin remote's last path part.

    A worktree folder (cl-pr516) has the same remote as its repo, so it still matches.
    Falls back to the checkout's folder name for a repo with no remote.
    """
    if not cwd:
        return None
    for args in (("remote", "get-url", "origin"), ("rev-parse", "--show-toplevel")):
        try:
            r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            return None
        out = r.stdout.strip()
        if r.returncode == 0 and out:
            name = out.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
            return name[:-4] if name.endswith(".git") else name
    return None


def _hours(item: dict, now: datetime) -> float:
    """Hours in the queue; an item with no date sorts first, as the oldest."""
    try:
        then = datetime.fromisoformat(str(item.get("handed_at")))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return max(0.0, (now - then).total_seconds() / 3600)
    except ValueError:
        return float("inf")


def render(state: dict, repo: str | None, now: datetime | None = None,
           cfg: dict | None = None) -> str:
    """The text for the session, or "" when nothing is waiting on an agent."""
    now = now or runbook._now()
    cfg = rblib.config() if cfg is None else cfg
    who = rblib.owner(cfg)
    who = who[0].upper() + who[1:]
    rules = cfg.get("agent_rules")
    rules = f" Rules: {rules}." if isinstance(rules, str) and rules.strip() else ""
    waiting = [i for i in state.get("items", []) if i.get("waiting_on")]
    if not waiting:
        return ""
    want = (repo or "").strip().lower()
    mine = [i for i in waiting if want and str(i.get("repo") or "").strip().lower() == want]
    others = [i for i in waiting if i not in mine]
    lines: list[str] = []
    if mine:
        n = len(mine)
        lines.append(f"Runbook: {n} item{'' if n == 1 else 's'} waiting on the admin agent (an interactive "
                     f"Claude Code session) for {repo}. {who}'s page says they are with Claude, and "
                     "nothing else picks them up.")
        for i in sorted(mine, key=lambda i: -_hours(i, now)):
            title = " ".join(str(i.get("title") or "").split())[:TITLE_MAX]
            lines.append(f"  {i.get('id')}  {runbook._waited(i.get('handed_at'), now):<11}  {title}")
        lines.append("If that is you: work each one (`runbook show <id>`, then `runbook verified <id> --note "
                     f"...`) or give it back with `runbook reopen`.{rules} "
                     "An unattended run (a scheduled task, another CLI) leaves them alone.")
    if others:
        oldest = max(others, key=lambda i: _hours(i, now))
        n = len(others)
        lead = "Other repos" if mine else "Runbook: nothing is waiting on the agent for this repo. Other repos"
        lines.append(f"{lead}: {n} item{'' if n == 1 else 's'} waiting on an agent "
                     f"(oldest {runbook._waited(oldest.get('handed_at'), now)}); "
                     "`runbook list --waiting` shows them.")
    return "\n".join(lines)


def main(stdin_text: str = "", state_path: Path = rblib.STATE, out=None) -> int:
    try:
        if any(os.environ.get(k) for k in PROCESSOR_ENV):
            return 0
        try:
            cwd = json.loads(stdin_text or "{}").get("cwd")
        except (ValueError, AttributeError):
            cwd = None
        text = render(rblib.load(Path(state_path)), repo_name(cwd or str(Path.cwd())))
        if text:
            # Bytes, as UTF-8: a piped stdout on Windows is cp1252, and one arrow or dash
            # in a title would raise and silently drop the whole queue.
            (out or sys.stdout.buffer).write((text + "\n").encode("utf-8"))
    except Exception:  # a hook must never break a session start
        pass
    return 0


def _cli(argv: list[str]) -> int:
    """`queue_hook.py [--state PATH]`, hook input as JSON on stdin (UTF-8)."""
    state = Path(argv[1]) if len(argv) == 2 and argv[0] == "--state" else rblib.STATE
    try:
        data = "" if sys.stdin.isatty() else sys.stdin.buffer.read().decode("utf-8", errors="replace")
    except Exception:
        data = ""
    return main(data, state)


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
