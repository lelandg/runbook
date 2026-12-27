# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.2] - 2026-12-27

- When Submit cannot start the check, the page now says your answers are saved and what to do, instead of "Not saved: internal".

## [0.2.1] - 2026-12-23

- The setup guide now shows Greptile's current plans and prices, and no longer suggests its retired free Starter plan.

AI-Model: claude-opus-5-6

## [0.2.0] - 2026-12-09

- The "To undo it" section shows undo instructions as text instead of in a copy box. Commands in `backticks` still copy with one click.
- New `runbook add --rollback-step "shell|cmd|expect"`: each undo command gets its own box with a Copy button, under the same rules as `--step`. The inbox checks `rollback_steps` the same way.

## [0.1.1] - 2026-12-09

- Browser steps show only the link to open, with what to do on that page as plain text below it, never in a copy box.
- `runbook add` and `reopen` refuse an unknown step shell, and a browser step whose command is not a bare URL.

## [0.1.0] - 2026-12-05

- First public-ready release: config-driven, cross-platform runbook with a safe-by-default processor.
- `install.py` sets up the service and hourly processor on Windows, macOS and Linux.
