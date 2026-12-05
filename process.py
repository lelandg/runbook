"""Processor: no model call unless something the owner changed (see the design doc)."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import rblib

ROOT = rblib.ROOT
PROMPT = ROOT / "processor-prompt.md"
LOCAL_PROMPT = "processor-prompt.local.md"  # in the home, else the code dir; appended
LOCK_STALE_S = 2 * 60 * 60
TIMEOUT_S = 45 * 60
POST_WAIT_S = 60.0
PUSH_TIMEOUT_S = 60

Runner = Callable[[list, Path], tuple]

# The unattended run reads third-party text (PR bodies, issue text, pasted
# output), so by default it can read files, change state through the runbook CLI, and
# view GitHub items, nothing more. No Edit/Write: with them it could rewrite this
# code and then run it through the allowed CLI call. No `git -C` or bare `gh`: git
# aliases and hooks, and `gh alias set --shell`, reach a full shell.
# config.json "allowed_tools" replaces this list wholesale; "extra_allowed_tools" adds
# to it. Each addition widens what a prompt injection could do: see the README.
BASE_TOOLS = ("Read", "Glob", "Grep", "Bash(gh pr view:*)", "Bash(gh pr checks:*)",
              "Bash(gh issue view:*)", "Bash(gh run view:*)")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
PYTHON = "python" if os.name == "nt" else "python3"


def runbook_command() -> str:
    """The exact CLI call the processor is allowed to make (its Bash allowlist prefix).

    Forward slashes: the model's shell is bash, also on Windows (Git Bash). The path
    must not contain spaces, since the allowlist rule names it unquoted.
    """
    return f"RUNBOOK_AGENT=processor {PYTHON} {(ROOT / 'runbook.py').as_posix()}"


def default_tools() -> tuple:
    return (*BASE_TOOLS, f"Bash({runbook_command()}:*)")

# The task runs under pythonw, which has no console, so every console child
# (claude, git, taskkill) would otherwise get a new visible window. With
# CREATE_NO_WINDOW the child gets a hidden console its own children inherit.
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def load_config(state_dir: Path) -> dict:
    cfg = {"model": "opus", "effort": "medium", "daily_cap": 30}
    cfg.update(rblib.config(state_dir))
    cfg["_state_dir"] = str(state_dir)
    return cfg


def build_prompt(cfg: dict) -> str:
    """The shipped prompt with this install's values, plus the user's local additions."""
    roots = rblib.code_roots(cfg)
    who = rblib.owner(cfg)
    values = {
        "owner": who,
        "Owner": who[:1].upper() + who[1:],  # at the start of a sentence
        "runbook": runbook_command(),
        "python": PYTHON,
        "code_roots": ", ".join(f"`{r.as_posix()}`" for r in roots) or "(none configured)",
    }
    text = PROMPT.read_text(encoding="utf-8")
    for k, v in values.items():
        text = text.replace("{" + k + "}", v)
    local = Path(cfg.get("_state_dir") or rblib.HOME) / LOCAL_PROMPT  # only the home's
    if local.is_file():
        text += "\n" + local.read_text(encoding="utf-8")
    return text


def _tool_list(cfg: dict, key: str, default) -> list:
    value = cfg.get(key, default)
    if value is None and key == "extra_allowed_tools":
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(t, str) for t in value):
        raise ValueError(f"{key} must be a list of strings")
    return [t.strip() for t in value]


def _check_tool(rule: str) -> None:
    """Refuse a rule that amounts to an unrestricted shell."""
    if rule == "Bash":
        raise ValueError("allowed_tools must not grant bare Bash; list Bash(<prefix>:*) rules")
    if rule.startswith("Bash(") and rule.endswith(")"):
        prefix = rule[5:-1].strip()
        if prefix.endswith(":*"):
            prefix = prefix[:-2].strip()
        if not prefix or prefix in ("*", ":*") or prefix.startswith("*"):
            raise ValueError(f"tool rule {rule!r} allows any command; name a command prefix")


def build_command(cfg: dict) -> list:
    tools = _tool_list(cfg, "allowed_tools", default_tools())
    extra = _tool_list(cfg, "extra_allowed_tools", [])
    tools += [t for t in extra if t not in tools]
    tools = [t for t in tools if t]
    if not tools:  # an empty list means nothing, never "use the defaults"
        raise ValueError("allowed_tools is empty; list the tools the processor may use")
    for t in tools:
        _check_tool(t)
    claude = cfg.get("claude")
    exe = str(rblib.native_path(claude)) if isinstance(claude, str) and claude.strip() else (
        shutil.which("claude") or "claude")
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        # cmd.exe cuts a multi-line argument at the first newline, so the prompt would
        # arrive truncated. Point config.json "claude" at the native claude.exe.
        raise ValueError(f"claude resolves to a batch shim ({exe}); set config.json "
                         "\"claude\" to the native claude.exe")
    # The built-in tools this run may load at all: the names the rules are about.
    builtins = list(dict.fromkeys(t.split("(", 1)[0].strip() for t in tools))
    cmd = [
        exe, "-p", build_prompt(cfg),
        "--model", cfg["model"], "--effort", cfg["effort"],
        # --allowedTools only adds approvals. Without these, allow rules saved in the
        # owner's user/project/local settings (or MCP servers) would run here unasked:
        # load no settings files, no MCP servers, and only the tools named above.
        "--setting-sources", "",
        "--strict-mcp-config",
        "--tools", ",".join(builtins),
        # "default", not "acceptEdits": acceptEdits approves file edits by itself, whatever
        # --allowedTools says. Here only the listed tools run, and edit tools the config
        # does not grant are refused outright as well.
        "--permission-mode", "default",
        "--allowedTools", *tools,
    ]
    denied = [t for t in EDIT_TOOLS if t not in tools]
    if denied:
        cmd += ["--disallowedTools", *denied]
    for r in rblib.code_roots(cfg):
        cmd += ["--add-dir", r.as_posix()]
    return cmd + ["--output-format", "json"]


def _trailers(cfg: dict) -> list:
    t = cfg.get("commit_trailers") or []
    return [str(x) for x in t] if isinstance(t, list) else []


def _parse_result(code: int, out: str) -> tuple:
    """Return (result line, ok)."""
    if code != 0:
        return f"error: exit {code}", False
    try:
        text = str(json.loads(out)["result"])
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return (lines[-1] if lines else "error: empty result"), bool(lines)
    except (ValueError, KeyError, TypeError):
        return f"error: {out.strip()[:100]}", False


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Inherited from a caller (a git hook, another tool), these override `git -C` and
# would point every command at some other repository.
_GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                      "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
                      "GIT_PREFIX", "GIT_CEILING_DIRECTORIES")


def _git_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _GIT_LOCATION_VARS}
    env.update(extra)
    return env


GIT_TIMEOUT_S = 120


def _git(d: Path, *args: str) -> subprocess.CompletedProcess:
    # Bounded: a hung commit hook would otherwise hold process.lock for good. Callers
    # run it inside try blocks that log the TimeoutExpired and keep the run's result.
    return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                          env=_git_env(), stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)


def _tracks_state(d: Path, name: str) -> bool:
    """True only when the home is a git repo that tracks the state file: a data repo.

    The default home is the code checkout, where runbook.json is gitignored. There the
    processor must neither commit nor push: pushing would publish whatever unrelated
    commits that checkout's branch is carrying.
    """
    if _git(d, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        return False
    return _git(d, "ls-files", "--error-unmatch", "--", name).returncode == 0


def _commit(state_path: Path, reason: str, result: str, trailers: list | None = None) -> None:
    d, name = state_path.parent, state_path.name
    try:
        if not _tracks_state(d, name):
            return
        if not _git(d, "status", "--porcelain", "--", name).stdout.strip():
            return
        subject = f"process: {reason} {result}".replace("\n", " ")
        body = ["-m", "\n".join(trailers)] if trailers else []
        r = _git(d, "commit", "-m", subject, *body, "--", name)
        if r.returncode != 0:
            _push_log(d, f"commit failed, exit {r.returncode}: {(r.stderr or r.stdout).strip()[:500]}")
    except Exception as e:  # git missing, anything: log it, keep the run's result
        _push_log(d, f"could not commit: {e}")


def _push(state_path: Path) -> None:
    """Send new commits to the remote so GitHub holds the runbook, not only this disk.
    Best effort: a failed push is retried by the next run, and it is never forced.
    Nothing here may raise: it runs in a finally block and must not replace the result."""
    d = Path(state_path).parent
    try:
        if not _tracks_state(d, Path(state_path).name):
            return
        branch = _git(d, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        remote = _git(d, "config", f"branch.{branch}.remote").stdout.strip()
        merge = _git(d, "config", f"branch.{branch}.merge").stdout.strip()
        if not branch or branch == "HEAD" or not remote or not merge:
            return  # detached, or no upstream: a local-only repo
        if _git(d, "rev-list", "--count", "@{u}..HEAD").stdout.strip() in ("", "0"):
            return
        # Unattended: no terminal prompt, no askpass window, no credential-manager dialog.
        env = _git_env(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="",
                       GCM_INTERACTIVE="never")
        # Explicit destination: the upstream may have another name than the local branch.
        cmd = ["git", "-C", str(d), "-c", "core.askPass=", "push", "--quiet",
               remote, f"HEAD:{merge}"]
        # stderr goes to a file, not a pipe: a helper process that outlives a killed
        # git would hold a pipe open and block this run (and its lock) for good.
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=err, start_new_session=(os.name != "nt"),
                                    creationflags=NO_WINDOW, env=env)
            try:
                code = proc.wait(timeout=PUSH_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
                _push_log(d, f"timed out after {PUSH_TIMEOUT_S}s")
                return
            if code != 0:
                err.seek(0)
                msg = err.read(2000).decode("utf-8", errors="replace").strip()[:500]
                _push_log(d, f"exit {code}: {msg}")
    except Exception as e:  # git missing, bad config, anything: log it, keep the run's result
        _push_log(d, f"could not push: {e}")


def _push_log(d: Path, msg: str) -> None:
    """A failed push leaves GitHub stale with nobody watching, so it is written down."""
    try:
        logs = d / "logs"
        logs.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(logs / "push.log", "a", encoding="utf-8") as f:
            f.write(f"{stamp} push failed: {msg}\n")
    except OSError:
        pass


def run(reason: str, state_path: Path, now: datetime, runner: Runner) -> str:
    state_path = Path(state_path)
    cm = rblib.locked(state_path.parent / "process.lock", stale_s=LOCK_STALE_S, wait_s=0)
    try:
        cm.__enter__()
    except rblib.LockTimeout:
        return "skipped: run in progress"
    try:
        try:
            return _run_locked(reason, state_path, now, runner)
        finally:
            # Every run, including "no changes": a push that failed earlier is retried
            # as soon as the remote is reachable again.
            _push(state_path)
    finally:
        cm.__exit__(None, None, None)


def _run_locked(reason: str, state_path: Path, now: datetime, runner: Runner) -> str:
    cfg = load_config(state_path.parent)
    today = now.astimezone().date()
    today_s = today.isoformat()

    def stamp(state: dict, result: str) -> None:
        state["last_run"] = {"at": _iso(now), "reason": reason, "result": result}

    state = rblib.load(state_path)
    current = rblib.owner_hash(state, today)
    waiting = rblib.unhandled(state)
    # Input nobody acted on is never "no changes", even when an earlier run that skipped
    # it already stored its hash (2026-12-01 audit, C03).
    # `leftover` set with nothing unhandled: what a run skipped was settled outside a run
    # (an agent ran `handoff`, `reopen` or `verified`). The run that recorded it saw
    # everything else in this input, so the input is processed.
    settled = bool(state.get("leftover")) and state.get("attempted_hash") == current
    if not waiting and (current == state.get("processed_hash") or settled):
        def quiet(s: dict) -> None:
            # Clear the stale record on either path. Left behind, the hourly pass said
            # "skipped: repeated errors" for good, and the Submit report kept listing
            # finished work as "not acted on".
            if s.pop("leftover", None):
                s["error_streak"] = 0
            s["processed_hash"] = current
            stamp(s, "no changes")
        rblib.mutate(quiet, state_path)
        return "no changes"
    if (reason == "hourly" and state.get("error_streak", 0) >= 2
            and state.get("attempted_hash") == current):
        # Two tries on the same input. Say which case it is: the page shows this line.
        skipped = ("skipped: not acted on after 2 tries: " + ", ".join(waiting)
                   if waiting and state.get("leftover") else "skipped: repeated errors")
        rblib.mutate(lambda s: stamp(s, skipped), state_path)
        return skipped
    rt = state.get("runs_today") or {}
    if rt.get("date") == today_s and rt.get("count", 0) >= cfg["daily_cap"]:
        rblib.mutate(lambda s: stamp(s, "cap reached"), state_path)
        return "cap reached"

    start = rblib.load(state_path)
    rev0 = start.get("owner_rev", 0)
    hash0 = rblib.owner_hash(start, today)  # the input this run is given
    # What they had entered on each item when the run began (the fields `reopen` never writes).
    entered0 = {i.get("id"): (i.get("output"), i.get("chosen"), i.get("other"))
                for i in start.get("items", [])}
    try:
        cmd = build_command(cfg)
    except ValueError as e:  # bad allowed_tools: record it on the page, never launch claude
        bad = f"error: config: {e}"
        rblib.mutate(lambda s: stamp(s, bad), state_path)
        return bad
    # Not the code dir: the run's working directory is where Claude Code lets it edit and
    # whose CLAUDE.md/AGENTS.md it loads. An empty folder beside the logs needs neither.
    work = state_path.parent / "logs" / "work"
    work.mkdir(parents=True, exist_ok=True)
    code, out = runner(cmd, work)
    result, ok = _parse_result(code, out)
    final = [result]

    def after(s: dict) -> None:
        r = s.get("runs_today") or {}
        count = r.get("count", 0) if r.get("date") == today_s else 0
        s["runs_today"] = {"date": today_s, "count": count + 1}
        # An edit made mid-run must not be absorbed: leave it for the next run.
        edited = s.get("owner_rev", 0) != rev0
        # A `reopen` that landed after they changed an item stamped `seen_fp` on the new
        # input, though its note was written about the old one. Drop that stamp, so the
        # next run has to act on what they entered.
        for i in s.get("items", []):
            was = entered0.get(i.get("id"))
            if was is not None and was != (i.get("output"), i.get("chosen"), i.get("other")):
                i["seen_fp"] = None
        left = rblib.unhandled(s) if ok and not edited else []
        if ok and not left:  # a failed run leaves the hash alone so the work is retried
            s["processed_hash"] = "" if edited else rblib.owner_hash(s, today)
            s["last_processed"] = _iso(now)
            s["error_streak"] = 0
            s.pop("leftover", None)
        elif ok:
            # The run exited OK but skipped something they handed in. Storing the hash now
            # would make every later run say "no changes" for it. Count it like a failed
            # run instead: retried on the next hourly pass, at most twice, and named on
            # the page (2026-12-01 audit, C03).
            s["leftover"] = left
            final[0] = f"{result} [not acted on: {', '.join(left)}]"
        else:
            s.pop("leftover", None)
        if not ok or left:
            # The two tries are per input: a streak earned on other input (skipped or
            # failed) does not count against something handed in since.
            # A run is charged for the input it was given. If they changed it mid-run, the
            # new input has not had a try yet. Otherwise use the hash as it is now: the
            # run's own `reopen` may have moved it, and that is what the next run compares.
            tried = hash0 if edited else rblib.owner_hash(s, today)
            same = s.get("attempted_hash") == tried
            s["error_streak"] = (s.get("error_streak", 0) if same else 0) + 1
            s["attempted_hash"] = tried
        rblib.prune_done_log(s, now)
        stamp(s, final[0])

    try:
        with rblib.locked(state_path.with_name(state_path.name + ".lock"), wait_s=POST_WAIT_S):
            st = rblib.load(state_path)
            after(st)
            rblib.save(st, state_path)
    except rblib.LockTimeout:
        return "error: state lock"
    _commit(state_path, reason, final[0], _trailers(cfg))
    return final[0]


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=NO_WINDOW)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()


def _subprocess_runner(reason: str, now: datetime, logs: Path | None = None,
                       state_path: Path | None = None) -> Runner:
    # The model changes state only through runbook.py, which reads RUNBOOK_STATE,
    # so a non-default --state reaches the CLI calls it makes.
    # Absolute: the child runs with cwd=ROOT, so a relative path would name another file.
    # RUNBOOK_PROCESSOR marks this run for queue_hook.py: the session-start hook prints the
    # agent queue for interactive sessions and must stay silent here.
    env = dict(os.environ, RUNBOOK_PROCESSOR="1")
    if state_path:
        env["RUNBOOK_STATE"] = str(Path(state_path).resolve())

    def runner(cmd: list, cwd: Path) -> tuple:
        d = logs or Path(state_path or rblib.STATE).resolve().parent / "logs"
        d.mkdir(exist_ok=True)
        stem = f"{now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{reason}"
        log, err = d / f"{stem}.log", d / f"{stem}.err.log"
        with open(log, "wb") as fo, open(err, "wb") as fe:
            try:
                proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=fo,
                                        stderr=fe, start_new_session=(os.name != "nt"),
                                        creationflags=NO_WINDOW, env=env)
            except OSError as e:
                return 127, str(e)
            try:
                code = proc.wait(timeout=TIMEOUT_S)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
                return 124, "timeout"
        return code, log.read_text(encoding="utf-8", errors="replace")
    return runner


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="process")
    ap.add_argument("--reason", choices=("hourly", "submit"), required=True)
    ap.add_argument("--state", type=Path, default=rblib.STATE)
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    runner = _subprocess_runner(args.reason, now, state_path=args.state)
    result = run(args.reason, args.state, now, runner)
    print(result)
    return 1 if result.startswith("error") else 0


if __name__ == "__main__":
    sys.exit(main())
