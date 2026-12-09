# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-09

- Browser steps show only the link to open, with what to do on that page as plain text below it, never in a copy box.
- `runbook add` and `reopen` refuse an unknown step shell, and a browser step whose command is not a bare URL.

## [0.1.0] - 2026-12-05

- First public-ready release: config-driven, cross-platform runbook with a safe-by-default processor.
- `install.py` sets up the service and hourly processor on Windows, macOS and Linux.
