# Changelog

All notable changes are listed here. The project follows
[Semantic Versioning](https://semver.org/).

## Unreleased

### Docs

- Shorter README: pitch, why, how it works, quick start and a compact tool
  table. The details moved into `docs/` (unchanged, except
  `configuration.md`, which adds a config reference): `threat-model.md`,
  `comparison.md`, `configuration.md` (config reference, MCP client setup,
  systemd units), `security.md` (limits and security notes), `tools.md` and
  `development.md`.

## 1.6.0 - 2026-12-02

First public release. The version continues the numbering of the private
deployment this project was extracted from.

### Tools

- `list_inbox`, `read_message`, `search_sent` and `search_drafts` read the
  Inbox, Sent and Drafts without changing anything.
- `save_draft` appends one unsent plain-text draft. It deduplicates retries by
  a content-derived Message-ID and can thread a reply to an Inbox message.
- `update_draft` revises a draft. The old version is copied to Trash and the
  copy confirmed (`COPYUID`). The revision is appended and read back
  (`APPENDUID`). Only then is the old version removed, with `UID EXPUNGE` on its
  UID.
- `set_read` and `set_junk` change only `\Seen` and `$Junk`, in place.
- Draft attachments come from a private 0700 outbox only. The client sends their
  bytes to the broker, never their paths.
- Optional per-mailbox `reply_aliases` let a reply use a different From
  address, under strict rules about the original message.

### Configuration

- One TOML file configures mailboxes, IMAP host, port and login, socket paths,
  reply aliases, the outbox and the Message-ID prefix. The values were
  previously hard-coded.
- The broker refuses a config file, or any folder above it, that a non-root
  user can write.
- Unknown keys are refused, including any attempt to put a password in the
  file.
- `sendless-mcp [--config PATH] [MAILBOX] [broker]` replaces the script. `--check`
  validates the setup.
- Example systemd template units: `sendless-mcp@.socket` and
  `sendless-mcp@.service`. The service is sandboxed to an exposure score of 1.1
  with `systemd-analyze security`. A CI job installs both units and runs a call
  through them over TLS.

### Hardening

- The broker opens its config through a chain of folders from `/`, using
  `openat` with `O_NOFOLLOW`, and checks each opened folder. A folder cannot be
  swapped between its check and its use.
- Before connecting, the client checks that the broker socket and every folder
  above it are owned by root and not writable by others.
- The broker enforces an overall deadline: 30 seconds to receive a request and
  10 seconds to send the reply. Before, there was only a 3-second timeout per
  read, so a client trickling bytes could hold the broker.

### Changed from the private deployment

- Inbox references always carry the mailbox key (`<key>:<validity>:<uid>`).
  Previously one mailbox accepted bare `<validity>:<uid>` references.
- Inbox listings return the same extended headers for every mailbox:
  `Delivered-To`, `In-Reply-To` and `References`, with byte-bounded truncation.
- IMAP errors name "the IMAP server" rather than a specific provider.
