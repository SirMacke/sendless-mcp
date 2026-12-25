# Limits and security notes

- **Sizes.** Inbox and search pages hold at most 30 messages. Bodies return at
  most 30,000 characters, from the first 256 KiB of the message. A draft can
  have at most 10 attachments, 20 MiB decoded in total. Filenames are cut to
  150 UTF-8 bytes. 20 MiB of files makes a message of about 28.7 MB, and many
  receiving servers refuse messages over 25 MB.
- **Drafts are plain text, with one To recipient.** There is no Cc or Bcc,
  and the only HTML is the optional [links format](tools.md#links), which
  turns `[Title](https://...)` into links and escapes everything else. Add
  other formatting, Cc and Bcc in your mail client before sending, as the last
  step: an agent can't revise a draft that has Cc, Bcc, Reply-To or a second To
  recipient ([why](tools.md#what-a-revision-keeps)). Check each
  link's target there before you send: the broker checks that a URL is
  well-formed, not where it leads.
- **Your mail client may rewrite a links draft** when you edit it. What it
  sends is what its editor shows.
- **Close a draft in your mail client before an agent revises it.** If your
  client still has unsaved local edits, it may save them as a second draft.
  Some clients save an edit by replacing the draft. The agent's reference then
  stops working and `update_draft` refuses, so the agent must search Drafts
  again and read your version first.
- **Trash is the only undo** for a replaced draft. Check your provider's Trash
  retention. The copy keeps the reply headers, so clients that thread across
  folders still file it under the conversation: Mailspring hides it in the
  open conversation but counts it in the thread list's message count.
- **One call at a time.** Each mailbox's broker serves one connection at a
  time, with a 35-second client timeout (180 seconds for draft writes). That
  serialization is what makes repeated identical saves deduplicate. A request
  must arrive within 30 seconds. The broker then spends at most 160 seconds on
  the IMAP server, all steps of a call together, so a slow draft write ends with
  an answer before the client gives up. Saving the largest draft in that time
  takes an upload of about 2 Mbit/s. Waiting for an earlier call counts towards
  the client's timeout, not the broker's: if the client gives up, the draft may
  still be saved afterwards. Repeating the same call is safe.
- **Sandbox.** The example service unit scores 1.1 ("OK") with
  `systemd-analyze security`. CI installs it unchanged and runs a call through
  it over TLS. If you loosen it, keep `DynamicUser`, `LoadCredential` and
  `ProtectHome`. See [Configuration](configuration.md#systemd-units).
- **Junk.** `set_junk` only flags the message. It never moves it to the Junk
  folder, which many providers purge automatically.
- **Errors.** IMAP server replies are never passed to the agent. Errors are
  fixed, generic messages. For the administrator, the broker logs the tool name,
  the kind of failure and the Python exception class, but never the server's
  reply, mail content or the password
  ([Troubleshooting](configuration.md#troubleshooting)).
- **Socket access.** The socket group decides who can use the mailbox. Anyone
  who can connect to the socket can use every tool on it.
- **Message-IDs.** Generated Message-IDs look like
  `<{id_prefix}-draft-{sha256}@{your domain}>`. The hash is taken over the
  draft's content, so an identical retry is recognised.

What the project defends against, and what it doesn't, is in the
[threat model](threat-model.md). See [SECURITY.md](../SECURITY.md) to report a
vulnerability.
