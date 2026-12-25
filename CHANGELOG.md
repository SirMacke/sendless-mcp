# Changelog

All notable changes are listed here. The project follows
[Semantic Versioning](https://semver.org/).

## Unreleased

### Fixed

- One malformed message no longer stops `list_inbox`, `search_sent`,
  `search_drafts` or `read_message`. Python's email package raises on some
  headers, for example `From: "`, and the whole page failed with it. Such a
  header is now shown as it was sent, with control characters removed.
- A long header can no longer hold the broker for seconds or minutes. Headers
  are cut to 1,200 characters before they are parsed instead of after, and are
  listed in `truncated_headers` as before. Comments in a long address header are
  removed first, so that a cut inside one cannot show another domain.
- Deeply nested parts can no longer hold the broker for many seconds. Parts
  more than 20 levels deep are not opened, and `truncated` is `true` if that
  leaves text out.
- `read_message` also survives broken MIME headers and invalid charsets. If the
  structure of a message cannot be read, it returns the headers with an empty
  body and `truncated: true`.
- Header values no longer carry bidirectional controls, zero-width characters
  or hidden tags, which can make a sender look like someone else. The
  zero-width joiners that Arabic, Persian and Indic spelling needs are kept.
- `read_message` returns the text it used to leave out while reporting
  `truncated: false`: text after an attachment, an HTML body followed by a
  plain-text footer, and the HTML version when the plain one is blank. Text
  parts are joined with an empty line, and `content_type` is `text/html` if any
  of them is HTML. Inline text with a file name is now shown with the rest,
  after the line `[Text of a file in this message:]` unless it comes first.
  Attachments and forwarded messages are still left out.
- `read_message` returns the text of a part whose `Content-Type` has a comment,
  such as `text/plain (comment)`. The body was empty before. A type with a missing
  semicolon, such as `message/rfc822 name=x.eml`, is still not taken for text.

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
