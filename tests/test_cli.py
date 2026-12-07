from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from safe_imap_mcp_server.cli import main
from safe_imap_mcp_server.config import Config, load_config
from safe_imap_mcp_server.mailbox import MailboxError
from safe_imap_mcp_server.server import run_server
from tests.fake_mailbox import FakeConnection, FakeMailbox, make_message

BASE_ARGS = ["--host", "imap.example.com", "--username", "me@example.com"]
BASE_ENV = {"SAFE_IMAP_PASSWORD": "secret"}


def test_invalid_config_exits_with_status_2_and_reports_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(config: Config) -> None:
        pytest.fail("server should not start with invalid config")

    with pytest.raises(SystemExit) as exc_info:
        main(BASE_ARGS, BASE_ENV, run=run)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "--folder" in captured.err
    assert captured.out == ""


def test_valid_config_is_passed_to_the_server_runner() -> None:
    received: list[Config] = []

    main([*BASE_ARGS, "--folder", "Agent"], BASE_ENV, run=received.append)

    assert len(received) == 1
    assert received[0].folder == "Agent"


def test_password_never_appears_in_output(capsys: pytest.CaptureFixture[str]) -> None:
    main(
        [*BASE_ARGS, "--folder", "Agent", "--log-level", "DEBUG"],
        {"SAFE_IMAP_PASSWORD": "hunter2-very-secret"},
        run=lambda _config: None,
    )

    captured = capsys.readouterr()
    assert "hunter2-very-secret" not in captured.err + captured.out


# --- run_server -------------------------------------------------------------------------


async def test_run_server_connects_and_serves_a_working_server() -> None:
    fake = FakeMailbox()
    fake.add_message(make_message("Subject: hello agent"))
    config = load_config([*BASE_ARGS, "--folder", "Agent"], BASE_ENV)
    connected: list[Any] = []
    served: list[MCPServer] = []

    def fake_connect(cfg: Any) -> FakeMailbox:
        connected.append(cfg)
        return fake

    run_server(config, connect=fake_connect, serve=served.append)

    assert connected == [config]
    async with Client(served[0]) as client:
        result = await client.call_tool("list_messages", {})
    assert result.structured_content is not None
    assert [m["subject"] for m in result.structured_content["messages"]] == ["hello agent"]


def test_run_server_reports_connection_failures(capsys: pytest.CaptureFixture[str]) -> None:
    config = load_config([*BASE_ARGS, "--folder", "Agent"], {"SAFE_IMAP_PASSWORD": "hunter2-xyz"})

    def failing_connect(_cfg: Any) -> FakeMailbox:
        raise MailboxError("IMAP login failed for me@example.com")

    with pytest.raises(SystemExit) as exc_info:
        run_server(config, connect=failing_connect, serve=lambda _s: None)

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "IMAP login failed" in captured.err
    assert "hunter2-xyz" not in captured.err + captured.out
    assert captured.out == ""


def test_default_runner_starts_the_real_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import safe_imap_mcp_server.server

    started: list[Config] = []
    monkeypatch.setattr(safe_imap_mcp_server.server, "run_server", started.append)

    main([*BASE_ARGS, "--folder", "Agent"], BASE_ENV)

    assert [c.folder for c in started] == ["Agent"]


def test_run_server_refuses_to_start_when_a_folder_is_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeMailbox(exists=False)
    config = load_config([*BASE_ARGS, "--folder", "Agnet"], BASE_ENV)

    with pytest.raises(SystemExit) as exc_info:
        run_server(config, connect=lambda _cfg: fake, serve=lambda _s: pytest.fail("served"))

    assert exc_info.value.code == 2
    assert "folder 'Agnet' does not exist on the server" in caplog.text


async def test_run_server_reconnects_when_the_connection_drops() -> None:
    server = FakeMailbox()
    server.add_message(make_message("Subject: hello agent"))
    drops: dict[str, int] = {}
    connections: list[FakeConnection] = []

    def connect(_cfg: Config) -> FakeConnection:
        connections.append(FakeConnection(server, drops))
        return connections[-1]

    config = load_config([*BASE_ARGS, "--folder", "Agent"], BASE_ENV)
    served: list[MCPServer] = []
    run_server(config, connect=connect, serve=served.append)
    drops["search"] = 1

    async with Client(served[0]) as client:
        result = await client.call_tool("list_messages", {})

    assert result.structured_content is not None
    assert [m["subject"] for m in result.structured_content["messages"]] == ["hello agent"]
    assert len(connections) == 2
