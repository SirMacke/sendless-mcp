# Tools

| Tool | What it does |
|---|---|
| `list_inbox` | Lists recent Inbox headers, newest first, without marking them read. Pages with `before`. |
| `read_message` | Reads one Inbox, Sent or Drafts message with `BODY.PEEK`. Returns headers and up to 30,000 characters of the text body. |
| `search_sent` | Searches Sent by `to`, `cc`, `text`, `message_id` or `reply_to` (In-Reply-To and References). |
| `search_drafts` | Searches Drafts by `to`, `message_id` or `reply_to`. |
| `save_draft` | Appends a new plain-text draft with the `\Draft` flag. Takes one recipient, an optional Inbox `reply_to` for threading, optional attachments and an optional `format` (see [Links](#links)). A repeated identical call returns `already_saved`. |
| `update_draft` | Replaces one draft with a revision. Omitting `attachments` keeps the old files, a list replaces them, `[]` drops them, and a list with `keep_attachments: true` adds to them. A draft with HTML text needs an explicit `format`. |
| `set_read` | Sets or clears `\Seen`. |
| `set_junk` | Sets or clears `$Junk` (and clears `$NotJunk`) without moving the message. |

Attachments are files in the [outbox](configuration.md#config-file). The
client reads them and sends their bytes to the broker, never their paths.

## Links

By default a draft is plain text. With `"format": "links"`, `save_draft` and
`update_draft` write a `multipart/alternative` draft: a `text/plain` part and
a `text/html` part, both built from the same `body`. Mail clients that prefer
HTML open such a draft in their rich-text editor.

- `[Title](https://example.com/page)` in `body` becomes a clickable link. The
  plain part shows `Title (https://example.com/page)`, or only the URL when
  the title is the URL.
- Everything else is literal text, escaped in the HTML part. No other
  Markdown, and no raw HTML, styles, images or remote content.
- Each line becomes one `<div>`: a single line break stays a line break, and
  an empty line stays an empty line. Runs of spaces stay visible.
- A link needs a title on one line without brackets, and an `http://` or
  `https://` URL to a host name or IP address, without spaces, quotes, angle
  brackets, parentheses (write them as `%28` and `%29`) or a user name. At most
  50 links. Anything else that
  looks like a link, such as `[Click](javascript:...)`, is refused rather
  than written as text, so a draft never shows a broken link.
- The encoded draft body must stay under 240 KiB, so a very long
  non-ASCII body may be refused as a links draft that would fit as plain text.

`format` omitted or `"plain"` gives the same plain draft, and the same
Message-ID, as before. `read_message` returns the plain part of a links
draft.

`update_draft` refuses to revise a draft that has an HTML body, whether a
links draft or one your mail client saved in its rich-text editor, unless the
call passes `format`. Pass `"links"` to rebuild it from `body`, or `"plain"` to
replace it with plain text. This keeps a revision from dropping the formatting
silently. Plain drafts are revised without `format`, as before.

## From addresses

When `from_aliases` or `reply_aliases` is configured, `save_draft` and
`update_draft` also take a `from_address`: the mailbox address or one of its
aliases. Any other address is refused with the list of valid ones.

- A `from_aliases` address can be used on any draft, new or a reply.
- A `reply_aliases` address can be used only on a reply to an Inbox message
  addressed solely to that alias, and only to the original's Reply-To or From
  address.

`update_draft` keeps the draft's From unless the call passes a different
`from_address`, and then only between the mailbox address and its
`from_aliases`. Leaving `from_address` out never changes From, so revising an
alias draft without it is refused. A reply alias draft keeps its alias.

## Message references

References look like `work:1700000000:42` (Inbox) or
`work:drafts:1700000000:42`. They hold the mailbox key, the folder, the
folder's UIDVALIDITY and the UID. A reference from another mailbox or folder,
or from before the server renumbered a folder, is refused.

## `update_draft` results

- `updated`: the revision is saved and the old version removed. A copy is in
  Trash as a separate, read message titled "Replaced draft: <subject>". It has
  its own Message-ID and no In-Reply-To or References, so mail clients neither
  show it as a draft nor file it under the conversation.
- `unchanged`: the draft already had this content.
- `saved_previous_kept`: the old draft changed during the call, so both
  versions stay.
- `saved_previous_missing`: the old draft left Drafts during the call, for
  example because it was sent.

If a call fails after the revision is saved (a dropped connection, or the
server did not remove the old version), both versions are in Drafts. Retry the
same update: it finds the saved revision and the Trash backup by Message-ID and
content, saves neither again, and removes the old version. A Message-ID must
match exactly, not just appear in the header (a comment next to it is
ignored), and a backup marked deleted is not reused.

Just before it removes the old version, `update_draft` checks that the backup
is still in Trash and not marked deleted. If it is not, the call fails with
both versions in Drafts, and a retry saves a new backup. It then checks that
the revision is still in Drafts and not marked deleted. If it is not, the call
fails and the old version stays; check Drafts and Sent before retrying, since
a mail client may have sent the revision. IMAP has no transaction across
folders: if another mail client deletes the backup from Trash, or the revision
from Drafts, between those checks and the old version's removal (a few
commands), the old version is in neither folder.

Size limits and draft-editing caveats are in
[Limits and security notes](security.md).
