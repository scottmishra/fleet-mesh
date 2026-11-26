"""fleet install-notice: the CLAUDE.md section is added, refreshed and removed in place."""

import pytest

from fleetmesh import notice


def test_install_refresh_remove(fleet):
    giga, _ = fleet
    path = giga.home / "CLAUDE.md"
    original = "# Mine\r\n\r\nKeep this.\r\n"
    path.write_bytes(original.encode())

    code, out, _ = giga.cli("install-notice")
    assert code == 0, out
    text = path.read_bytes().decode()
    assert text.startswith("# Mine\r\n\r\nKeep this.\r\n\r\n" + notice.BEGIN)
    assert "\n" not in text.replace("\r\n", "")          # line endings kept
    assert "This machine (giga)" in text
    assert text.count(notice.BEGIN) == 1

    code, out, _ = giga.cli("install-notice")             # idempotent
    assert code == 0 and "up to date" in out
    assert path.read_bytes().decode() == text

    path.write_bytes((text + "\r\nAfter.\r\n").encode())  # text after the section survives a refresh
    giga.cli("install-notice")
    again = path.read_bytes().decode()
    assert again.count(notice.BEGIN) == 1 and again.endswith(notice.END + "\r\n")
    assert "After." in again and "Keep this." in again

    code, _, _ = giga.cli("install-notice", "--remove")
    assert code == 0
    left = path.read_bytes().decode()
    assert notice.BEGIN not in left and "Keep this." in left and "After." in left


def test_new_file_and_dry_run(fleet):
    _, pi = fleet
    path = pi.home / "CLAUDE.md"
    code, out, _ = pi.cli("install-notice", "--dry-run")
    assert code == 0 and notice.BEGIN in out and not path.exists()
    pi.cli("install-notice")
    assert path.read_text(encoding="utf-8").startswith(notice.BEGIN)


def test_unterminated_section_refused():
    with pytest.raises(ValueError):
        notice.apply("a\n" + notice.BEGIN + "\nstuff\n")
