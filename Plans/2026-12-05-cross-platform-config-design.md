# Cross-platform, config-driven runbook: design

2026-12-05. The code came from a private, single-machine tool: paths, the
user's name and the processor's powers were written into the source, and the
installer was Windows-only PowerShell. This design makes every machine-specific
value a setting, keeps live data out of the code checkout, and installs on
Windows, macOS and Linux.

## Home: where the data lives

`rblib.home()` resolves, first match wins:

1. `RUNBOOK_HOME` environment variable.
2. `"home"` in `<code dir>/config.json`.
3. The code directory itself.

The home holds `runbook.json`, its locks, `.token`, `logs/`, an optional second
`config.json`, and an optional `processor-prompt.local.md`. If the home is a git
repository with an upstream, the processor commits `runbook.json` after each run
and pushes, as before: that gives an audit trail and an off-disk backup. In the
code checkout all of these files are gitignored.

A path in config may be written for another OS: `D:/x` read under WSL becomes
`/mnt/d/x` (`rblib.native_path`), so one config serves Windows and WSL.

## Settings

`config.json` in the code dir is read first, then `config.json` in the home,
whose keys win. `config.example.json` documents every key:

| Key | Default | Used by |
|---|---|---|
| `home` | code dir | everything (code-dir config only) |
| `owner` | `"the owner"` | processor prompt, hook text |
| `port` | `8765` | server |
| `code_roots` | `[]` | inbox sweep, "Open in IDE", processor `--add-dir` |
| `excluded_repos` | `[]` | CLI, sweep |
| `model`, `effort`, `daily_cap` | `opus`, `medium`, `30` | processor |
| `claude` | `claude` on PATH | processor |
| `allowed_tools` | built-in safe list | processor (replaces the list) |
| `extra_allowed_tools` | `[]` | processor (appended to the list) |
| `commit_trailers` | `[]` | processor's state commit |
| `agent_rules` | `""` | hook text: a pointer to the user's own rules for handed-off items |
| `ide_launchers` | JetBrains command names on PATH | "Open in IDE" |

The built-in tool list is generic: Read/Edit/Write/Glob/Grep, the runbook CLI,
`git -C`, `gh`. Anything else (a lander script, a cloud CLI) is a user's
`extra_allowed_tools` entry, and the matching instructions go in
`processor-prompt.local.md`, which is appended to the shipped prompt.

## Processor prompt

`processor-prompt.md` is a template with `{owner}`, `{runbook}` (the exact CLI
command the processor may run), `{code_roots}` and `{python}`. The procedure
stays generic; house rules (how to land a PR, which cloud checks are allowed)
are the local file's job.

## Names in state

`leland_rev` becomes `owner_rev`; `rblib.load` renames it on read, so an
existing `runbook.json` keeps working. Hash values are unchanged.

## Installer

`install.py` (stdlib, idempotent, `--dry-run`, prints `exists:` / `created:` /
`updated:` / `skipped:` per step, never elevates, never prints the token):

- token in the home;
- service and hourly processor:
  - Windows: two Task Scheduler tasks from XML (`Runbook\Server` repeating every
    5 minutes with one instance, so it is its own watchdog; `Runbook\Processor`
    hourly), plus a Startup-folder launcher that runs the server task at login;
  - macOS: two LaunchAgents (`KeepAlive` server, `StartInterval` processor);
  - Linux: systemd user units (server with `Restart=always`, processor timer);
    without a user systemd it prints crontab lines instead of editing crontab;
- CLI shim `runbook` in `~/.local/bin` (`runbook.cmd` on Windows; with
  `--wsl`, also a WSL shim); warns when the folder is not on PATH, never edits PATH;
- `.runbook/` in the global git ignore;
- prints the Claude Code SessionStart hook entry instead of editing settings.

`install.ps1` is removed; `python install.py` is the one entry point.
