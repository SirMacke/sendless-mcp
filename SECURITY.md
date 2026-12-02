# Security policy

sendless-mcp is a security boundary between an AI agent and a mailbox, so
reports are welcome. The README's [threat model](README.md#threat-model) says
what the project aims to stop and what is out of scope.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub:
**Security → Report a vulnerability** on this repository
([private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)).
Do not open a public issue for an unfixed vulnerability.

Include the version, what an attacker controls (mail content, tool arguments,
socket access, local files), and the impact. A minimal reproduction against the
test suite's fake IMAP server is ideal.

This is a small volunteer project. Expect an acknowledgement within a week.
Fixes are released as soon as they are ready, and reporters are credited
unless they ask not to be.

## In scope

- Any way to send mail, or to make the broker run an IMAP command outside its
  allowlist.
- Deleting, moving or changing messages beyond what the documented tools allow.
- Reading the IMAP password, or the broker's memory or environment, from the
  agent's user.
- Attaching a file from outside the outbox through the MCP client without
  writing to the outbox yourself.
- Crashing or exhausting the broker with a request within the protocol limits.

## Supported versions

Only the latest release gets security fixes.
