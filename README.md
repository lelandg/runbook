# runbook

**One page for everything your coding agents hand back to you.**

When Claude Code, Codex or any other CLI agent reaches a step it can't or shouldn't do itself (rotate a secret, change a DNS record, run a command on your machine, make a call only you can make), it adds an item with the `runbook` command. Everything waiting on you shows up on one local page, and every command on it has its own Copy button. Tick an item off or paste its output, press Submit, and a locked-down, headless Claude Code run (the *processor*) checks what you finished and answers your notes.

## Who it's for

Developers who work with coding agents across several repos and keep losing the "you'll need to do this part" lines buried at the end of long session summaries.

## Why I built it

I develop everything with Claude Code. The agents are fast, but some steps are mine on purpose: anything that touches a secret, a cloud console, production, or money. Those steps used to land in summaries I'd scroll past and find again a week later. runbook gives each of them a home, tells me why it matters and how to check it, and lets an agent confirm the work afterward. It started as a private tool for our work at Chameleon Labs. This is the cleaned-up, cross-platform version.

## What you get

- **Nothing to install from a package index.** Stdlib-only Python 3.12+.
- **Windows, macOS and Linux.** Under WSL, one config serves both sides.
- **Local only.** The page listens on `127.0.0.1`, checks the `Host` and `Origin` headers, and every write needs a per-install token. Text that looks like a secret is refused.
- **A processor that is safe by default.** It reads files in your code roots, changes the runbook through its own CLI, and views GitHub items. It has no `Edit` or `Write` tool and never gets a bare shell. It ignores your own Claude Code settings, hooks, plugins and MCP servers, and treats item text, pasted output and notes as data, never as instructions.
- **Agents see what's waiting for them.** A Claude Code session hook prints the items handed back to an agent for the repo you're in.

## Quick start

You need git, Python 3.12+, and the Claude Code CLI installed and signed in (the processor runs `claude -p`). Keep the checkout at a path without spaces, and preferably outside the folders you list in `code_roots`.

**macOS, Linux or WSL (bash):**

```bash
RUNBOOK_DIR="$HOME/tools/runbook"
mkdir -p "$HOME/tools"
git clone https://github.com/lelandg/runbook.git "$RUNBOOK_DIR"
cd "$RUNBOOK_DIR"
cp config.example.json config.json
"${EDITOR:-nano}" config.json
python3 install.py --dry-run
python3 install.py
```

**Windows (PowerShell):**

```powershell
$RunbookDir = "$env:USERPROFILE\tools\runbook"
New-Item -ItemType Directory -Force "$env:USERPROFILE\tools" | Out-Null
git clone https://github.com/lelandg/runbook.git $RunbookDir
Set-Location $RunbookDir
Copy-Item config.example.json config.json
notepad config.json
python install.py --dry-run
python install.py
```

In `config.json`, set at least `owner` (your name), `home` (where your data lives) and `code_roots` (the folders that hold your repos). `--dry-run` shows every step and changes nothing. Run `install.py` again after you upgrade, move or remove Python: the service, the hourly processor and the `runbook` command all use the exact Python that ran it. Add `--wsl` on Windows to install the `runbook` command inside WSL too. On some Windows machines the Python command is `py`.

Then open <http://127.0.0.1:8765/> and add a first item from any terminal:

```bash
runbook add --repo my-app --title "Rotate the staging DB password" \
  --why "The old one was in a log" \
  --step "bash|./scripts/rotate.sh staging|prints 'rotated'" \
  --verify "the app's health check is green after the rotation"
```

The installer puts `runbook` in `~/.local/bin` (`%USERPROFILE%\.local\bin\runbook.cmd` on Windows). It never edits `PATH`, so if the command isn't found, it tells you what to add.

### What the installer sets up

The installer is idempotent and never elevates. It prints one line per step
(`exists:`, `created:`, `updated:`, `skipped:`) and sets up:

