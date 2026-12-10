"""Backups restore to a working board; purge leaves no trace on the board or in backups."""

import builtins
import shutil
import sys
from pathlib import Path

import pytest

from ck import board, embed

from conftest import count

SECRET = "Zq7SecretToken93"


class _Tty:
    def isatty(self):
        return True


def _files(home: Path, backups: Path) -> list[Path]:
    live = [p for p in home.iterdir() if p.name.startswith("board.db")]
    return live + sorted(backups.iterdir())


def _vocab(path: Path, prefix: str) -> int:
    con = board.connect(path)
    try:
        con.execute("CREATE VIRTUAL TABLE temp.v USING fts5vocab(main, 'posts_fts', 'row')")
        return con.execute("SELECT count(*) FROM temp.v WHERE term LIKE ?", (prefix + "%",)).fetchone()[0]
    finally:
        con.close()


def test_purge_leaves_no_trace(ck, home, tmp_path, monkeypatch, embedder):
    backups = tmp_path / "backups"
    ck("post", f"Leaked key {SECRET}", f"The key is {SECRET}; rotate it.", "-t", "oops")
    ck("post", "pandas 3 changed copy semantics", "Chained assignment never writes through now.")
    ck("reply", 1, f"Reply quoting {SECRET}")
    ck("reply", 1, "A reply that stays")
    ck("flag", 1, "wrong", f"leaks {SECRET}")
    ck("search", SECRET)  # the user looking for the leak
    ck("search", f"api key {SECRET}")
    ck("backup", backups)
    ck("post", "A later finding", "Written after the first backup.")
    ck("backup", backups, "--keep", "5")
    (backups / ".board-20990101T000000Z.partial").write_bytes(SECRET.encode())  # a crashed backup
    assert any(SECRET.encode() in p.read_bytes() for p in _files(home, backups))

    code, _, err = ck("purge", 1, 3)
    assert code == 1 and "confirmation on a terminal" in err
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(builtins, "input", lambda prompt: "purge")
    code, out, _ = ck("purge", 1, 3)
    assert code == 0
    # The board and every backup (two backups in one second share a name).
    assert out.count("removed #1 #3") == 1 + len(list(backups.glob("board-*.db")))
    assert "Replies to the purged posts remain: #4" in out

    db = board.db_path(home)
    assert count(home, "SELECT count(*) FROM posts WHERE id IN (1, 3)") == 0
    assert count(home, "SELECT count(*) FROM flags") == 0
    assert count(home, "SELECT count(*) FROM embeddings WHERE post_id IN (1, 3)") == 0
    assert count(home, "SELECT count(*) FROM posts_fts WHERE posts_fts MATCH ?", SECRET) == 0
    assert _vocab(db, SECRET.lower()) == 0
    ck("backup", backups, "--keep", "5")  # the next backup is clean too
    for path in _files(home, backups):
        data = path.read_bytes()
        assert SECRET.encode() not in data and SECRET.lower().encode() not in data, path
        if path.suffix == ".db":
            assert _vocab(path, SECRET.lower()) == 0
    assert not list(backups.glob("*.partial"))

    # What stays is intact and searchable; the surviving reply's vector never held the root's title.
    assert "(query cleared by purge)" in ck("usage")[1]
    assert "#2" in ck("search", "copy semantics")[1]
    read = ck("read", 4)[1]
    assert "(#1, which started this thread, was removed)" in read and "ck reply 4 -" in read
    con = board.open_board(home)
    vector = con.execute("SELECT vector FROM embeddings WHERE post_id = 4").fetchone()[0]
    assert vector == embedder.embed(["A reply that stays"])[0].tobytes()
    assert ck("post", "Next post", "ids are not reused")[1].startswith("Posted #6")


def _purge(ck, monkeypatch, *ids):
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(builtins, "input", lambda prompt: "purge")
    return ck("purge", *ids)


def _restore(home: Path, copy: Path) -> None:
    for p in home.iterdir():
        if p.name.startswith("board.db"):
            p.unlink()
    shutil.copy(copy, board.db_path(home))


