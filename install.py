#!/usr/bin/env python3
"""Install the runbook as a per-user service on Windows, macOS or Linux.

    python install.py [--dry-run] [--wsl] [--uninstall]

Creates the per-install token, the always-on page server and the hourly processor
(Task Scheduler on Windows, LaunchAgents on macOS, systemd user units on Linux),
the `runbook` CLI shim in ~/.local/bin, and the `.runbook/` line in the global git
ignore. Each step checks the current state first and prints `exists:`, `created:`,
`updated:` or `skipped:`; `--dry-run` prints what it would do and changes nothing.

It never elevates, never edits PATH, a crontab or Claude Code's settings (it prints
what to add instead), and never prints the token value. `--uninstall` removes what
it creates, never the token or the data.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, NamedTuple
from xml.sax.saxutils import escape

CODE = Path(__file__).resolve().parent

SERVER_TASK = "Runbook\\Server"
PROCESSOR_TASK = "Runbook\\Processor"
WATCHDOG_MINUTES = 5
LABEL_PREFIX = "io.github.runbook"
SERVER_LABEL = f"{LABEL_PREFIX}.server"
PROCESSOR_LABEL = f"{LABEL_PREFIX}.processor"
SERVER_UNIT = "runbook-server.service"
PROCESSOR_UNIT = "runbook-processor.service"
PROCESSOR_TIMER = "runbook-processor.timer"
IGNORE_LINE = ".runbook/"
DEFAULT_PORT = 8765
TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


class InstallError(Exception):
    """A step that changes the machine failed; the run stops there."""


class Result(NamedTuple):
    rc: int
    out: str
    err: str = ""


# --- pure artifact builders --------------------------------------------------


def sh_quote(s: str) -> str:
    """One single-quoted POSIX shell word, whatever the string holds."""
    return "'" + s.replace("'", "'\\''") + "'"


def posix_shim(python: str, code_dir: str, home: str | None = None) -> str:
    """~/.local/bin/runbook: an executable on PATH, not a shell alias.

    Aliases exist only in interactive shells, so `bash -lc 'runbook ...'` and agent
    shells would never see one. The script path is one single-quoted word, so a
    path with spaces or quotes stays one argument.
    """
    env = f"RUNBOOK_HOME={sh_quote(home)} " if home else ""
    return f'#!/bin/sh\n{env}exec {shlex.quote(python)} {sh_quote(code_dir.rstrip("/") + "/runbook.py")} "$@"\n'


def windows_shim(python: str, code_dir: str) -> str:
    """%USERPROFILE%\\.local\\bin\\runbook.cmd (CRLF; % doubled for cmd)."""
    script = code_dir.rstrip("\\/") + "\\runbook.py"
    return f'@"{python}" "{script}" %*\r\n'.replace("%", "%%").replace("%%*", "%*")


def startup_launcher() -> str:
    # The launcher asks Task Scheduler to start the service and never starts pythonw
    # itself: the task allows one instance, so login and the watchdog cannot race,
    # and the server never belongs to the process tree of whatever ran the launcher.
    return f'@echo off\r\nschtasks.exe /run /tn "{SERVER_TASK}" >nul 2>&1\r\n'


def task_xml(kind: str, pythonw: str, code_dir: str, user_id: str, start: str) -> str:
    """Task Scheduler XML for `Runbook\\Server` (kind "server") or `Runbook\\Processor`.

    The service must be started by Task Scheduler, not by a shell: a process started
    from an agent session (Start-Process, start "") belongs to that app's process
    tree and is closed with it when the app updates; that took the page down twice
    in November 2026. The server's trigger repeats every few minutes with no end, so
    a server that has stopped for any reason is back within WATCHDOG_MINUTES; while
    it runs, IgnoreNew makes each repeat a no-op. No time limit (PT0S): the default
    would stop it after 72 hours. Runs as the current user with an interactive token
    (no stored password) and least privilege.
    """
    code = code_dir.rstrip("\\/")
    if kind == "server":
        script, extra, interval, limit = "server.py", "", f"PT{WATCHDOG_MINUTES}M", "PT0S"
        desc = "Runbook page server on 127.0.0.1; the repeat restarts it if it stopped."
    elif kind == "processor":
        # process.py stops claude after 45 minutes, so one hour bounds a hung run.
        script, extra, interval, limit = "process.py", " --reason hourly", "PT1H", "PT1H"
        desc = "Runbook hourly processor."
    else:
        raise ValueError(kind)
    args = f'"{code}\\{script}"{extra}'
    e = escape
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="{TASK_NS}">
  <RegistrationInfo>
    <Description>{e(desc)}</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>{interval}</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{e(start)}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{e(user_id)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>"{e(pythonw)}"</Command>
      <Arguments>{e(args)}</Arguments>
      <WorkingDirectory>{e(code)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


# Settings whose absence from an exported task means the Task Scheduler default.
_TASK_DEFAULTS = {
    "MultipleInstancesPolicy": "IgnoreNew",
    "DisallowStartIfOnBatteries": "true",
    "StopIfGoingOnBatteries": "true",
    "StartWhenAvailable": "false",
    "ExecutionTimeLimit": "PT72H",
    "LogonType": "InteractiveToken",
    "RunLevel": "LeastPrivilege",
    "Interval": "",
    "Command": "",
    "Arguments": "",
    "WorkingDirectory": "",
}


def task_fingerprint(xml: str) -> dict:
    """The parts of a task that matter, so an exported task compares to a generated one.

    Task Scheduler rewrites what it stores (SID for user name, its own element order,
    a URI, dates), so text equality would report every task as changed.
    """
    xml = re.sub(r"^\s*<\?xml[^>]*\?>", "", xml.lstrip("\ufeff"))
    root = ET.fromstring(xml)
    ns = {"t": TASK_NS}
    out = {}
    for key, default in _TASK_DEFAULTS.items():
        el = root.find(f".//t:{key}", ns)
        val = el.text.strip() if el is not None and el.text else default
        if key == "Command":
            val = val.strip('"').casefold()
        elif key == "WorkingDirectory":
            val = val.rstrip("\\/").casefold()
        out[key] = val
    return out


def launch_agents(python: str, code_dir: str, data_dir: str, path: str | None = None) -> dict[str, dict]:
    """The two LaunchAgent plists (as dicts), keyed by label.

    launchd starts agents with a bare PATH (/usr/bin:/bin:...), where neither `claude` nor
    a Homebrew git is found, so the installing shell's PATH is passed on.
    """
    code = code_dir.rstrip("/")
    logs = data_dir.rstrip("/") + "/logs"
    env = {"EnvironmentVariables": {"PATH": path}} if path else {}
    return {
        SERVER_LABEL: {
            "Label": SERVER_LABEL,
            "ProgramArguments": [python, f"{code}/server.py"],
            "WorkingDirectory": code,
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": f"{logs}/server.stdout.log",
            "StandardErrorPath": f"{logs}/server.stderr.log",
            **env,
        },
        PROCESSOR_LABEL: {
            "Label": PROCESSOR_LABEL,
            "ProgramArguments": [python, f"{code}/process.py", "--reason", "hourly"],
            "WorkingDirectory": code,
            "StartInterval": 3600,
            "StandardOutPath": f"{logs}/processor.stdout.log",
            "StandardErrorPath": f"{logs}/processor.stderr.log",
            **env,
        },
    }


def _systemd_word(s: str) -> str:
    """One double-quoted word for ExecStart (specifiers and $ escaped)."""
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{s}"'


def systemd_units(python: str, code_dir: str, path: str | None = None) -> dict[str, str]:
    """The three systemd user unit files, keyed by file name.

    The user manager's PATH often lacks ~/.local/bin, where `claude` lives, so the
    installing shell's PATH is passed on.
    """
    code = code_dir.rstrip("/")
    wd = code.replace("%", "%%")
    py = _systemd_word(python)
    env = ""
    if path:
        v = ("PATH=" + path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        env = f'Environment="{v}"\n'
    return {
        SERVER_UNIT: (
            "[Unit]\n"
            "Description=Runbook page server (127.0.0.1)\n"
            "\n[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={wd}\n"
            f"{env}"
            f"ExecStart={py} {_systemd_word(code + '/server.py')}\n"
            "Restart=always\n"
            "RestartSec=5\n"
            "\n[Install]\n"
            "WantedBy=default.target\n"
        ),
        PROCESSOR_UNIT: (
            "[Unit]\n"
            "Description=Runbook hourly processor\n"
            "\n[Service]\n"
            "Type=oneshot\n"
            f"WorkingDirectory={wd}\n"
            f"{env}"
            f"ExecStart={py} {_systemd_word(code + '/process.py')} --reason hourly\n"
        ),
        PROCESSOR_TIMER: (
            "[Unit]\n"
            "Description=Run the runbook processor hourly\n"
            "\n[Timer]\n"
            "OnCalendar=hourly\n"
            "Persistent=true\n"
            f"Unit={PROCESSOR_UNIT}\n"
            "\n[Install]\n"
            "WantedBy=timers.target\n"
        ),
    }


def crontab_lines(python: str, code_dir: str, port: int) -> list[str]:
    """Fallback without a systemd user manager: lines for `crontab -e` (printed only)."""
    code = code_dir.rstrip("/")
    cd = f"cd {sh_quote(code)} &&"
    server = f"{cd} {sh_quote(python)} {sh_quote(code + '/server.py')} >/dev/null 2>&1"
    probe = (f"{sh_quote(python)} -c \"import socket,sys; s=socket.socket(); s.settimeout(2); "
             f"sys.exit(s.connect_ex(('127.0.0.1',{int(port)})))\"")
    lines = [
        f"@reboot {server}",
        f"0 * * * * {cd} {sh_quote(python)} {sh_quote(code + '/process.py')} --reason hourly >/dev/null 2>&1",
        f"*/{WATCHDOG_MINUTES} * * * * {probe} || ({server})",
    ]
    return [ln.replace("%", "\\%") for ln in lines]  # % ends a cron command line


def hook_entry(python: str, code_dir: str, windows: bool) -> dict:
    """The Claude Code SessionStart hook that prints the waiting items (printed only)."""
    if windows:
        # forward slashes and double quotes work in both cmd and Git Bash
        # (a plain replace, not Path.as_posix(), so the result is the same on any host OS)
        py, code = python.replace("\\", "/"), code_dir.replace("\\", "/").rstrip("/")
        cmd = f'"{py}" "{code}/queue_hook.py"'
    else:
        cmd = f"{shlex.quote(python)} {shlex.quote(code_dir.rstrip('/') + '/queue_hook.py')}"
    return {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": cmd}]}]}}


def to_wsl_path(p: str) -> str:
    """A Windows path as WSL names it: D:\\x -> /mnt/d/x, \\\\wsl.localhost\\Distro\\x -> /x."""
    m = re.match(r"^([A-Za-z]):[\\/]?(.*)$", p)
    if m:
        rest = m.group(2).replace("\\", "/")
        return f"/mnt/{m.group(1).lower()}/{rest}".rstrip("/")
    m = re.match(r"^[\\/]{2}(?:wsl\$|wsl\.localhost)[\\/][^\\/]+(.*)$", p, re.I)
    if m:
        return m.group(1).replace("\\", "/") or "/"
    raise InstallError(f"no WSL path for {p}")


# --- runner ------------------------------------------------------------------


def _decode(b: bytes) -> str:
    if b.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in b[:200]:
        return b.decode("utf-16", "replace")
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("mbcs" if os.name == "nt" else "latin-1", "replace")


def default_run(argv: list[str]) -> Result:
    try:
        p = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
    except FileNotFoundError:
        return Result(127, "", f"{argv[0]}: not found")
    except subprocess.TimeoutExpired:
        return Result(124, "", f"{argv[0]}: timed out")
    return Result(p.returncode, _decode(p.stdout), _decode(p.stderr))


@dataclass
class Ctx:
    code: Path              # the code checkout
    data: Path              # the runbook home (token, state, logs)
    user: Path              # the user's home folder; every user-scope file goes under it
    platform: str = sys.platform
    python: str = sys.executable
    pythonw: str | None = None
    dry_run: bool = False
    wsl: bool = False
    port: int = DEFAULT_PORT
    uid: int | None = None
    environ: dict = field(default_factory=lambda: dict(os.environ))
    run: Callable[[list[str]], Result] = default_run
    out: Callable[[str], None] = print
    now: datetime = field(default_factory=datetime.now)
    counts: dict = field(default_factory=dict)

    @property
    def windows(self) -> bool:
        return self.platform == "win32"

    def say(self, tag: str, msg: str) -> None:
        self.counts[tag] = self.counts.get(tag, 0) + 1
        if self.dry_run and tag in ("created", "updated", "removed"):
            tag = {"created": "would-create", "updated": "would-update", "removed": "would-remove"}[tag]
        self.out(f"{tag}: {msg}")

    def must(self, argv: list[str]) -> Result:
        r = self.run(argv)
        if r.rc != 0:
            detail = (r.err or r.out).strip()
            raise InstallError(f"{' '.join(argv)} failed (exit {r.rc}){': ' + detail if detail else ''}")
        return r


def _write_atomic(path: Path, data: bytes, mode: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def ensure_file(ctx: Ctx, path: Path, data: bytes, what: str, mode: int | None = None) -> str:
    try:
        have = path.read_bytes()
    except FileNotFoundError:
        have = None
    mode_ok = True
    if mode is not None and have is not None and os.name == "posix":
        mode_ok = (path.stat().st_mode & 0o777) == mode
    if have == data and mode_ok:
        ctx.say("exists", what)
        return "exists"
    tag = "created" if have is None else "updated"
    if not ctx.dry_run:
        _write_atomic(path, data, mode)
    ctx.say(tag, what)
    return tag


def remove_file(ctx: Ctx, path: Path, what: str) -> None:
    if path.exists():
        if not ctx.dry_run:
            path.unlink()
        ctx.say("removed", what)
    else:
        ctx.say("absent", what)


# --- steps -------------------------------------------------------------------


def step_token(ctx: Ctx) -> None:
    p = ctx.data / ".token"
    if p.exists():
        ctx.say("exists", f"token file {p} (value not shown)")
        return
    if not ctx.dry_run:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(secrets.token_hex(32))
    ctx.say("created", f"token file {p} (64 hex chars, value not shown)")


def _user_id(ctx: Ctx) -> str:
    user = ctx.environ.get("USERNAME") or getpass.getuser()
    dom = ctx.environ.get("USERDOMAIN")
    return f"{dom}\\{user}" if dom else user


def _startup_dir(ctx: Ctx) -> Path:
    appdata = ctx.environ.get("APPDATA")
    base = Path(appdata) if appdata else ctx.user / "AppData" / "Roaming"
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def step_task(ctx: Ctx, name: str, kind: str) -> None:
    start = ctx.now.strftime("%Y-%m-%dT00:00:00")
    want = task_xml(kind, ctx.pythonw or "pythonw.exe", str(ctx.code), _user_id(ctx), start)
    have = ctx.run(["schtasks", "/query", "/xml", "/tn", name])
    if have.rc == 0:
        try:
            same = task_fingerprint(have.out) == task_fingerprint(want)
        except ET.ParseError:
            same = False
        if same:
            ctx.say("exists", f"scheduled task {name}")
            return
    tag = "updated" if have.rc == 0 else "created"
    if not ctx.dry_run:
        fd, tmp = tempfile.mkstemp(prefix="runbook-task-", suffix=".xml")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(want.encode("utf-16"))  # BOM + UTF-16, as the XML declares
            ctx.must(["schtasks", "/create", "/xml", tmp, "/tn", name, "/f"])
        finally:
            os.unlink(tmp)
    every = f"every {WATCHDOG_MINUTES} min, one instance, no time limit" if kind == "server" else "hourly"
    ctx.say(tag, f"scheduled task {name} -> \"{ctx.pythonw}\" {kind}, {every}")


def _wsl_ok(ctx: Ctx) -> bool:
    return ctx.run(["wsl.exe", "bash", "-lc", "true"]).rc == 0


def run_wsl(ctx: Ctx, script: str) -> int:
    """Run a bash script in WSL; the exit code is the answer.

    Never pipe strings to wsl.exe: the Windows side may append CRLF and bash then
    sees a name ending in CR. The script goes to an LF-only temp file (UTF-8, no BOM)
    that bash runs by its /mnt path.
    """
    fd, tmp = tempfile.mkstemp(prefix="runbook-wsl-", suffix=".sh")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write((script.replace("\r", "").rstrip("\n") + "\n").encode("utf-8"))
        return ctx.run(["wsl.exe", "bash", "-l", to_wsl_path(tmp)]).rc
    finally:
        os.unlink(tmp)


_WSL_IGNORE = (
    'f=$(git config --global core.excludesFile 2>/dev/null)\n'
    '[ -n "$f" ] || f="${XDG_CONFIG_HOME:-$HOME/.config}/git/ignore"\n'
    'case "$f" in "~/"*) f="$HOME/${f#\\~/}";; esac\n'
)


def step_wsl(ctx: Ctx) -> None:
    if not _wsl_ok(ctx):
        ctx.say("skipped", "wsl (not available): ~/.local/bin/runbook shim and git ignore")
        return
    # The data home as WSL names it: a `~` or relative `home` in config.json would
    # otherwise mean another folder inside WSL than on the Windows side.
    shim = posix_shim("python3", to_wsl_path(str(ctx.code)), to_wsl_path(str(ctx.data)))
    heredoc = f"<<'RUNBOOK_SHIM'\n{shim}RUNBOOK_SHIM"
    check = (f'want=$(mktemp)\ncat > "$want" {heredoc}\n'
             'cmp -s "$want" ~/.local/bin/runbook && [ -x ~/.local/bin/runbook ]; rc=$?; rm -f "$want"; exit $rc')
    if run_wsl(ctx, check) == 0:
        ctx.say("exists", "WSL shim ~/.local/bin/runbook")
    else:
        existed = run_wsl(ctx, "test -e ~/.local/bin/runbook") == 0
        if not ctx.dry_run:
            # set -e: a failed step stops before mv, so a working shim is never replaced
            # by a partial one. A mktemp name per run, so two installers never share a
            # temp file; the trap removes it either way.
            s = ("set -e\nmkdir -p ~/.local/bin\ntmp=$(mktemp ~/.local/bin/.runbook.XXXXXX)\n"
                 "trap 'rm -f \"$tmp\"' EXIT\n"
                 f'cat > "$tmp" {heredoc}\nchmod 755 "$tmp"\nmv -f "$tmp" ~/.local/bin/runbook')
            if run_wsl(ctx, s) != 0:
                raise InstallError("failed to write WSL ~/.local/bin/runbook")
        ctx.say("updated" if existed else "created", "WSL shim ~/.local/bin/runbook")
    if run_wsl(ctx, 'case ":$PATH:" in *":$HOME/.local/bin:"*) exit 0;; esac; exit 1') != 0:
        ctx.out("WARNING: ~/.local/bin is not on the WSL login-shell PATH; add it in ~/.profile (PATH not modified).")
    if run_wsl(ctx, _WSL_IGNORE + f'grep -qxF {sh_quote(IGNORE_LINE)} "$f" 2>/dev/null') == 0:
        ctx.say("exists", f"git ignore line {IGNORE_LINE} in WSL global excludes file")
        return
    if not ctx.dry_run:
        s = (_WSL_IGNORE + 'set -e\nmkdir -p "$(dirname "$f")"\ntouch "$f"\n'
             'if [ -n "$(tail -c1 "$f")" ]; then echo >> "$f"; fi\n'
             f'echo {sh_quote(IGNORE_LINE)} >> "$f"')
        if run_wsl(ctx, s) != 0:
            raise InstallError("failed to update the WSL git ignore file")
    ctx.say("created", f"git ignore line {IGNORE_LINE} in WSL global excludes file")


def step_agent(ctx: Ctx, label: str, plist: dict) -> None:
    path = ctx.user / "Library" / "LaunchAgents" / f"{label}.plist"
    if not ctx.dry_run:
        (ctx.data / "logs").mkdir(parents=True, exist_ok=True)  # launchd does not create it
    tag = ensure_file(ctx, path, plistlib.dumps(plist), f"LaunchAgent {path}")
    domain = f"gui/{ctx.uid if ctx.uid is not None else os.getuid()}"
    if tag == "updated" and not ctx.dry_run:
        ctx.run(["launchctl", "bootout", f"{domain}/{label}"])  # reload with the new plist
    loaded = ctx.run(["launchctl", "print", f"{domain}/{label}"]).rc == 0
    if loaded and tag == "exists":
        return
    if not ctx.dry_run:
        ctx.must(["launchctl", "bootstrap", domain, str(path)])
    if tag == "exists":
        ctx.say("updated", f"loaded {label} into {domain}")


def step_systemd(ctx: Ctx) -> None:
    if ctx.run(["systemctl", "--user", "show-environment"]).rc != 0:
        ctx.say("skipped", "systemd user manager not available; add these lines with `crontab -e` (crontab not modified):")
        for line in crontab_lines(ctx.python, ctx.code.as_posix(), ctx.port):
            ctx.out(f"  {line}")
        return
    unit_dir = ctx.user / ".config" / "systemd" / "user"
    tags = {name: ensure_file(ctx, unit_dir / name, text.encode("utf-8"), f"systemd user unit {unit_dir / name}")
            for name, text in systemd_units(ctx.python, ctx.code.as_posix(), ctx.environ.get("PATH")).items()}
    changed = any(t != "exists" for t in tags.values())
    units = [SERVER_UNIT, PROCESSOR_TIMER]
    on = (ctx.run(["systemctl", "--user", "is-enabled", *units]).rc == 0
          and ctx.run(["systemctl", "--user", "is-active", *units]).rc == 0)
    if not changed and on:
        return
    if not ctx.dry_run:
        ctx.must(["systemctl", "--user", "daemon-reload"])
        ctx.must(["systemctl", "--user", "enable", "--now", *units])
        if tags[SERVER_UNIT] == "updated":
            ctx.must(["systemctl", "--user", "restart", SERVER_UNIT])
    if not changed:
        ctx.say("updated", f"enabled and started {' and '.join(units)}")


def _on_path(ctx: Ctx, d: Path) -> bool:
    sep = ";" if ctx.windows else ":"
    norm = (lambda s: s.rstrip("\\/").casefold()) if ctx.windows else (lambda s: s.rstrip("/"))
    want = norm(str(d))
    return any(norm(os.path.expanduser(p.strip())) == want for p in ctx.environ.get("PATH", "").split(sep) if p.strip())


def step_shim(ctx: Ctx) -> None:
    bin_dir = ctx.user / ".local" / "bin"
    if ctx.windows:
        path = bin_dir / "runbook.cmd"
        ensure_file(ctx, path, windows_shim(ctx.python, str(ctx.code)).encode("utf-8"), f"CLI shim {path}")
    else:
        path = bin_dir / "runbook"
        ensure_file(ctx, path, posix_shim(ctx.python, ctx.code.as_posix()).encode("utf-8"),
                    f"CLI shim {path}", mode=0o755)
    if not _on_path(ctx, bin_dir):
        ctx.out(f"WARNING: {bin_dir} is not on your PATH; add it to run 'runbook' from any prompt (PATH not modified).")


def git_ignore_path(ctx: Ctx) -> Path:
    r = ctx.run(["git", "config", "--global", "--get", "core.excludesFile"])
    configured = r.out.strip() if r.rc == 0 else ""
    if configured:
        if configured == "~" or configured.startswith(("~/", "~\\")):
            return ctx.user / configured[2:]
        return Path(configured)
    xdg = ctx.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else ctx.user / ".config") / "git" / "ignore"


def step_git_ignore(ctx: Ctx) -> None:
    path = git_ignore_path(ctx)
    try:
        cur = path.read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        cur = None
    what = f"git ignore line {IGNORE_LINE} in {path}"
    if cur is not None and IGNORE_LINE in (ln.rstrip("\r") for ln in cur.split("\n")):
        ctx.say("exists", what)
        return
    if not ctx.dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if cur and not cur.endswith("\n") else ""
        with open(path, "a", encoding="utf-8", newline="") as f:
            f.write(f"{prefix}{IGNORE_LINE}\n")
    ctx.say("updated" if cur is not None else "created", what)


def print_hook(ctx: Ctx) -> None:
    settings = ctx.user / ".claude" / "settings.json"
    entry = hook_entry(ctx.python, str(ctx.code) if ctx.windows else ctx.code.as_posix(), ctx.windows)
    ctx.out("")
    ctx.out(f"Claude Code hook (not applied): merge this SessionStart entry into {settings}")
    try:
        if "queue_hook.py" in settings.read_text(encoding="utf-8"):
            ctx.out("  (that file already mentions queue_hook.py; check that its paths match)")
    except (OSError, UnicodeDecodeError):
        pass
    for line in json.dumps(entry, indent=2).splitlines():
        ctx.out(f"  {line}")


# --- install / uninstall -----------------------------------------------------


def install(ctx: Ctx) -> None:
    if ctx.dry_run:
        ctx.out("Dry run: printing actions only; nothing is changed.")
    if ctx.windows:
        if not ctx.pythonw:
            raise InstallError("pythonw.exe not found next to this Python or on PATH; install Python for Windows from python.org and re-run.")
        ctx.out(f"pythonw: {ctx.pythonw}")
    step_token(ctx)
    if ctx.windows:
        step_task(ctx, SERVER_TASK, "server")
        step_task(ctx, PROCESSOR_TASK, "processor")
        launcher = _startup_dir(ctx) / "runbook-server.cmd"
        ensure_file(ctx, launcher, startup_launcher().encode("utf-8"), f"Startup launcher {launcher}")
    elif ctx.platform == "darwin":
        for label, plist in launch_agents(ctx.python, ctx.code.as_posix(), ctx.data.as_posix(), ctx.environ.get("PATH")).items():
            step_agent(ctx, label, plist)
    else:
        step_systemd(ctx)
    step_shim(ctx)
    step_git_ignore(ctx)
    if ctx.wsl:
        if ctx.windows:
            step_wsl(ctx)
        else:
            ctx.say("skipped", "--wsl applies only on Windows")
    print_hook(ctx)
    c = ctx.counts
    note = " (dry run: nothing changed)" if ctx.dry_run else ""
    ctx.out("")
    ctx.out(f"Summary: {c.get('created', 0)} created, {c.get('updated', 0)} updated, "
            f"{c.get('exists', 0)} already present, {c.get('skipped', 0)} skipped{note}")
    for line in next_steps(ctx):
        ctx.out(line)


def next_steps(ctx: Ctx) -> list[str]:
    url = f"http://127.0.0.1:{ctx.port}/"
    if ctx.windows:
        return [
            f"Next step: start the service now (the task also starts it at login and every {WATCHDOG_MINUTES} minutes):",
            f'  schtasks /run /tn "{SERVER_TASK}"',
            "Never start server.py from a shell (Start-Process, start): it is closed with that shell's app.",
            f"Then open {url}",
        ]
    if ctx.platform == "darwin":
        return ["Next step: launchd starts the server at once and at every login; to restart it:",
                f"  launchctl kickstart -k gui/{ctx.uid if ctx.uid is not None else os.getuid()}/{SERVER_LABEL}",
                f"Then open {url}"]
    return ["Next step: systemd starts the server at once and at every login; to restart it:",
            f"  systemctl --user restart {SERVER_UNIT}",
            "(Without a systemd user manager, add the crontab lines above, then run the @reboot command once.)",
            f"Then open {url}"]


def uninstall(ctx: Ctx) -> None:
    if ctx.dry_run:
        ctx.out("Dry run: printing actions only; nothing is changed.")
    if ctx.windows:
        for name in (SERVER_TASK, PROCESSOR_TASK):
            if ctx.run(["schtasks", "/query", "/tn", name]).rc == 0:
                if not ctx.dry_run:
                    ctx.run(["schtasks", "/end", "/tn", name])  # stop a running copy first
                    ctx.must(["schtasks", "/delete", "/tn", name, "/f"])
                ctx.say("removed", f"scheduled task {name}")
            else:
                ctx.say("absent", f"scheduled task {name}")
        remove_file(ctx, _startup_dir(ctx) / "runbook-server.cmd", "Startup launcher")
        remove_file(ctx, ctx.user / ".local" / "bin" / "runbook.cmd", "CLI shim runbook.cmd")
        if ctx.wsl:
            if not _wsl_ok(ctx):
                ctx.say("skipped", "wsl (not available): ~/.local/bin/runbook shim")
            elif run_wsl(ctx, "test -e ~/.local/bin/runbook") == 0:
                if not ctx.dry_run and run_wsl(ctx, "rm -f ~/.local/bin/runbook") != 0:
                    raise InstallError("failed to remove WSL ~/.local/bin/runbook")
                ctx.say("removed", "WSL shim ~/.local/bin/runbook")
            else:
                ctx.say("absent", "WSL shim ~/.local/bin/runbook")
    elif ctx.platform == "darwin":
        domain = f"gui/{ctx.uid if ctx.uid is not None else os.getuid()}"
        for label in (SERVER_LABEL, PROCESSOR_LABEL):
            if not ctx.dry_run:
                ctx.run(["launchctl", "bootout", f"{domain}/{label}"])
            remove_file(ctx, ctx.user / "Library" / "LaunchAgents" / f"{label}.plist", f"LaunchAgent {label}")
        remove_file(ctx, ctx.user / ".local" / "bin" / "runbook", "CLI shim ~/.local/bin/runbook")
    else:
        unit_dir = ctx.user / ".config" / "systemd" / "user"
        if ctx.run(["systemctl", "--user", "show-environment"]).rc == 0 and not ctx.dry_run:
            ctx.run(["systemctl", "--user", "disable", "--now", SERVER_UNIT, PROCESSOR_TIMER])
        for name in (SERVER_UNIT, PROCESSOR_UNIT, PROCESSOR_TIMER):
            remove_file(ctx, unit_dir / name, f"systemd user unit {name}")
        if not ctx.dry_run and ctx.run(["systemctl", "--user", "show-environment"]).rc == 0:
            ctx.run(["systemctl", "--user", "daemon-reload"])
        remove_file(ctx, ctx.user / ".local" / "bin" / "runbook", "CLI shim ~/.local/bin/runbook")
        ctx.out("If you added the crontab lines instead, remove them with `crontab -e`.")
    ctx.say("kept", f"token file {ctx.data / '.token'} and the data in {ctx.data}")
    ctx.say("kept", f"git ignore line {IGNORE_LINE} (harmless; remove it by hand if you like)")
    ctx.out("Remove the SessionStart entry that runs queue_hook.py from ~/.claude/settings.json if you added it.")
    c = ctx.counts
    note = " (dry run: nothing changed)" if ctx.dry_run else ""
    ctx.out("")
    ctx.out(f"Summary: {c.get('removed', 0)} removed, {c.get('absent', 0)} not present, "
            f"{c.get('skipped', 0)} skipped{note}")


# --- entry point -------------------------------------------------------------


def find_pythonw() -> str | None:
    beside = Path(sys.executable).with_name("pythonw.exe")
    if beside.exists():
        return str(beside)
    return shutil.which("pythonw")


def _port(cfg: dict) -> int:
    try:
        return int(cfg.get("port", DEFAULT_PORT))
    except (TypeError, ValueError):
        return DEFAULT_PORT


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="install.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="print every action; change nothing")
    ap.add_argument("--wsl", action="store_true", help="on Windows, also install the WSL shim and git ignore line")
    ap.add_argument("--uninstall", action="store_true", help="remove what the installer creates (never the token or data)")
    args = ap.parse_args(argv)

    sys.path.insert(0, str(CODE))
    import rblib  # the code dir's library: where the data lives and its settings

    if os.environ.get("RUNBOOK_HOME"):
        # The services, the shim and the hook would not see a variable set in this shell,
        # and would use another data folder than the one set up here.
        print('error: RUNBOOK_HOME is set. Put "home" in config.json instead (the scheduled '
              "services, the shim and the hook read that file), unset RUNBOOK_HOME, and run "
              "the installer again.", file=sys.stderr)
        return 1
    data = rblib.home()
    ctx = Ctx(code=CODE, data=data, user=Path.home(), dry_run=args.dry_run, wsl=args.wsl,
              port=_port(rblib.config(data)),
              pythonw=find_pythonw() if sys.platform == "win32" else None)
    try:
        (uninstall if args.uninstall else install)(ctx)
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
