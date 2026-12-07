"""Configuration loading from CLI args and environment variables.

Every option can be given as a CLI flag or an environment variable. The CLI
always wins.
"""

import argparse
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NoReturn, cast

Security = Literal["tls", "starttls"]

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


class ConfigError(Exception):
    """Raised when the server configuration is invalid."""


@dataclass(frozen=True)
class Config:
    host: str
    username: str
    password: str = field(repr=False)
    port: int
    security: Security
    folder: str
    """The only folder the agent can see."""
    allow_raw_html: bool
    attachment_dir: Path | None
    attachment_agent_dir: Path | None
    max_attachment_bytes: int
    max_message_bytes: int
    max_body_chars: int
    log_level: str


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser that raises ConfigError instead of exiting the process."""

    def error(self, message: str) -> NoReturn:
        raise ConfigError(message)


class _Once(argparse.Action):
    """Store a value, refusing repeats (e.g. a second --folder) rather than picking one."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest) is not None:
            raise ConfigError(f"{option_string} can only be given once")
        setattr(namespace, self.dest, values)


@dataclass(frozen=True)
class _Option:
    flag: str
    env: str
    kind: Literal["scalar", "flag"] = "scalar"

    @property
    def dest(self) -> str:
        return self.flag.removeprefix("--").replace("-", "_")

    @property
    def label(self) -> str:
        return f"{self.flag} ({self.env})"


_OPTIONS = {
    option.dest: option
    for option in (
        _Option("--host", "SAFE_IMAP_HOST"),
        _Option("--port", "SAFE_IMAP_PORT"),
        _Option("--security", "SAFE_IMAP_SECURITY"),
        _Option("--username", "SAFE_IMAP_USERNAME"),
        _Option("--password-file", "SAFE_IMAP_PASSWORD_FILE"),
        _Option("--folder", "SAFE_IMAP_FOLDER"),
        _Option("--allow-raw-html", "SAFE_IMAP_ALLOW_RAW_HTML", "flag"),
        _Option("--attachment-dir", "SAFE_IMAP_ATTACHMENT_DIR"),
        _Option("--attachment-agent-dir", "SAFE_IMAP_ATTACHMENT_AGENT_DIR"),
        _Option("--max-attachment-bytes", "SAFE_IMAP_MAX_ATTACHMENT_BYTES"),
        _Option("--max-message-bytes", "SAFE_IMAP_MAX_MESSAGE_BYTES"),
        _Option("--max-body-chars", "SAFE_IMAP_MAX_BODY_CHARS"),
        _Option("--log-level", "SAFE_IMAP_LOG_LEVEL"),
    )
}


class _Sources:
    """Typed lookups that prefer CLI values over environment variables."""

    def __init__(self, argv: Sequence[str], env: Mapping[str, str]) -> None:
        parser = _Parser(prog="safe-imap-mcp-server", allow_abbrev=False)
        for option in _OPTIONS.values():
            if option.kind == "flag":
                parser.add_argument(option.flag, dest=option.dest, action="store_const", const=True)
            else:
                parser.add_argument(option.flag, dest=option.dest, action=_Once)
        self._cli: dict[str, object] = vars(parser.parse_args(argv))
        self._env = env

    def text(self, dest: str, default: str | None = None) -> str | None:
        cli_value = self._cli[dest]
        if cli_value is not None:
            return cast(str, cli_value)
        return self._env.get(_OPTIONS[dest].env) or default

    def required_text(self, dest: str) -> str:
        value = self.text(dest)
        if not value:
            raise ConfigError(f"{_OPTIONS[dest].label} is required")
        return value

    def flag(self, dest: str) -> bool:
        option = _OPTIONS[dest]
        if self._cli[dest] is not None:
            return True
        raw = self._env.get(option.env, "").strip().lower()
        if raw in _TRUE:
            return True
        if raw in _FALSE:
            return False
        raise ConfigError(f"{option.label} must be a boolean, got {raw!r}")

    def integer(self, dest: str, default: int, maximum: int | None = None) -> int:
        option = _OPTIONS[dest]
        raw = self.text(dest)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"{option.label} must be an integer, got {raw!r}") from None
        if value < 1 or (maximum is not None and value > maximum):
            limit = f"between 1 and {maximum}" if maximum is not None else "at least 1"
            raise ConfigError(f"{option.label} must be {limit}, got {value}")
        return value

    def choice(self, dest: str, choices: Sequence[str], default: str) -> str:
        option = _OPTIONS[dest]
        value = self.text(dest) or default
        if value not in choices:
            raise ConfigError(f"{option.label} must be one of {', '.join(choices)}, got {value!r}")
        return value


def _read_password(password_file: str | None, env: Mapping[str, str]) -> str:
    env_password = env.get("SAFE_IMAP_PASSWORD")
    if password_file and env_password:
        raise ConfigError("set SAFE_IMAP_PASSWORD or a password file, not both")
    if password_file:
        try:
            return Path(password_file).read_text().rstrip("\r\n")
        except OSError as exc:
            raise ConfigError(f"could not read password file: {exc}") from exc
    if env_password:
        return env_password
    raise ConfigError("a password is required: set SAFE_IMAP_PASSWORD or --password-file")


def _attachment_dirs(sources: _Sources) -> tuple[Path | None, Path | None]:
    raw_dir = sources.text("attachment_dir")
    raw_agent_dir = sources.text("attachment_agent_dir")
    if raw_dir is None:
        if raw_agent_dir is not None:
            raise ConfigError("--attachment-agent-dir requires --attachment-dir")
        return None, None
    attachment_dir = Path(raw_dir)
    if not attachment_dir.is_dir():
        raise ConfigError(f"attachment dir {attachment_dir} does not exist or is not a directory")
    if not os.access(attachment_dir, os.W_OK | os.X_OK):
        raise ConfigError(f"attachment dir {attachment_dir} is not writable")
    agent_dir = Path(raw_agent_dir) if raw_agent_dir is not None else attachment_dir
    return attachment_dir, agent_dir


def load_config(argv: Sequence[str], env: Mapping[str, str]) -> Config:
    sources = _Sources(argv, env)
    attachment_dir, attachment_agent_dir = _attachment_dirs(sources)
    log_level = (sources.text("log_level") or "INFO").upper()
    if log_level not in _LOG_LEVELS:
        raise ConfigError(
            f"{_OPTIONS['log_level'].label} must be one of {', '.join(_LOG_LEVELS)}, "
            f"got {log_level!r}"
        )

    return Config(
        host=sources.required_text("host"),
        username=sources.required_text("username"),
        password=_read_password(sources.text("password_file"), env),
        port=sources.integer("port", default=993, maximum=65535),
        security=cast(Security, sources.choice("security", ("tls", "starttls"), "tls")),
        folder=sources.required_text("folder"),
        allow_raw_html=sources.flag("allow_raw_html"),
        attachment_dir=attachment_dir,
        attachment_agent_dir=attachment_agent_dir,
        max_attachment_bytes=sources.integer("max_attachment_bytes", default=25 * 1024 * 1024),
        max_message_bytes=sources.integer("max_message_bytes", default=50 * 1024 * 1024),
        max_body_chars=sources.integer("max_body_chars", default=50_000),
        log_level=log_level,
    )
