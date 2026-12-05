# AGENTS.md

Guide for AI coding agents working in this repository.

## Project

`runbook`: a local, stdlib-only Python tool that tracks the actions waiting on a
human (commands to run, decisions to make, notes to an agent) and shows them on a
page served from 127.0.0.1. Agents add items with the `runbook` CLI; a processor
runs Claude Code headless to verify what the human finished. Runs on Windows,
macOS and Linux.

- Code is public-ready: never commit a personal path, user name, host name,
  runbook data, token or log. Machine settings live in gitignored files
  (`config.json`, `processor-prompt.local.md`); commit only the `*.example` copies.
- Tests: `python -m unittest discover -s tests` (stdlib only, no network).
- Automated reviewers on this repo, in addition to the review council: CodeRabbit.

## Security rules

- How the setup works, and why: `docs/security-setup.md`. Read it before changing `Scripts/githooks/`, `.github/`, `.npmrc`, `.coderabbit.yaml` or `.greptile/config.json`.
- Applying the setup to another repository, repository settings, when a PR may merge, and how to handle each kind of finding: `docs/agent-guide.md`.
- Never commit secrets. Keep them in a gitignored `.env` file and commit an `.env.example` with placeholders.
- Never use `--no-verify` (on `git commit`, `git merge` or `git am`): it skips the secret scan.
- Never set `GITLEAKS_DEGRADED_OK=1` without telling the human why.
- Never add a suppression (`.gitleaksignore` entry, `gitleaks:allow` comment, osv-scanner ignore, `.snyk` ignore) to make a check pass. Report the finding instead.
- Never use the `pull_request_target` trigger. Pin every action to a full commit SHA.
- When a vulnerability with a fixed version is reported, apply the lowest version that fixes it, even if that version is newer than the 7-day package-age floor.

## Checks

- Hook changes: `sh Scripts/githooks/test-pre-commit.sh`, then `shellcheck -s sh -x --severity=warning` on the changed scripts.
- The hooks must stay POSIX `sh`, and work on Linux, WSL and Git Bash.
