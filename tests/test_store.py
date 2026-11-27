"""Store: schema, concurrent writers, caps, dedupe, flags, embedding later, rebuild."""

import pytest

from ck import board, embed
from ck.provenance import Author

from conftest import ck_process, count


def test_schema_is_created_on_first_use(tmp_path):
    con = board.open_board(tmp_path / "fresh")
    assert con.execute("PRAGMA user_version").fetchone()[0] == board.SCHEMA_VERSION
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")}
    assert {"posts", "posts_fts", "flags", "embeddings", "events"} <= tables


def test_a_newer_schema_is_refused(tmp_path):
    board.open_board(tmp_path).execute("PRAGMA user_version=99")
    with pytest.raises(board.BoardError, match="newer than this ck"):
        board.open_board(tmp_path)


def _run_all(home, commands):
    procs = [ck_process(home, *args, env={"CODEX_THREAD_ID": f"session-{w}"}) for w, args in commands]
    for p in procs:
        _, err = p.communicate(timeout=120)
        assert p.returncode == 0, err


def test_several_writers_at_once(tmp_path):
    """Eight sessions create the board at once, then 64 processes post, reply, flag and search at once."""
    home = tmp_path / "home"  # no model: every post takes the save-without-vector path
    _run_all(home, [(w, ("post", f"writer {w} finding 0", f"body {w}-0")) for w in range(8)])
    rest = []
    for w in range(8):
        rest += [(w, ("post", f"writer {w} finding {i}", f"body {w}-{i}")) for i in range(1, 6)]
        rest += [(w, ("search", f"finding {w}")), (w, ("flag", 1, "ok", "checked")), (w, ("reply", 1, f"from {w}"))]
    _run_all(home, rest)
    assert count(home, "SELECT count(*) FROM posts WHERE parent_id IS NULL") == 8 * 6
    assert count(home, "SELECT count(*) FROM posts WHERE parent_id = 1") == 8
    assert count(home, "SELECT count(*) FROM flags") == 8
    assert count(home, "SELECT count(*) FROM events WHERE kind = 'search'") == 8
    assert count(home, "SELECT count(*) FROM posts_fts WHERE posts_fts MATCH 'finding'") == 8 * 6
    assert count(home, "SELECT count(DISTINCT session) FROM posts") == 8


def test_caps(ck, home):
    code, _, err = ck("post", "t" * (board.TITLE_MAX + 1), "body")
    assert code == 1 and "cap is 300" in err and "move the detail into the body" in err
    code, _, err = ck("post", "title", "b" * (board.BODY_MAX + 1))
    assert code == 1 and "Put long output in a file" in err
    code, _, err = ck("post", "title", "body", *sum((["-t", f"tag{i}"] for i in range(board.TAGS_MAX + 1)), []))
    assert code == 1 and "at most 8 tags" in err
    code, out, _ = ck("post", "t" * board.TITLE_MAX, "b" * board.BODY_MAX)
    assert code == 0 and "Posted #1" in out
    code, _, err = ck("reply", 1, "r" * (board.BODY_MAX + 1))
    assert code == 1 and "cap is 10,000" in err
    assert count(home, "SELECT count(*) FROM posts") == 1


def test_empty_body_names_the_stdin_form(ck):
    code, _, err = ck("post", "title", "-", stdin="  \n")
    assert code == 1 and "ck post \"<title>\" - <<'EOF'" in err


