"""The extraction sandbox: a separate process with a hard timeout."""

import os
import time

import pytest

from safe_imap_mcp_server.extract import ExtractedText, ExtractionError, extract_text, run_isolated
from tests.documents import make_pdf

# Workers must be importable top-level functions for the spawn start method.


def _echo(value: str) -> str:
    return value


def _sleep_forever() -> None:
    time.sleep(60)


def _raise_extraction_error() -> None:
    raise ExtractionError("PDF is encrypted and cannot be read")


def _raise_unexpected() -> None:
    raise RuntimeError("internal parser detail /etc/secret")


def _crash() -> None:
    os._exit(9)


def _print_to_stdout() -> str:
    print("stray output from a parser")
    os.write(1, b"raw fd write\n")
    return "done"


def test_run_isolated_returns_the_result() -> None:
    assert run_isolated(_echo, {"value": "hi"}, timeout=30) == "hi"


def test_run_isolated_kills_workers_that_time_out() -> None:
    started = time.monotonic()

    with pytest.raises(ExtractionError, match="timed out"):
        run_isolated(_sleep_forever, {}, timeout=1)

    assert time.monotonic() - started < 10


def test_extraction_errors_keep_their_safe_message() -> None:
    with pytest.raises(ExtractionError, match="encrypted"):
        run_isolated(_raise_extraction_error, {}, timeout=30)


def test_unexpected_errors_are_reported_generically() -> None:
    with pytest.raises(ExtractionError) as exc_info:
        run_isolated(_raise_unexpected, {}, timeout=30)

    assert "secret" not in str(exc_info.value)


def test_crashed_workers_are_reported() -> None:
    with pytest.raises(ExtractionError, match="failed"):
        run_isolated(_crash, {}, timeout=30)


def test_extract_text_runs_in_isolation() -> None:
    result = extract_text(
        make_pdf("Isolated hello"),
        content_type="application/pdf",
        filename="a.pdf",
        charset=None,
        max_chars=1000,
        timeout=30,
    )

    assert result == ExtractedText("Isolated hello", False)


def test_worker_output_never_reaches_the_mcp_stdout(capfd: pytest.CaptureFixture[str]) -> None:
    assert run_isolated(_print_to_stdout, {}, timeout=30) == "done"

    captured = capfd.readouterr()
    assert captured.out == ""
    assert "stray output" in captured.err
