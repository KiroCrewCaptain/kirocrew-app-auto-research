"""Campaign files are owner-only from creation, through the backend SDK's own helpers.

Ported from the two Research Lab cases of Kiro Crew's
``test/test_owner_only_files.py`` (the campaigns database and the campaign
directory). ``backend/_fs.py`` restates none of those helpers: each is the
gateway's own, reached through the public backend SDK, and a gateway without the
SDK name refuses the write rather than create a file another account can read.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from backend import _fs, _host
from backend.campaign import storage

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")


def _mode(path: Path | str) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _readable_by_others(root: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath, name)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_IMODE(st.st_mode) & 0o077:
                found.append(f"{oct(stat.S_IMODE(st.st_mode))} {path.relative_to(root)}")
    return found


@pytest.fixture
def home(_isolated_home: Path):
    """The data home, under a umask that would leave new files group/other-readable."""
    previous = os.umask(0o022)
    try:
        _isolated_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        yield _isolated_home
    finally:
        os.umask(previous)


def test_the_research_campaign_store_is_owner_only(home: Path) -> None:
    conn = storage._get_db()
    try:
        assert storage.db_path() == home / "apps" / "auto-research" / "data" / "campaigns.db"
        assert storage.db_path().is_file()
        assert _readable_by_others(home) == []
    finally:
        conn.close()


def test_research_campaign_files_are_owner_only(home: Path) -> None:
    campaign = "abcd1234"
    storage.write_status(campaign, "running")
    storage.write_guidance(campaign, "focus on X")
    directory = storage.research_dir() / campaign
    storage._write_new_cycle_files([(directory / "findings" / "cycle_001.json", "{}")])

    assert storage.research_dir() == home / "workspace" / "research"
    assert _mode(directory / "status.json") == 0o600
    assert _mode(directory / "guidance.txt") == 0o600
    assert _readable_by_others(storage.research_dir()) == []


def test_the_writer_refuses_a_symlink_at_the_name_inside_the_data_home(home: Path) -> None:
    directory = home / "workspace" / "research" / "abcd1234"
    directory.mkdir(parents=True)
    target = home / "elsewhere.txt"
    target.write_text("keep", encoding="utf-8")
    link = directory / "status.json"
    link.symlink_to(target)
    with pytest.raises(OSError):
        _fs.write_text_owner_only_in_home(link, "overwrite")
    assert target.read_text(encoding="utf-8") == "keep"


def test_the_report_file_is_owner_only(home: Path) -> None:
    from backend.campaign import publication

    path = publication.report_file("abcd1234")
    publication._write_report_file(path, "<html></html>")
    assert _mode(path) == 0o600
    assert _readable_by_others(home / "apps") == []


def test_without_the_sdk_nothing_is_created(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_host, "_host_attr", lambda module, name: None)
    directory = home / "workspace" / "research" / "abcd1234"
    with pytest.raises(_host.HostCapabilityMissing):
        _fs.ensure_directory(directory)
    with pytest.raises(_host.HostCapabilityMissing):
        _fs.prepare_owner_only_sqlite(home / "x.db")
    with pytest.raises(_host.HostCapabilityMissing):
        _fs.atomic_write(home / "x.json", "{}", owner_only=True)
    assert not directory.exists()
    assert not (home / "x.db").exists() and not (home / "x.json").exists()
