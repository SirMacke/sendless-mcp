# Changelog

All notable changes are listed here. The project follows
[Semantic Versioning](https://semver.org/).

## 1.8.1 - 2026-12-28

### Fixed

- `update_draft`'s Trash backup no longer joins the conversation. A
  byte-for-byte `UID COPY` kept the reply's Message-ID, In-Reply-To and
  References, and Mailspring threads by those headers across folders. Every
  revised reply therefore showed "One message in this thread is hidden because
  it was moved to trash or spam", the old text under "Show all messages", and
  one more message in the thread list's count. The broker now reads the whole
  old draft and `APPEND`s it to Trash with `\Seen`, without `\Draft`, under its
  own Message-ID (derived from the old draft, so a retry's second backup is
  the same message to a client), without In-Reply-To or References, and with
  the subject "Replaced draft: <subject>". Gmail also threads by subject. The
  other headers and the body are kept byte for byte. Replayed against the
  Mailspring sync engine's fake IMAP server
  ([tests/mailspring](tests/mailspring/README.md)): one sync pass after the
  revision is picked up, the conversation holds only the original messages and
  the new draft.
- Deleting a stale copy of the old draft that an open Mailspring composer
  saved back no longer deletes the Trash backup, which is now a separate
  message.
- Retrying an interrupted `update_draft` no longer saves a second backup. If a
  call fails after the revision is saved but before the old version is removed
  (a dropped connection or a failed `UID EXPUNGE`), both versions stay in
  Drafts, as in 1.8.0. The retry now finds the first call's backup in Trash by
  its Message-ID and exact bytes and reuses it.
- A revision or backup that the server stored without an `APPENDUID` response
  is found by its Message-ID and checked by content, instead of failing with
  both versions left in Drafts. The Message-ID must match exactly (IMAP
  `SEARCH` also matches it inside another header), a backup is read with its
  flags and skipped if another client marked it `\Deleted`, and the read is
  bounded by the backup's own size, which for a 30 MiB draft is a little over
  30 MiB.
- Just before the old draft is removed, `update_draft` checks that its backup
  is still in Trash and not `\Deleted`; otherwise both versions stay in Drafts
  and a retry saves a new backup. It then checks that the revision is still in
  Drafts and not `\Deleted`; otherwise the old draft stays too. IMAP has no
  transaction across folders, so a backup or revision deleted by another
  client in the last few commands of a call is not caught.
- A backup confirmed by `APPENDUID` is not expected to keep the size of the
  bytes sent, since some servers add a header on `APPEND`.
- FETCH data is read only from the response that carries the requested UID.
  An unsolicited FETCH response for another message (RFC 3501 7.4.2), such as
  its `\Deleted` flag, no longer makes a valid backup look deleted.
- A Message-ID with a comment or folding around it, such as
  `<id@example.org> (saved by client)`, is recognised, so a retry reuses such
  a revision instead of saving another draft with the same Message-ID.
- A backup of a draft without a Date header gets the old draft's INTERNALDATE
  as its Date, so every retry's backup is the same message to Mailspring,
  whose message id hashes the Date.
- A subject in raw 8-bit bytes that are not UTF-8 is read as Latin-1 in the
  backup's subject instead of turning into replacement characters.
- On Python 3.14, `update_draft`, `set_read` and `set_junk` failed: its
  imaplib wraps `STORE` flags with string operations, and the broker passed
  them as bytes. `update_draft` then always reported that the previous version
  was not removed, leaving both versions in Drafts.

### Changed

- `update_draft` never uses `COPY`, selects Trash only read-only (to look for
  an earlier call's backup), and the 1.7.1 `note`
  about a Trash copy that could not be unmarked as a draft is gone. If the
  backup cannot be saved, the call fails before Drafts is changed, as before.
- A draft larger than 30 MiB (the size the broker reads back; exactly 30 MiB
  still works) can no longer be revised, even when its files are replaced or a format is given, because
  its backup needs the whole message.
- Mailspring may show the old draft for one more sync pass (about two
  minutes): its local copy now has no copy left on the server, and Mailspring
  removes such messages on the next pass instead of moving them to Trash.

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
