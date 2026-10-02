# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (pre-1.0: minor versions may break things).

## [Unreleased]

### Changed

- Renamed the project from *autocomms* to **Automailic**: the Python package, the CLI, the
  `AUTOMAILIC_*` environment variables, the `~/.automailic` workspace and the Claude Code plugin
  (`automailic@automailic-local`).

### Compatibility

- `AUTOCOMMS_*` environment variables are still honoured.
- Existing `~/.autocomms` workspaces, `autocomms.db` databases, the `autocomms.secret-root`
  keychain entry, the previously trusted local CA, and `autocomms-backup` archives are used in
  place. Nothing is moved or rewritten.
- `autocomms` remains as a deprecated CLI alias until 0.2.

## [0.1.0]

First public release.