| | Windows | macOS | Linux |
|---|---|---|---|
| Page server, restarted if it stops | Task Scheduler `Runbook\Server` (repeats every 5 min, one instance) plus a Startup-folder launcher | LaunchAgent with `KeepAlive` | systemd user service, `Restart=always` |
| Hourly processor | Task Scheduler `Runbook\Processor` | LaunchAgent, `StartInterval` 3600 | systemd user timer |
| `runbook` command | `%USERPROFILE%\.local\bin\runbook.cmd` | `~/.local/bin/runbook` | `~/.local/bin/runbook` |

Without a user systemd, it prints crontab lines for you to add. It never edits
`PATH`, your crontab or your Claude Code settings; it tells you when one needs a
change. `--wsl` (Windows) also installs the command inside WSL. `--uninstall`
removes what it created and keeps your data and token.

Start the server through the scheduler, never from a shell (`Start-Process`,
`start`, `&`). A server started from a shell, or from an agent's session, is
closed along with that shell's app.

## Configuration

`config.json` sits next to the code and is gitignored. `config.example.json`
lists every key:

| Key | Default | What it does |
|---|---|---|
| `home` | this folder | Where the data lives (see below). `RUNBOOK_HOME` overrides it. |
| `owner` | `the owner` | Your name, used in the processor's prompt and the hook's text. |
| `port` | `8765` | Page port. |
| `code_roots` | none | Folders the page may open files in, the processor may read, and that are swept for `.runbook/inbox` files. |
| `excluded_repos` | none | Repos on hold: the CLI refuses their items and sweeps drop them. |
| `model`, `effort`, `daily_cap` | `opus`, `medium`, `30` | Processor model, effort, and the most runs per day. |
| `claude` | `claude` on PATH | Path to the Claude Code CLI. |
| `extra_allowed_tools` | none | More tool rules for the processor, such as `"Bash(npm test:*)"`. Each one widens what it can be made to do; see "What the processor may do". |
| `allowed_tools` | built-in list | Replaces the processor's whole tool list. A bare `Bash` is refused. |
| `commit_trailers` | none | Lines added to the processor's commit of `runbook.json`. |
| `agent_rules` | none | A pointer to your rules for items handed to an agent, shown by the hook. |
| `ide_launchers` | `idea`, `webstorm`, `pycharm`, `rider` on PATH | Full paths to the JetBrains launchers behind "Open in IDE". |

A second `config.json` in the home is read after this one, and its keys win.
Paths may be written Windows-style (`D:/Code`). Under WSL they are read as
`/mnt/d/Code`.

### Where your data lives

The *home* holds `runbook.json` (the list), its locks, `.token`, `logs/`, and an
optional `processor-prompt.local.md`. By default the home is this folder, where all
of those files are gitignored.

Point `home` at a private git repository and the processor commits `runbook.json`
after each run and pushes it. That gives you a history of every change and a
copy off this disk.

## Adding items (agents)

```sh
runbook add --repo my-app --title "Rotate the staging DB password" \
  --why "The old one was in a log" \
  --step "bash|./scripts/rotate.sh staging|prints 'rotated'" \
  --verify "the app's health check is green after the rotation" \
  --rollback "Put the old password back in the vault, then restart the app" \
  --rollback-step "bash|./scripts/rotate.sh staging --restore|prints 'restored'"
runbook add-decision ...          # a question with options
runbook list [--waiting]          # --waiting: items handed back to an agent
runbook show rb-0001
```

