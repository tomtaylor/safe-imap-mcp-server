from pathlib import Path

import pytest

from safe_imap_mcp_server.config import ConfigError, load_config

BASE_ARGS = ["--host", "imap.example.com", "--username", "me@example.com"]
BASE_ENV = {"SAFE_IMAP_PASSWORD": "secret"}


def test_folder_is_required() -> None:
    with pytest.raises(ConfigError, match="--folder"):
        load_config(BASE_ARGS, BASE_ENV)


def test_folder_must_not_be_empty() -> None:
    with pytest.raises(ConfigError, match="--folder"):
        load_config([*BASE_ARGS, "--folder", ""], BASE_ENV)


def test_only_one_folder_can_be_given() -> None:
    with pytest.raises(ConfigError, match="--folder can only be given once"):
        load_config([*BASE_ARGS, "--folder", "Agent", "--folder", "Other"], BASE_ENV)


@pytest.mark.parametrize(
    "removed",
    [
        ["--delivered-to", "me+agent@example.com"],
        ["--from", "@vendor.com"],
        ["--subject-keyword", "[agent]"],
        ["--trusted-authserv-id", "mx.example.com"],
        ["--scan-folder", "INBOX"],
        ["--match", "all"],
    ],
)
def test_other_visibility_rules_no_longer_exist(removed: list[str]) -> None:
    with pytest.raises(ConfigError, match="unrecognized arguments"):
        load_config([*BASE_ARGS, "--folder", "Agent", *removed], BASE_ENV)


def test_loads_connection_settings_and_folder() -> None:
    config = load_config([*BASE_ARGS, "--folder", "Agent"], BASE_ENV)

    assert config.host == "imap.example.com"
    assert config.username == "me@example.com"
    assert config.password == "secret"
    assert config.folder == "Agent"


def test_all_settings_can_come_from_env() -> None:
    config = load_config(
        [],
        {
            "SAFE_IMAP_HOST": "imap.example.com",
            "SAFE_IMAP_USERNAME": "me@example.com",
            "SAFE_IMAP_PASSWORD": "secret",
            "SAFE_IMAP_FOLDER": "Agent",
        },
    )

    assert config.host == "imap.example.com"
    assert config.username == "me@example.com"
    assert config.folder == "Agent"


def test_cli_scalar_overrides_env() -> None:
    config = load_config(
        [*BASE_ARGS, "--folder", "Agent"],
        {**BASE_ENV, "SAFE_IMAP_HOST": "env.example.com"},
    )

    assert config.host == "imap.example.com"


def test_cli_folder_overrides_env() -> None:
    config = load_config(
        [*BASE_ARGS, "--folder", "FromCli"],
        {**BASE_ENV, "SAFE_IMAP_FOLDER": "FromEnv"},
    )

    assert config.folder == "FromCli"


@pytest.mark.parametrize("missing", ["--host", "--username"])
def test_required_connection_settings_must_be_present(missing: str) -> None:
    args = {"--host": "imap.example.com", "--username": "me@example.com"}
    del args[missing]
    argv = [part for flag, value in args.items() for part in (flag, value)]

    with pytest.raises(ConfigError, match=missing):
        load_config([*argv, "--folder", "Agent"], BASE_ENV)


def test_unknown_argument_raises_config_error_instead_of_exiting() -> None:
    with pytest.raises(ConfigError, match="--nope"):
        load_config([*BASE_ARGS, "--folder", "Agent", "--nope"], BASE_ENV)


def test_there_is_no_password_cli_flag() -> None:
    with pytest.raises(ConfigError, match="--password"):
        load_config([*BASE_ARGS, "--folder", "Agent", "--password", "secret"], {})


def test_password_is_required() -> None:
    with pytest.raises(ConfigError, match="SAFE_IMAP_PASSWORD"):
        load_config([*BASE_ARGS, "--folder", "Agent"], {})


@pytest.mark.parametrize("source", ["cli", "env"])
def test_password_can_be_read_from_a_file(tmp_path: Path, source: str) -> None:
    password_file = tmp_path / "password"
    password_file.write_text("from-file\n")
    if source == "cli":
        argv, env = ["--password-file", str(password_file)], {}
    else:
        argv, env = [], {"SAFE_IMAP_PASSWORD_FILE": str(password_file)}

    config = load_config([*BASE_ARGS, "--folder", "Agent", *argv], env)

    assert config.password == "from-file"


def test_password_env_and_file_together_are_ambiguous(tmp_path: Path) -> None:
    password_file = tmp_path / "password"
    password_file.write_text("from-file")

    with pytest.raises(ConfigError, match="not both"):
        load_config(
            [*BASE_ARGS, "--folder", "Agent", "--password-file", str(password_file)],
            BASE_ENV,
        )


def test_unreadable_password_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="password file"):
        load_config(
            [*BASE_ARGS, "--folder", "Agent", "--password-file", str(tmp_path / "missing")],
            {},
        )


def test_defaults() -> None:
    config = load_config([*BASE_ARGS, "--folder", "Agent"], BASE_ENV)

    assert config.port == 993
    assert config.security == "tls"
    assert config.allow_raw_html is False
    assert config.attachment_dir is None
    assert config.attachment_agent_dir is None
    assert config.max_attachment_bytes == 25 * 1024 * 1024
    assert config.max_body_chars == 50_000
    assert config.log_level == "INFO"


