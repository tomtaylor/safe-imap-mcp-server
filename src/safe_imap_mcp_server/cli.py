"""Command-line entry point."""

import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence

from safe_imap_mcp_server.config import Config, ConfigError, load_config

log = logging.getLogger("safe_imap_mcp_server")

ServerRunner = Callable[[Config], None]


def _run_server(config: Config) -> None:
    from safe_imap_mcp_server.server import run_server

    run_server(config)


def _configure_logging(level: str) -> None:
    # stdout carries the MCP protocol, so all logging must go to stderr.
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    run: ServerRunner = _run_server,
) -> None:
    try:
        config = load_config(
            sys.argv[1:] if argv is None else argv, os.environ if env is None else env
        )
    except ConfigError as exc:
        print(f"safe-imap-mcp-server: configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    _configure_logging(config.log_level)
    log.debug("loaded config: %r", config)

    run(config)
