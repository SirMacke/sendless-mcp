# Threat model

The agent is assumed to be **well-meaning but steerable**. Mail it reads can
contain prompt injection. The agent may also make mistakes with real
consequences. sendless-mcp limits what any sequence of tool calls can do:

| Risk | What stops it |
|---|---|
| The agent sends mail, or is tricked into sending it | No send code exists. Drafts wait in Drafts for a person. If your provider can do it, also give the IMAP login no SMTP rights. |
| The agent leaks or misuses the IMAP password | The password lives only in the broker. systemd hands it over with `LoadCredential=`, and the broker runs as a separate `DynamicUser`. The agent's user cannot read the credential file, the broker's memory or its environment. |
| The agent deletes, moves or bulk-flags mail | The broker allowlists operations and arguments before it logs in. Only `update_draft` can set `\Deleted`, and only on the single verified draft it replaced, after a confirmed backup in Trash. |
| The agent overwrites a draft you are editing | A revision is refused unless the reference still points to the same message (UIDVALIDITY plus UID). The old draft is removed only if its flags and size are unchanged. |
| Mail content tricks the agent into attaching `~/.ssh/id_ed25519` | Attachments must be regular files inside the outbox. The client opens each path component with `O_NOFOLLOW` and refuses hard links. It re-checks the opened file's real path. |
| A crafted request exhausts the broker | Every request, response, header, body, attachment count and size is bounded. The broker serves one call at a time. |
| A changed config points the broker at another server | The broker opens its config through a chain of folders from `/`, without following symlinks, and refuses any file or folder that a non-root user can write. |
| Another local user plants a fake broker socket | Before connecting, the client checks that the socket and every folder above it are owned by root and not writable by others. |
| A client holds the broker by sending slowly | A whole request must arrive within 30 seconds and the reply be taken within 10, however slowly the bytes trickle. |

## How the safeguards fit together

- **No send path.** There is no SMTP code and no send tool. The broker accepts
  a fixed list of named operations. It has no move, no raw IMAP and no general
  delete.
- **The agent never holds the password.** A small broker process runs under its
  own systemd user and is the only process that holds the IMAP password. The
  agent's MCP client talks to it over a Unix socket.
- **Safe draft revision.** `update_draft` reads the whole old version and
  APPENDs it to Trash as a read, non-draft message with its own Message-ID,
  without the reply headers, and confirms it with `APPENDUID` or by finding its
  exact bytes in Trash, which it selects only read-only. It then appends the
  revision and reads it back. Only after that does it remove the old version,
  with `UID EXPUNGE` on that one UID. If anything changed in between, both
  versions are kept. A call interrupted between the revision's APPEND and the
  removal also leaves both versions; retrying the same update reuses the
  revision and the backup and then removes the old version. Revisions and
  backups are matched by exact Message-ID and content, and a backup marked
  `\Deleted` is never reused. Just before the removal it checks again that
  the backup is still in Trash and the revision still in Drafts, neither
  `\Deleted`. FETCH data is read only from the response carrying the
  requested UID, so unsolicited FETCH responses for other messages are
  ignored. Remaining gap: IMAP has no transaction across folders, so another
  client that deletes the backup or the revision in the few commands between
  those checks and the `UID EXPUNGE` leaves the old version in neither folder.
- **Attachments from one folder only.** The client attaches files only from a
  private 0700 outbox folder. It refuses symlinks, hard links and hidden files.

## Not covered

The outbox rules stop mistakes and injected instructions. They do not stop a
deliberately hostile agent: the client runs as the agent's user, so such an
agent can copy any file it can read into the outbox, or talk to the socket
directly. What still holds against it: the broker's allowlist, the password
isolation, no sending, and your review before anything leaves. Also not
covered:

- a compromised root account;
- a malicious IMAP server;
- what you approve and send yourself.

Treat mail content as untrusted data, as the server's MCP instructions tell
the agent.

See also [Limits and security notes](security.md) and
[SECURITY.md](../SECURITY.md) to report a vulnerability.
