"""Command line: run the MCP stdio client, or the broker under systemd."""

import argparse
import sys

from . import __version__, core
from .config import CONFIG_ENV, DEFAULT_CONFIG, ConfigError, load


def parser():
    result = argparse.ArgumentParser(
        prog="sendless-mcp",
        description="Send-free IMAP MCP server. Without 'broker', runs the credential-free MCP "
                    "stdio client for an agent. With 'broker', runs the IMAP broker; start that "
                    "only through its systemd socket unit.",
    )
    result.add_argument("--config", help=f"configuration file (default: ${CONFIG_ENV} or {DEFAULT_CONFIG})")
    result.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    result.add_argument("--check", action="store_true",
                        help="check the configuration and the selected mailbox, then exit")
    result.add_argument("mailbox", nargs="?",
                        help="mailbox key from the configuration; optional when only one is configured")
    result.add_argument("role", nargs="?", choices=["broker"], help="run the broker instead of the client")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    if args.mailbox == "broker" and args.role is None:
        args.mailbox, args.role = None, "broker"  # "sendless-mcp broker" with one mailbox.
    broker = args.role == "broker"
    try:
        # The broker refuses a configuration that anyone but root could change.
        config = load(args.config, trusted_owner=0 if broker else None)
        mailbox = core.use(config, args.mailbox, client=not broker)
    except ConfigError as error:
        print(f"sendless-mcp: {error}", file=sys.stderr)
        return 2
    if args.check:
        print(f"{mailbox.key}: {mailbox.address} via {mailbox.imap_host}:{mailbox.imap_port}, "
              f"login {mailbox.username}, "
              f"socket {mailbox.socket}" + ("" if broker else f", outbox {core.OUTBOX}"))
        return 0
    if broker:
        core.broker()
    else:
        core.stdio()
    return 0
