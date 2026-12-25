# Changelog

All notable changes are listed here. The project follows
[Semantic Versioning](https://semver.org/).

## Unreleased

### Changed

- `update_draft` refuses a draft that has Cc, Bcc, Reply-To or more than one To
  recipient, before any change on the server. Before, the revision dropped them
  without a note. The error tells the agent to ask the owner.
- When a call fails with the generic connection error, the broker writes one line
  to the system log with the kind of failure, such as a refused login or an
  untrusted certificate. It never holds the server's reply, mail content or the
  password. See [Troubleshooting](docs/configuration.md#troubleshooting).
- `--check` also prints the login name. In `examples/config.toml`, `username` is
  now commented out: left as it was, it logged in as the example address.

### Fixed

- `update_draft` no longer drops an attachment because it has a Content-ID,
  which some mail clients give to every file. Only images inside the draft's HTML
  text are left out, and the result now says so and names them in `left_out`. An
  unnamed text attachment, and a draft that is a single file without text, now
  also keep their file.
- Drafts with large attachments no longer fail on ordinary upload speeds. The
  8-second socket timeout covered the whole upload. Now all IMAP work of a call
  together gets 160 seconds, which ends before the client gives up.
- `save_draft` no longer answers `already_saved` for a draft that is marked
  deleted (it saves a new one) or whose content or recipients were edited since
  (it returns an error with the draft's reference).
- A connection lost at the end of a call no longer hides the result or the
  error. If it was lost while `update_draft` removed the old version, retrying
  the same update now finishes the removal instead of being refused. If it was
  lost earlier, once the upload had started, the error says that both versions
  may be in Drafts and that the same call can be repeated.
- `list_inbox` no longer fails on an Inbox with more than about 140,000 messages.
- A malformed recipient such as `bob@`, or a line break character such as U+2028
  in the subject, now gets an error that names the field instead of the generic
  connection error.
- A request that is too long, or not valid JSON, no longer ends the MCP client
  and with it all mail tools. A too long call gets an error that says so.

## 1.8.0 - 2026-12-18

### Added

- Per-mailbox `from_aliases`: From addresses that any draft may use, new or a
  reply, through `from_address` on `save_draft` and `update_draft`. Before, an
  alias could be used only as a `reply_aliases` reply to mail addressed to it,
  so a new message from a shared address such as a tenders alias had to be
  saved from the mailbox address and changed by hand before sending.
- `update_draft` can change From between the mailbox address and its
  `from_aliases` when `from_address` names the new one. Leaving it out still
  keeps From, so an alias draft is never moved back silently.

### Changed

- When a mailbox has aliases, the `from_address` enum also lists the mailbox
  address, and an invalid `from_address` is refused with the valid addresses.
- `reply_aliases` keep their rules. An address can be in one list, not both.

## 1.7.1 - 2026-12-17

### Fixed

- `update_draft` no longer leaves stale drafts in mail clients
  ([#3](https://github.com/SirMacke/sendless-mcp/issues/3)). `UID COPY` keeps
  flags, so each Trash backup was still an unread `\Draft` with the reply's
  `In-Reply-To` and `References`. Mailspring threads Trash copies into the
  conversation and lists every `\Draft` message as a draft, so one draft
  revised twice showed as three. The broker now selects Trash, checks its
  UIDVALIDITY against `COPYUID` and the copy's size against the draft's,
  removes `\Draft` from that one UID and reads the flags back, then sets
  `\Seen`, all before saving the revision. If the server does not allow it,
  the revision still goes ahead as in 1.7.0 and the result carries a `note`.
- The backup is otherwise unchanged and still in Trash. Mailspring hides it in
  the open conversation but still counts it in the thread list's message
  count.

## 1.7.0 - 2026-12-17

### Added

- Opt-in `"format": "links"` on `save_draft` and `update_draft`, for every
  mailbox. The draft becomes a `multipart/alternative` with a `text/plain` and
  a `text/html` part built from the same body, so mail clients open it in
  their rich-text editor. `[Title](https://...)` becomes a clickable link
  (`Title (url)` in the plain part). All other text is escaped; there is no
  raw HTML. Each line is one `<div>`, so line breaks stay compact and empty
  lines are kept. URLs must be `http`/`https` to a host name, without
  credentials, spaces, quotes or parentheses; malformed or unsafe links are
  refused before login. At most 50 links. See [Links](docs/tools.md#links).
- Links drafts use content-derived MIME boundaries, so their Message-IDs are
  repeatable and retries return `already_saved` or `unchanged`. With
  attachments the layout is `multipart/mixed` with the alternative first.
  `update_draft` verifies both text parts and every file after saving.

### Changed

- `update_draft` refuses to revise a draft with an HTML body (a links draft,
  or one a mail client saved from its rich-text editor) unless `format` is
  given: `"links"` rebuilds it, `"plain"` drops the formatting. Before, such
  a revision silently became plain text. Plain drafts are unaffected.
- Plain drafts are unchanged: `format` omitted or `"plain"` writes the same
  bytes and Message-ID as 1.6.0.
- Deploy the client and broker together. A 1.6.0 broker refuses calls that
  pass `format` ("Unexpected or missing mail arguments").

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