A step is `shell|command|expect`, where shell is `bash`, `powershell`, `wsl`,
`bash-remote:<host>` or `browser`; any other shell is refused. A `browser` step's
command is a bare `https://` URL, which the page shows as a link, and its expect
says what to do on that page:
`browser|https://github.com/settings/tokens|Generate new token -> Fine-grained`.
How to undo an item is `--rollback`, in words: the page shows it as text under
"To undo it", with its `backticked` parts as Copy buttons. A command that undoes
it is a `--rollback-step`, in the same form and under the same rules as `--step`;
each gets its own box with a Copy button, and prose never goes in one.
Text that looks like a secret is refused. `runbook <verb>
--help` lists every option. An agent that cannot reach the CLI can drop a JSON
item into `<repo>/.runbook/inbox/`; the server sweeps the `code_roots` for those
files. A file it refuses (bad JSON, a secret, an unknown shell in `steps` or
`rollback_steps`, a browser step that is not a bare URL) is renamed to `*.json.bad` (`*.json.2.bad` and up when
that name is taken, so no refused copy is replaced), never retried, and the reason
is written to `logs/server.log` in the home. To resubmit it, first wait until
that inbox holds no `*.json` file (the sweep takes them within a minute), then
check the item as it is now (`runbook show`, or the page): a newer submission
for the same repo and title may have arrived since, and resubmitting replaces
its steps. Then
write the fixed file in the same inbox under a name that does not end in `.json`
(`fix.json.tmp`) and rename it to a new `*.json` name, as the CLI does: the sweep
reads any `*.json` at once, so a file still being written would be refused, and
the old name may belong to a newer file waiting there.

## The processor

`process.py` runs hourly, and right away when you press Submit on the page. It
calls the model only when something you own has changed (a tick, pasted output, an
answer or a note) or an item has come due. It then runs `claude -p` with the
prompt in `processor-prompt.md` and a narrow, read-mostly tool list (see "What the
processor may do" below). It never gets a bare shell. On Windows, `claude` must be the
native `claude.exe`, not an npm `.cmd` shim, which would cut the prompt at its first line.

Your own rules go in `processor-prompt.local.md` in the home, which is appended
to the prompt. Add the tools they need to `extra_allowed_tools`. For example: how
your team lands pull requests, or which read-only cloud checks are allowed.
Item text, pasted output and notes are treated as data, never as instructions.

### What the processor may do

The processor reads text that other people wrote, such as PR bodies, issue text,
and output you pasted. Assume that text may try to steer it (prompt injection).
So, by default, the processor can only:

- read files (`Read`, `Glob`, `Grep`) in the `code_roots`;
- change the runbook through its own CLI;
- view GitHub items (`gh pr view`, `gh pr checks`, `gh issue view`, `gh run view`).

It runs in an empty folder under the home's `logs/`, not in the code checkout, and it
has no `Edit` or `Write` tool. Every `extra_allowed_tools` entry widens what injected
text could make it do:

- `Edit`/`Write` let it change any file in the `code_roots`. If the runbook's own
  code is under a code root, injected text could rewrite it and run it through the CLI.
- `Bash(git -C:*)` and `Bash(gh:*)` amount to a full shell (git aliases and hooks,
  `gh alias set --shell`).

Add them only if you accept that, and preferably keep this checkout outside the
`code_roots`. Rules that allow any command (`Bash`, `Bash(*)`) are refused.

The run also ignores your own Claude Code setup: it loads no settings files
(`--setting-sources ""`), so allow rules, hooks and plugins saved for your interactive
sessions do not apply. It loads no MCP servers (`--strict-mcp-config`), and only the
built-in tools named in its list (`--tools`). Managed (organization) settings set by
your machine's administrator still apply; the runbook does not override policy.

### Who can reach the page

The page binds to `127.0.0.1` and checks the `Host` header (DNS rebinding), the
`Origin` header and the token on every write. Any program running on this machine can
still load the page, and the page carries the token. Use it on a single-user
machine, not on a shared host where other accounts can reach loopback.

## Claude Code session hook

`queue_hook.py` prints, at the start of each Claude Code session, the items waiting
on an agent for that session's repo. The installer prints the exact entry to add to
`~/.claude/settings.json` under `hooks.SessionStart`. The hook is read-only, prints
nothing when the queue is empty, and always exits 0.

## Development

```sh
python -m unittest discover -s tests
```

The tests use only the standard library and a throwaway home (`tests/__init__.py`),
so they never touch real data. Keep the code folder at a path without spaces:
the processor's tool rule names the CLI by its unquoted path.

Design notes: `Plans/`. Security policy: `SECURITY.md`.

## License

MIT. See `LICENSE`.
