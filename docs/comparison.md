# Compared with other IMAP MCP servers

As of December 2026 there are dozens of email MCP servers. Most can send. A
growing number have a read-only or drafts-only mode, but almost all of them
give the agent's own process the password, usually through environment
variables in the MCP client config. These are the closest:

| Project | Send | Credentials | Drafts | How sendless-mcp differs |
|---|---|---|---|---|
| [ni-c/imap-mcp](https://github.com/ni-c/imap-mcp) (TypeScript) | No, by design | Env var, removed from the env after it is read; same process as the agent's server | Create | Closest in philosophy, and it has stronger prompt-injection fencing and cross-platform packaging. It offers move and delete behind confirmation. sendless-mcp puts the password under a separate uid and adds draft revision. |
| [florianbuetow/imap-mini-mcp](https://github.com/florianbuetow/imap-mini-mcp) (TypeScript) | No | Env vars in the client config | Create, reply, update | It also revises drafts, and it can move mail. sendless-mcp adds credential isolation and a Trash copy confirmed before the old draft is expunged. |
| [scaratec/imap-mcp](https://github.com/scaratec/imap-mcp) (Python) | No | Secret store, OAuth; its docs recommend a separate OS user or sidecar | Create, update | The closest security design, and richer: OAuth, a policy engine and auditing. sendless-mcp ships the separate-user split as its default install, with less to configure. |
| [randomparity/rusty-imap-mcp](https://github.com/randomparity/rusty-imap-mcp) (Rust) | Only in its `full` posture; `draft-safe` by default | OS keychain, same user | Create | A safe default, but sending is a configuration switch away, and the agent's user can reach the keychain. |
| [pirafrank/email-imap-mcp-plugin](https://github.com/pirafrank/email-imap-mcp-plugin) (Python) | No | `${ENV}` references in its config | Create | It also limits attachments to configured folders. It has no credential isolation and no draft update. |

Others keep the password away from the agent in other ways:

- [dryas/mail-shadow-mcp](https://github.com/dryas/mail-shadow-mcp) syncs mail
  into a local SQLite copy that the agent searches. It cannot send. Its one
  write tool, `delete_mail`, moves a message to a configured trash folder with
  IMAP MOVE.
- [wildsurfer/your-mail-mcp](https://github.com/wildsurfer/your-mail-mcp)
  mirrors mail locally and is read-only.
- [xercn/imap-mcp](https://github.com/xercn/imap-mcp) holds encrypted passwords
  on a remote server and can send after human approval.

Popular general-purpose servers have more features: many providers, OAuth,
search across accounts and sending. Examples are
[Wh1isper/mcp-email-server](https://github.com/Wh1isper/mcp-email-server),
[codefuturist/email-mcp](https://github.com/codefuturist/email-mcp) and
[nikolausm/imap-mcp-server](https://github.com/nikolausm/imap-mcp-server).

## Where sendless-mcp is weaker

- Linux and systemd only. Windows and macOS are not supported yet.
- Password (app password) login only: no OAuth, no STARTTLS.
- No prompt-injection fencing of message bodies beyond the instruction to
  treat mail as untrusted.
- `read_message` returns the text body only. It does not list attachments.
- Fewer tools. That is deliberate.
