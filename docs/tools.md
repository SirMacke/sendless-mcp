# Tools

| Tool | What it does |
|---|---|
| `list_inbox` | Lists recent Inbox headers, newest first, without marking them read. Pages with `before`. |
| `read_message` | Reads one Inbox, Sent or Drafts message with `BODY.PEEK`. Returns headers and up to 30,000 characters of the text body. |
| `search_sent` | Searches Sent by `to`, `cc`, `text`, `message_id` or `reply_to` (In-Reply-To and References). |
| `search_drafts` | Searches Drafts by `to`, `message_id` or `reply_to`. |
| `save_draft` | Appends a new plain-text draft with the `\Draft` flag. Takes one recipient, an optional Inbox `reply_to` for threading and optional attachments. A repeated identical call returns `already_saved`. |
| `update_draft` | Replaces one draft with a revision. Omitting `attachments` keeps the old files, a list replaces them, `[]` drops them, and a list with `keep_attachments: true` adds to them. |
| `set_read` | Sets or clears `\Seen`. |
| `set_junk` | Sets or clears `$Junk` (and clears `$NotJunk`) without moving the message. |

Attachments are files in the [outbox](configuration.md#config-file). The
client reads them and sends their bytes to the broker, never their paths.

## Reply aliases

When `reply_aliases` is configured, `save_draft` and `update_draft` also take a
`from_address`. It can be used only on a reply to an Inbox message addressed
solely to that alias, and only to the original's Reply-To or From address.

## Message references

References look like `work:1700000000:42` (Inbox) or
`work:drafts:1700000000:42`. They hold the mailbox key, the folder, the
folder's UIDVALIDITY and the UID. A reference from another mailbox or folder,
or from before the server renumbered a folder, is refused.

## `update_draft` results

- `updated`: the revision is saved and the old version removed (a copy is in
  Trash).
- `unchanged`: the draft already had this content.
- `saved_previous_kept`: the old draft changed during the call, so both
  versions stay.
- `saved_previous_missing`: the old draft left Drafts during the call, for
  example because it was sent.

Size limits and draft-editing caveats are in
[Limits and security notes](security.md).
