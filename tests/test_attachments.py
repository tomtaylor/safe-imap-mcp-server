import os
import stat
from pathlib import Path

import pytest

from safe_imap_mcp_server.attachments import SavedFile, SaveError, safe_filename, save_attachment

MESSAGE_ID = "WyJJTkJPWCIsMTAsMV0"


def save(
    tmp_path: Path, filename: str | None = "invoice.pdf", data: bytes = b"%PDF", part: str = "2"
) -> SavedFile:
    host = tmp_path / "host"
    host.mkdir(exist_ok=True)
    return save_attachment(
        data,
        message_id=MESSAGE_ID,
        attachment_id=part,
        filename=filename,
        host_dir=host,
        agent_dir=Path("/agent/files"),
    )


def test_saves_into_host_dir_and_reports_the_agent_path(tmp_path: Path) -> None:
    saved = save(tmp_path)

    assert saved.host_path.parent == tmp_path / "host"
    assert saved.host_path.read_bytes() == b"%PDF"
    assert saved.agent_path == f"/agent/files/{saved.name}"
    assert saved.size == 4
    assert saved.name.endswith("-2-invoice.pdf")


def test_saved_files_are_private(tmp_path: Path) -> None:
    saved = save(tmp_path)

    assert stat.S_IMODE(saved.host_path.stat().st_mode) == 0o600


def test_names_are_deterministic_per_message_and_part(tmp_path: Path) -> None:
    first = save(tmp_path, part="2")
    again = save(tmp_path, part="2")
    other = save(tmp_path, part="3")

    assert first.name == again.name
    assert first.name != other.name
    assert first.name.split("-")[0] == other.name.split("-")[0]


def test_saving_twice_reuses_the_existing_file(tmp_path: Path) -> None:
    first = save(tmp_path)
    inode = first.host_path.stat().st_ino

    again = save(tmp_path)

    assert again.host_path.stat().st_ino == inode
    assert sorted(p.name for p in (tmp_path / "host").iterdir()) == [first.name]


def test_refuses_to_reuse_a_symlink(tmp_path: Path) -> None:
    first = save(tmp_path)
    first.host_path.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_text("not yours")
    first.host_path.symlink_to(outside)

    with pytest.raises(SaveError):
        save(tmp_path)


def test_no_temporary_files_are_left_behind(tmp_path: Path) -> None:
    save(tmp_path, part="2")
    save(tmp_path, part="3")

    assert len(list((tmp_path / "host").iterdir())) == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("invoice.pdf", "invoice.pdf"),
        ("réçu 2026.pdf", "recu_2026.pdf"),
        ("../../etc/passwd", "etc_passwd"),
        ("..\\..\\windows\\evil.exe", "windows_evil.exe"),
        (".hidden", "hidden"),
        ("a/b\x00c.txt", "a_b_c.txt"),
        (None, "attachment"),
        ("", "attachment"),
        ("....", "attachment"),
        ("日本語.txt", "attachment.txt"),
    ],
)
def test_safe_filename(raw: str | None, expected: str) -> None:
    assert safe_filename(raw) == expected


def test_safe_filename_caps_length_and_keeps_the_extension() -> None:
    name = safe_filename("x" * 300 + ".pdf")

    assert len(name) <= 100
    assert name.endswith(".pdf")


@pytest.mark.parametrize(
    "filename", ["../../../../tmp/pwned", "/etc/passwd", "..", "~/.ssh/authorized_keys", "C:\\x"]
)
def test_saved_files_always_land_inside_the_host_dir(tmp_path: Path, filename: str) -> None:
    saved = save(tmp_path, filename=filename)

    assert saved.host_path.resolve().parent == (tmp_path / "host").resolve()
    assert os.sep not in saved.name


@pytest.mark.parametrize("part", ["", "../2", "2/3", "a", "2."])
def test_invalid_attachment_ids_are_rejected(tmp_path: Path, part: str) -> None:
    with pytest.raises(SaveError, match="invalid attachment id"):
        save(tmp_path, part=part)


def test_unwritable_directory_raises_save_error(tmp_path: Path) -> None:
    host = tmp_path / "host"
    host.mkdir()
    host.chmod(0o500)
    try:
        with pytest.raises(SaveError, match="could not save"):
            save(tmp_path)
    finally:
        host.chmod(0o700)


def test_concurrent_save_of_the_same_attachment_reuses_the_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_link = os.link

    def racing_link(source: Path, target: Path) -> None:
        real_link(source, target)  # another save wins the race...
        raise FileExistsError(target)  # ...so ours finds the name taken

    monkeypatch.setattr(os, "link", racing_link)

    saved = save(tmp_path)

    assert saved.host_path.read_bytes() == b"%PDF"
    assert len(list((tmp_path / "host").iterdir())) == 1