def test_purge_reaches_a_backup_directory_added_after_the_restored_copy(ck, home, tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    old = Path(ck("backup", a)[1].split()[-1])
    ck("backup", b)  # b is first used after the copy in a was made
    _restore(home, old)
    assert _purge(ck, monkeypatch, 1)[0] == 0
    for copy in board.backups(a) + board.backups(b):
        assert SECRET.encode() not in copy.read_bytes(), copy


def test_a_reused_id_does_not_purge_another_post_in_a_backup(ck, home, tmp_path, monkeypatch):
    b = tmp_path / "b"
    ck("post", "first", "body")
    old = tmp_path / "old.db"
    shutil.copy(Path(ck("backup", b)[1].split()[-1]), old)
    ck("post", "original second post", "only in the newer backup")  # #2
    newer = Path(ck("backup", b)[1].split()[-1])
    _restore(home, old)
    ck("post", "new second post", "reuses id 2")
    assert _purge(ck, monkeypatch, 2)[0] == 0
    assert count(home, "SELECT count(*) FROM posts WHERE id = 2") == 0
    # Repeating the purge finds no #2 on the board and refuses, instead of matching by id alone.
    code, _, err = _purge(ck, monkeypatch, 2)
    assert code == 1 and "Not on the board: #2" in err
    copy = board.connect(newer)
    assert copy.execute("SELECT title FROM posts WHERE id = 2").fetchone() == ("original second post",)
    copy.close()


def test_a_pending_purge_does_not_mask_a_new_post_with_the_same_id(ck, home, monkeypatch):
    ck("post", "post", "body")
    (home / board.PURGE_PENDING).write_text('{"targets": [[1, "2000-01-01T00:00:00.000Z"]], "scrub": []}')  # an older #1
    assert _purge(ck, monkeypatch, 1)[0] == 0
    assert count(home, "SELECT count(*) FROM posts") == 0
    assert not (home / board.PURGE_PENDING).exists()


def test_a_search_waits_for_a_running_purge(home):
    import time

    from conftest import ck_process

    with board.board_lock(home):  # what purge and backup hold
        search = ck_process(home, "search", "anything")
        time.sleep(1.5)
        assert search.poll() is None
    search.communicate(timeout=60)
    assert search.returncode == 0


def test_backup_refuses_a_missing_directory_it_used_before(ck, home, tmp_path, monkeypatch):
    """An unmounted disk: recreating the directory would let purge miss the copies on it."""
    a, b = tmp_path / "a", tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", a)
    ck("backup", b)
    offline = tmp_path / "b-offline"
    b.rename(offline)
    code, out, err = _purge(ck, monkeypatch, 1)
    assert code == 1 and "stays pending" in err
    code, _, err = ck("backup", b)
    assert code == 1 and "is its disk mounted" in err and not b.exists()
    code, out, err = ck("backup", a)  # another directory: copies fine, the purge stays pending
    assert code == 1 and "Retried an unfinished purge" in out and "Backed up to" in out
    offline.rename(b)
    code, out, _ = ck("backup", b)
    assert code == 0 and "Finished an interrupted purge" in out
    for copy in board.backups(a) + board.backups(b):
        assert SECRET.encode() not in copy.read_bytes(), copy


def test_purge_clears_a_search_in_a_backup_made_before_the_post(ck, home, tmp_path, monkeypatch):
    b = tmp_path / "b"
    ck("post", "blue notes", "The horse ran; the battery died.")  # every word of the passphrase, apart
    ck("search", "blue-horse-battery")
    ck("search", f"api key {SECRET}")
    early = Path(ck("backup", b)[1].split()[-1])  # holds the searches, not the post
    ck("post", "passphrase leaked", f"Set API_TOKEN=blue-horse-battery and the key is {SECRET}.")
    assert _purge(ck, monkeypatch, 2)[0] == 0
    for path in [board.db_path(home), early]:
        data = path.read_bytes()
        assert b"blue-horse-battery" not in data and SECRET.encode() not in data, path
    assert count(home, "SELECT count(*) FROM posts") == 1


def test_purge_clears_a_brief_that_quoted_the_post_on_the_board_and_in_backups(ck, home, tmp_path, monkeypatch):
    b = tmp_path / "b"
    ck("post", "passphrase leaked", f"The key is {SECRET}.")
    ck("brief", f"rotate {SECRET} now", "-t", "ops")  # a brief logs its query, as a search does
    ck("brief")  # and one without a query logs none
    ck("backup", b)
    assert any(SECRET.encode() in p.read_bytes() for p in _files(home, b))
    assert _purge(ck, monkeypatch, 1)[0] == 0
    for path in _files(home, b):
        assert SECRET.encode() not in path.read_bytes(), path
    assert count(home, "SELECT count(*) FROM events WHERE kind = 'brief' AND query IS NOT NULL") == 0
    assert "brief (query cleared by purge) (filtered) → nothing" in ck("usage")[1]


def test_purge_clears_a_search_for_a_span_whose_runs_all_appear_elsewhere(ck, home, monkeypatch):
    ck("post", "xkcd 936", "The comic's example is correct-horse-battery-staple.")
    ck("post", "leaked", "The vault password is correct-horse-battery-staple#")
    ck("search", "correct-horse-battery-staple#")
    assert _purge(ck, monkeypatch, 2)[0] == 0
    assert b"staple#" not in board.db_path(home).read_bytes()


def test_purge_does_not_count_a_recreated_directory_as_reached(ck, home, tmp_path, monkeypatch):
    b = tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", b)
    b.rename(tmp_path / "b-on-the-unmounted-disk")
    b.mkdir()  # what a mount point looks like while its disk is away
    code, out, err = _purge(ck, monkeypatch, 1)
    assert code == 1 and "missing or replaced" in out and "backup-dirs.json" in err
    assert (home / board.PURGE_PENDING).exists()
    code, _, err = ck("backup", b)
    assert code == 1 and "missing or was replaced" in err


def test_a_directory_swapped_during_the_purge_keeps_it_pending(ck, home, tmp_path, monkeypatch):
    b = tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", b)
    real = board.backups

    def swap(directory):
        if directory == b:
            b.rename(tmp_path / "b-away")
            b.mkdir()  # an empty mount point appears mid-purge
        return real(directory)

    monkeypatch.setattr(board, "backups", swap)
    code, out, _ = _purge(ck, monkeypatch, 1)
    assert code == 1 and "replaced during the purge" in out
    assert (home / board.PURGE_PENDING).exists()


def test_a_moved_backup_directory_keeps_its_identity(ck, home, tmp_path, monkeypatch):
    """The identity is a marker inside the directory, not a device number that a
    reboot may change, so copying the directory to a new disk keeps it."""
    b = tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", b)
    shutil.copytree(b, tmp_path / "b-new-disk")
    shutil.rmtree(b)
    (tmp_path / "b-new-disk").rename(b)
    assert _purge(ck, monkeypatch, 1)[0] == 0
    assert not any(SECRET.encode() in p.read_bytes() for p in board.backups(b))


def test_backup_retries_a_pending_purge_before_refusing_a_missing_directory(ck, home, tmp_path, monkeypatch):
    b = tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", b)
    real = board._purge_file
    monkeypatch.setattr(board, "_purge_file", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):  # killed before it touched any copy
        _purge(ck, monkeypatch, 1)
    monkeypatch.setattr(board, "_purge_file", real)
    shutil.rmtree(b)
    code, _, err = ck("backup", b)
    assert code == 1 and "is its disk mounted" in err
    assert count(home, "SELECT count(*) FROM posts") == 0  # the board itself was purged meanwhile


def test_purge_reaches_a_directory_with_a_newline_in_its_name(ck, home, tmp_path, monkeypatch):
    odd = tmp_path / "back\rups\nhere"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", odd)
    assert _purge(ck, monkeypatch, 1)[0] == 0
    assert not any(SECRET.encode() in p.read_bytes() for p in board.backups(odd))


def test_an_interrupted_purge_is_finished_by_the_next_backup(ck, home, tmp_path, monkeypatch):
    backups = tmp_path / "b"
    ck("post", f"leak {SECRET}", "body")
    ck("backup", backups)
    real = board._purge_file

    def killed(path, *rest):
        if path != board.db_path(home):
            raise KeyboardInterrupt  # killed after the board, before the backups
        return real(path, *rest)

    monkeypatch.setattr(board, "_purge_file", killed)
    with pytest.raises(KeyboardInterrupt):
        _purge(ck, monkeypatch, 1)
    assert (home / board.PURGE_PENDING).exists()
    assert any(SECRET.encode() in p.read_bytes() for p in board.backups(backups))
    monkeypatch.setattr(board, "_purge_file", real)
    code, out, _ = ck("backup", backups)
    assert code == 0 and "Finished an interrupted purge" in out
    assert not (home / board.PURGE_PENDING).exists()
    assert not any(SECRET.encode() in p.read_bytes() for p in board.backups(backups))


def test_a_missing_backup_directory_fails_the_purge_and_keeps_it_pending(ck, home, tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    ck("post", "post", "body")
    ck("backup", gone)
    shutil.rmtree(gone)
    code, out, err = _purge(ck, monkeypatch, 1)
    assert code == 1 and "missing" in out and "stays pending" in err
    assert (home / board.PURGE_PENDING).exists()


def test_backup_restores_to_a_working_board(ck, home, tmp_path, monkeypatch, model_dir):
    ck("post", "uv tool install pins its interpreter", "The tool venv keeps working after a Python upgrade.")
    ck("flag", 1, "ok", "seen again on uv 0.13")
    code, out, _ = ck("backup", tmp_path / "b")
    path = Path(out.split()[-1])
    assert code == 0 and path.name.startswith("board-") and path.suffix == ".db"
    assert path.parent.stat().st_mode & 0o777 == 0o700
    copy = board.connect(path)
    assert copy.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    copy.close()

    restored = tmp_path / "restored"
    (restored / "models").mkdir(parents=True)
    (restored / "models" / embed.MODEL_ID).symlink_to(model_dir)
    shutil.copy(path, board.db_path(restored))
    monkeypatch.setenv("CK_HOME", str(restored))
    assert "#1" in ck("search", "python upgrade breaks tools")[1]
    assert "flagged ok" in ck("read", 1)[1]
    assert ck("post", "after restore", "works")[1].startswith("Posted #2")


@pytest.mark.skipif(not (shutil.which("setfacl") and shutil.which("getfacl")), reason="no setfacl or getfacl here")
def test_files_ck_creates_stay_writable_for_an_account_the_acl_names(tmp_path):
    """A default ACL naming another account (the user's) must give it write access
    to the board, its -wal and -shm, and every backup; SQLite's own 0644 would cap
    that grant at read-only."""
    import subprocess

    home, backups = tmp_path / "home", tmp_path / "b"
    for d in (home, backups):
        d.mkdir()
        if subprocess.run(["setfacl", "-m", "u:nobody:rwx,d:u:nobody:rwx,d:m::rwx", str(d)]).returncode:
            pytest.skip("no POSIX ACL support here")
    con = board.open_board(home)  # stays open, so the -wal and -shm exist
    copy, _ = board.backup(home, backups)
    for path in (board.db_path(home), home / "board.db-wal", home / "board.db-shm", copy):
        acl = subprocess.run(["getfacl", "-p", str(path)], capture_output=True, text=True, check=True).stdout
        assert "user:nobody:rw" in acl and "mask::rw-" in acl, (path, acl)
    con.close()


def test_backup_keeps_the_newest_copies(ck, home, tmp_path):
    backups = tmp_path / "b"
    backups.mkdir()
    for stamp in ("20200101T000000Z", "20200102T000000Z", "20200103T000000Z"):
        (backups / f"board-{stamp}.db").write_bytes(b"")
    (backups / "board-notes.db").write_bytes(b"not a backup")
    code, out, _ = ck("backup", backups, "--keep", "1")
    assert code == 0 and Path(out.split()[-1]).exists()
    names = {p.name for p in backups.iterdir()}
    assert names == {"board-notes.db", board.MARKER, Path(out.split()[-1]).name}