def test_remaining_settings_from_cli(tmp_path: Path) -> None:
    config = load_config(
        [
            *BASE_ARGS,
            "--folder",
            "Agent",
            "--port",
            "1993",
            "--security",
            "starttls",
            "--allow-raw-html",
            "--attachment-dir",
            str(tmp_path),
            "--attachment-agent-dir",
            "/agent/attachments",
            "--max-attachment-bytes",
            "1000",
            "--max-body-chars",
            "500",
            "--log-level",
            "debug",
        ],
        BASE_ENV,
    )

    assert config.port == 1993
    assert config.security == "starttls"
    assert config.allow_raw_html is True
    assert config.attachment_dir == tmp_path
    assert config.attachment_agent_dir == Path("/agent/attachments")
    assert config.max_attachment_bytes == 1000
    assert config.max_body_chars == 500
    assert config.log_level == "DEBUG"


def test_remaining_settings_from_env(tmp_path: Path) -> None:
    config = load_config(
        [*BASE_ARGS, "--folder", "Agent"],
        {
            **BASE_ENV,
            "SAFE_IMAP_PORT": "1993",
            "SAFE_IMAP_SECURITY": "starttls",
            "SAFE_IMAP_ALLOW_RAW_HTML": "true",
            "SAFE_IMAP_ATTACHMENT_DIR": str(tmp_path),
            "SAFE_IMAP_ATTACHMENT_AGENT_DIR": "/agent/attachments",
            "SAFE_IMAP_MAX_ATTACHMENT_BYTES": "1000",
            "SAFE_IMAP_MAX_BODY_CHARS": "500",
            "SAFE_IMAP_LOG_LEVEL": "warning",
        },
    )

    assert config.port == 1993
    assert config.security == "starttls"
    assert config.allow_raw_html is True
    assert config.attachment_dir == tmp_path
    assert config.attachment_agent_dir == Path("/agent/attachments")
    assert config.max_attachment_bytes == 1000
    assert config.max_body_chars == 500
    assert config.log_level == "WARNING"


@pytest.mark.parametrize(
    ("value", "expected"), [("1", True), ("yes", True), ("false", False), ("0", False), ("", False)]
)
def test_boolean_env_values(value: str, expected: bool) -> None:
    config = load_config(
        [*BASE_ARGS, "--folder", "Agent"], {**BASE_ENV, "SAFE_IMAP_ALLOW_RAW_HTML": value}
    )

    assert config.allow_raw_html is expected


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("SAFE_IMAP_ALLOW_RAW_HTML", "maybe"),
        ("SAFE_IMAP_PORT", "abc"),
        ("SAFE_IMAP_PORT", "0"),
        ("SAFE_IMAP_PORT", "70000"),
        ("SAFE_IMAP_SECURITY", "plaintext"),
        ("SAFE_IMAP_MAX_ATTACHMENT_BYTES", "-1"),
        ("SAFE_IMAP_MAX_BODY_CHARS", "0"),
        ("SAFE_IMAP_LOG_LEVEL", "LOUD"),
    ],
)
def test_invalid_values_are_rejected(env_name: str, value: str) -> None:
    with pytest.raises(
        ConfigError, match=env_name.removeprefix("SAFE_IMAP_").lower().replace("_", "-")
    ):
        load_config([*BASE_ARGS, "--folder", "Agent"], {**BASE_ENV, env_name: value})


def test_attachment_agent_dir_defaults_to_attachment_dir(tmp_path: Path) -> None:
    config = load_config(
        [*BASE_ARGS, "--folder", "Agent", "--attachment-dir", str(tmp_path)], BASE_ENV
    )

    assert config.attachment_agent_dir == tmp_path


def test_attachment_agent_dir_without_attachment_dir_is_rejected() -> None:
    with pytest.raises(ConfigError, match="--attachment-agent-dir requires --attachment-dir"):
        load_config([*BASE_ARGS, "--folder", "Agent", "--attachment-agent-dir", "/agent"], BASE_ENV)


def test_attachment_dir_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="attachment dir"):
        load_config(
            [*BASE_ARGS, "--folder", "Agent", "--attachment-dir", str(tmp_path / "missing")],
            BASE_ENV,
        )


def test_attachment_dir_must_be_writable(tmp_path: Path) -> None:
    read_only = tmp_path / "ro"
    read_only.mkdir()
    read_only.chmod(0o500)
    try:
        with pytest.raises(ConfigError, match="attachment dir"):
            load_config(
                [*BASE_ARGS, "--folder", "Agent", "--attachment-dir", str(read_only)], BASE_ENV
            )
    finally:
        read_only.chmod(0o700)


def test_password_is_not_included_in_repr() -> None:
    config = load_config(
        [*BASE_ARGS, "--folder", "Agent"], {"SAFE_IMAP_PASSWORD": "hunter2-very-secret"}
    )

    assert "hunter2-very-secret" not in repr(config)


def test_max_message_bytes_defaults_and_overrides() -> None:
    default = load_config([*BASE_ARGS, "--folder", "Agent"], BASE_ENV)
    from_cli = load_config(
        [*BASE_ARGS, "--folder", "Agent", "--max-message-bytes", "1000"], BASE_ENV
    )
    from_env = load_config(
        [*BASE_ARGS, "--folder", "Agent"], {**BASE_ENV, "SAFE_IMAP_MAX_MESSAGE_BYTES": "2000"}
    )

    assert default.max_message_bytes == 50 * 1024 * 1024
    assert from_cli.max_message_bytes == 1000
    assert from_env.max_message_bytes == 2000


def test_max_message_bytes_must_be_positive() -> None:
    with pytest.raises(ConfigError, match="max-message-bytes"):
        load_config(
            [*BASE_ARGS, "--folder", "Agent"], {**BASE_ENV, "SAFE_IMAP_MAX_MESSAGE_BYTES": "0"}
        )
