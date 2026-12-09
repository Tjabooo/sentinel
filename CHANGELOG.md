# Changelog

All notable changes to this project are listed here ([Keep a Changelog](https://keepachangelog.com), [SemVer](https://semver.org)).

## [Unreleased]

- Crash signatures ignore version numbers in library names, so a Mesa or GLib update does not
  turn a known crash into a new one. Signature ids from 0.1.0 change: delete
  `~/.local/state/sentinel/state.json` once and let the next run rebuild the baseline.
- The digest leaves out events that were acked after they happened.
- CI also runs on Python 3.11.

## [0.1.0] - 2026-12-09

- First release.