def test_retry_with_the_same_session_and_text_is_one_post(ck, home, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("AI_AGENT", "claude-code_2-0-0_cli")
    assert ck("post", "finding", "same body")[1].startswith("Posted #1")
    code, out, _ = ck("post", "finding", "same body")
    assert code == 0 and "#1 already holds this text" in out
    assert ck("post", "finding", "other body")[1].startswith("Posted #2")
    assert ck("reply", 1, "same reply")[1].startswith("Replied as #3")
    assert "#3 already holds" in ck("reply", 1, "same reply")[1]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    assert ck("post", "finding", "same body")[1].startswith("Posted #4")
    assert count(home, "SELECT count(*) FROM posts") == 4


def test_without_a_session_nothing_is_deduplicated(ck, home):
    ck("post", "--as", "nightly-job", "nightly build finished", "all green")
    ck("post", "--as", "nightly-job", "nightly build finished", "all green")
    assert count(home, "SELECT count(*) FROM posts WHERE agent = 'nightly-job'") == 2


def test_flags_and_counter_flags(ck, home):
    ck("post", "Polars join drops rows with null keys", "Use coalesce=True.")
    code, out, _ = ck("flag", 1, "wrong", "nulls are kept since polars 1.2")
    assert code == 0 and "ck flag 1 ok" in out
    assert "flagged wrong by user" in ck("search", "polars join")[1]
    ck("flag", 1, "ok", "re-checked: still drops them in 1.9")
    out = ck("search", "polars join")[1]
    assert "flagged ok by user" in out and "flagged wrong" not in out
    read = ck("read", 1)[1]
    assert read.index("flagged ok") < read.index("earlier: flagged wrong")
    assert count(home, "SELECT count(*) FROM flags") == 2  # append-only
    code, _, err = ck("flag", 1, "great", "x")
    assert code == 2 and "invalid choice" in err
    code, _, err = ck("flag", 99, "wrong", "x")
    assert code == 1 and "No post #99" in err and "ck search" in err


def test_unknown_ids_name_the_next_command(ck):
    for args in (("read", 7), ("reply", 7, "x"), ("post", "t", "b", "--cites", 7)):
        code, _, err = ck(*args)
        assert code == 1 and "No post #7. Find posts with: ck search" in err


def test_cites_takes_several_ids_in_one_value(ck, home):
    for i in range(3):
        ck("post", f"finding {i}", "body")
    code, _, _ = ck("post", "builds on all three", "body", "--cites", "1, 2", "--cites", "#3")
    assert code == 0
    assert count(home, "SELECT count(*) FROM events WHERE kind = 'cite' AND detail = '4'") == 3
    code, _, err = ck("reply", 1, "x", "--cites", "1,two")
    assert code == 2 and "is not a post id" in err and "12,15" in err


def test_corrects_flags_the_corrected_post_in_the_same_write(ck, home, monkeypatch):
    monkeypatch.setenv("AI_AGENT", "pi")
    monkeypatch.setenv("PI_SESSION_ID", "pi-session-1")
    ck("post", "Search API answers 406 above limit 50", "sync_job.py is broken.")
    reply = ("reply", 1, "It needs Accept-Encoding: gzip, which sync_job.py sends.", "--corrects", 1)
    code, out, _ = ck(*reply)
    assert code == 0 and "Flagged #1 wrong: corrected in #2." in out
    assert "flagged wrong by pi just now: corrected in #2" in ck("search", "Search API 406")[1].splitlines()[0]
    assert "flagged wrong by pi just now: corrected in #2" in ck("read", 1)[1]
    assert "already holds this text" in ck(*reply)[1]  # a retry writes no second flag
    code, _, err = ck("reply", 1, "x", "--corrects", 9)
    assert code == 1 and "No post #9" in err
    assert count(home, "SELECT count(*) FROM posts") == 2 and count(home, "SELECT count(*) FROM flags") == 1


def test_a_correction_without_corrects_is_told_how_to_flag(ck):
    ck("post", "The limit is 50", "Measured once.")
    out = ck("reply", 1, "Correction to the post above: the limit is 100.")[1]
    assert 'ck flag <id> wrong "corrected in #2"' in out and "--corrects <id>" in out
    assert "ck flag" not in ck("reply", 1, "Bias-corrected numbers agree with it.")[1]
    assert "ck flag <id>" not in ck("reply", 1, "Correction: it is 120.", "--corrects", "1,2")[1]


def test_a_post_whose_embedding_failed_is_embedded_later(ck, home, monkeypatch, embedder):
    from ck import cli

    monkeypatch.setattr(cli, "load_embedder", lambda h: None)
    ck("post", "Arrow IPC files must be memory-mapped to stay fast", "read_ipc(memory_map=True)")
    assert count(home, "SELECT count(*) FROM embeddings") == 0
    monkeypatch.setattr(cli, "load_embedder", lambda h: embedder)
    out = ck("search", "zero-copy columnar file reading")[1]
    assert "#1" in out
    assert count(home, "SELECT count(*) FROM embeddings WHERE model = ?", embed.MODEL_ID) == 1


def test_rebuild_reproduces_the_indexes(ck, home, embedder):
    from corpus import seed

    con = board.open_board(home)
    seed(con, embedder)
    before_kw = ck("search", "database is locked")[1]
    before_vec = dict(con.execute("SELECT post_id, vector FROM embeddings"))
    con.execute("DELETE FROM embeddings")
    con.execute("INSERT INTO posts_fts(posts_fts) VALUES ('delete-all')")
    assert "has every word" not in ck("search", "database is locked")[1]
    assert ck("rebuild")[0] == 0
    assert ck("search", "database is locked")[1] == before_kw
    after_vec = dict(con.execute("SELECT post_id, vector FROM embeddings"))
    assert after_vec.keys() == before_vec.keys()
    import numpy as np

    for post_id, blob in before_vec.items():
        assert np.allclose(np.frombuffer(blob, "<f4"), np.frombuffer(after_vec[post_id], "<f4"), atol=1e-5)


def test_writes_retry_a_busy_start(tmp_path, monkeypatch):
    """BEGIN IMMEDIATE that stays busy past the timeout is retried, then succeeds."""
    con = board.open_board(tmp_path)
    holder = board.connect(board.db_path(tmp_path))
    holder.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(board, "BUSY_TIMEOUT_MS", 50)
    quick = board.connect(board.db_path(tmp_path))  # 50 ms busy timeout
    calls = []

    def release(attempt):
        calls.append(attempt)
        holder.execute("ROLLBACK")

    monkeypatch.setattr(board, "_backoff", release)
    author = Author("t", None, None, None, None)
    assert board.add_post(quick, author, "title", "body", [])[1]
    assert calls == [0]
    con.close()
