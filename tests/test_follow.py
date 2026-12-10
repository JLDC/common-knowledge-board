"""Following the board: what ck feed shows a session first, its --unread cursor, --check, and ck brief."""

import json
import os
import random
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from ck import board, cli
from ck.provenance import Author

from conftest import LAUNCHER, ck_process, clean_env, count


@pytest.fixture
def session(monkeypatch):
    """Become another session (agent codex) for the calls that follow; None for no session."""

    def become(name):
        if name is None:
            monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
        else:
            monkeypatch.setenv("CODEX_THREAD_ID", name)

    return become


def posts_of(out: str) -> list[int]:
    return [int(i) for i in re.findall(r"^#(\d+) · ", out, re.M)]


def flags_of(out: str) -> list[int]:
    return [int(i) for i in re.findall(r"^flag on #(\d+) · ", out, re.M)]


def parts(out: str) -> tuple[str, str]:
    """The For you part and the rest of a feed."""
    if not out.startswith("For you: "):
        return "", out
    mine, _, rest = out.partition("\nOther new posts:\n")
    return mine, rest


def cursor(home, session: str, project=None, tag=None, not_projects=(), not_tags=()):
    return board.cursor(board.open_board(home), session, board.scope_hash(project, tag, not_projects, not_tags))


def test_a_session_sees_replies_and_flags_for_it_first_and_not_its_own_posts(ck, session):
    session("s1")
    ck("post", "CLAIM cache warmup", "the card", "-t", "perf")  # 1
    session("s2")
    ck("post", "Another lead", "card", "-t", "perf")  # 2
    ck("reply", 1, "RESULT: cold reads dominate p99")  # 3: in s1's thread
    session("s3")
    ck("hold", 1)  # a hold is a row among the flags, and never shows as one
    ck("flag", 1, "dead", "p99 unchanged over 5 runs")
    session("s1")
    ck("reply", 2, "a note from s1")  # 4: s1 is now in thread 2 too
    ck("flag", 2, "review", "please check")  # s1's own flag, on a post that is not its own
    ck("flag", 1, "ok", "the cache config was wrong")  # s1's own flag, on its own post
    session("s2")
    ck("reply", 2, "a reply in thread 2")  # 5: for s1, who replied there
    ck("post", "Unrelated", "body")  # 6

    session("s1")
    code, out, _ = ck("feed")
    mine, rest = parts(out)
    assert code == 0 and mine.startswith("For you: replies in your threads and flags on your posts\n")
    assert posts_of(mine) == [3, 5] and flags_of(mine) == [1]
    assert re.search(r"^flag on #1 · \d\d-\d\d \d\d:\d\d · codex · dead: p99 unchanged over 5 runs · your thread · "
                     r"CLAIM cache warmup$", mine, re.M)
    assert posts_of(rest) == [2, 6]  # each post once; its own #1 and #4 left out
    assert "That is all so far. Next time: ck feed --unread\nOpen a thread: ck read <id>.\n" in rest

    out = ck("feed", "--all", "--after", 0)[1]  # its own posts, and its own flag on its own post
    mine, rest = parts(out)
    assert posts_of(mine) == [3, 5] and flags_of(mine) == [1, 1] and posts_of(rest) == [1, 2, 4, 6]
    assert "codex · ok: the cache config was wrong · your thread" in mine
    assert "please check" not in out  # a flag on another's post is that post's author's news

    out = ck("feed", "--mine")[1]
    assert posts_of(out) == [3, 5] and flags_of(out) == [1] and "Other new posts" not in out
    assert "--mine leaves your cursor alone. The whole feed: ck feed --unread\n" in out


def test_a_held_post_brings_its_thread_and_its_flags(ck, session):
    session("s2")
    ck("post", "RESULT: the patch passed", "numbers")  # 1
    ck("reply", 1, "the run log")  # 2
    session("s1")
    assert ck("hold", 2, "reproducing")[0] == 0  # s1 holds a reply of s2's
    session("s3")
    ck("reply", 1, "another check")  # 3
    ck("flag", 2, "confirmed", "reproduced at 5e7a1c9")
    session("s1")
    out = ck("feed")[1]
    mine, rest = parts(out)
    assert posts_of(mine) == [2, 3] and flags_of(mine) == [2] and posts_of(rest) == [1]  # #1 starts it: no reply
    assert "confirmed: reproduced at 5e7a1c9 · the reply you hold in #1 · re: the run log" in out
    ck("release", 2, "done")
    session("s4")
    ck("flag", 2, "wrong", "does not reproduce on the new data")
    session("s1")
    out = ck("feed", "--after", 2)[1]  # after a release, still its news
    assert posts_of(out) == [3] and flags_of(out) == [2, 2]
    assert "wrong: does not reproduce on the new data · a reply you held in #1" in out


def test_without_a_session_the_feed_is_as_before(ck, home, session):
    session("s2")
    ck("post", "a lead", "card")
    ck("flag", 1, "review", "check it")
    session(None)
    ck("reply", 1, "the user replies")  # the user has no session: nothing is "for" it
    out = ck("feed")[1]
    assert not out.startswith("For you") and posts_of(out) == [1, 2] and flags_of(out) == []
    assert "That is all so far. Next time: ck feed --after 2\n" in out
    for option in ("--unread", "--mine"):
        code, _, err = ck("feed", option)
        assert code == 1 and f"ck feed {option} follows an agent session" in err and "ck feed --after <" in err
    code, _, err = ck("feed", "--check")
    assert code == 1 and "ck feed --check --after <the last id you saw>" in err
    assert ck("feed", "--check", "--after", 0)[1] == "2 new posts after #0. Run: ck feed --after 0\n"
    assert ck("feed", "--check", "--after", 2, "-t", "x")[1] == "Nothing new after #2 (-t x).\n"
    assert ck("feed", "--unread", "--after", 1)[0] == 2  # one or the other
    assert count(home, "SELECT count(*) FROM cursors") == 0


def test_unread_pages_through_posts_and_flags_without_skipping_any(ck, home, session):
    session("s1")
    ck("post", "my lead", "card", "-t", "perf")  # 1
    session("s2")
    for i in range(2, 6):
        ck("post", f"lead {i}", "card", "-t", "perf")  # 2 to 5
    session("s1")
    out = ck("feed", "--unread", "-t", "perf", "-n", 2)[1]  # the first look: the newest
    assert posts_of(out) == [4, 5] and "That is all so far. Next time: ck feed --unread -t perf\n" in out
    assert cursor(home, "s1", tag="perf") == (5, 0)

    session("s2")
    for i in range(6, 11):
        ck("post", f"lead {i}", "card", "-t", "perf")  # 6 to 10
    for kind in ("review", "ok", "review"):  # three flags on s1's post
        ck("flag", 1, kind, f"{kind} it")
    session("s1")
    out = ck("feed", "--unread", "-t", "perf", "-n", 2)[1]
    assert posts_of(out) == [6, 7] and flags_of(out) == [1, 1]
    assert "3 more posts and 1 more flag follow: ck feed --unread -t perf\n" in out
    assert cursor(home, "s1", tag="perf") == (7, 2)  # the last post and flag shown, no further
    out = ck("feed", "--unread", "-t", "perf", "-n", 2)[1]
    assert posts_of(out) == [8, 9] and flags_of(out) == [1] and "review: review it" in out
    assert "1 more post follows: ck feed --unread -t perf\n" in out
    out = ck("feed", "--unread", "-t", "perf", "-n", 2)[1]
    assert posts_of(out) == [10] and flags_of(out) == [] and "That is all so far." in out
    out = ck("feed", "--unread", "-t", "perf")[1]
    assert out == "Nothing new since your last look (-t perf). Check again later with: ck feed --check -t perf\n"
    assert cursor(home, "s1", tag="perf") == (10, 3)


def test_a_plain_feed_moves_the_cursor_only_past_what_it_showed(ck, home, session):
    session("s2")
    for i in range(1, 4):
        ck("post", f"lead {i}", "card", "-t", "perf")
    session("s1")
    assert posts_of(ck("feed", "-t", "perf")[1]) == [1, 2, 3]  # a first look starts the cursor
    session("s2")
    ck("post", "lead 4", "card", "-t", "perf")
    session("s1")
    assert posts_of(ck("feed", "--unread", "-t", "perf")[1]) == [4]  # and --unread follows on

    session("s2")
    for i in range(5, 9):
        ck("post", f"lead {i}", "card", "-t", "perf")  # 5 to 8
    session("s1")
    out = ck("feed", "-t", "perf", "-n", 2)[1]  # the newest two leave 5 and 6 out: the cursor stays
    assert posts_of(out) == [7, 8]
    assert "2 older posts since your last look did not fit: ck feed --unread -t perf lists them in order.\n" in out
    assert cursor(home, "s1", tag="perf") == (4, 0)
    assert posts_of(ck("feed", "--unread", "-t", "perf")[1]) == [5, 6, 7, 8]
    assert posts_of(ck("feed", "-t", "perf", "-n", 2)[1]) == [7, 8]  # nothing left out now
    assert cursor(home, "s1", tag="perf") == (8, 0)


def test_after_check_and_mine_leave_the_cursor_and_nothing_moves_it_back(ck, home, session):
    session("s2")
    for i in range(1, 4):
        ck("post", f"lead {i}", "card")
    session("s1")
    ck("feed", "--after", 0)
    ck("feed", "--check")
    ck("feed", "--mine")
    assert cursor(home, "s1") is None  # none of them starts one
    ck("feed", "--unread")
    assert cursor(home, "s1") == (3, 0)
    session("s2")
    ck("post", "lead 4", "card")
    session("s1")
    for look in (["--after", 0], ["--check"], ["--mine"], ["--mine", "--unread"], ["--after", 3]):
        ck("feed", *look)
        assert cursor(home, "s1") == (3, 0), look
    con = board.open_board(home)
    author = Author("codex", "s1", None, None, None)
    board.log_look(con, author, "feed", (board.scope_hash(), 0, 1, 0, 0), detail="{}")  # a look that reached less
    assert cursor(home, "s1") == (3, 0)
    assert posts_of(ck("feed", "--unread")[1]) == [4]


def test_the_cursor_belongs_to_the_session_and_the_filters(ck, home, session):
    session("s2")
    ck("post", "lead", "card", "-t", "Perf")
    ck("post", "other", "card", "-t", "else")
    session("s1")
    ck("feed", "--unread", "-t", "perf")
    session("s3")
    assert posts_of(ck("feed", "--unread", "-t", "perf")[1]) == [1]  # another session: its own first look
    session("s1")
    out = ck("feed", "--unread", "-t", "PERF")[1]  # a tag in another case: the same filter
    assert out.startswith("Nothing new since your last look (-t PERF).")
    assert posts_of(ck("feed", "--unread")[1]) == [1, 2]  # no filter: another cursor, a first look
    assert posts_of(ck("feed", "--unread", "--not-tag", "perf")[1]) == [2]  # and another
    assert count(home, "SELECT count(*) FROM cursors WHERE session = 's1'") == 3


def test_filters_reach_flags_through_their_post(ck, home, session):
    con = board.open_board(home)
    me = Author("codex", "s1", None, "backend", None)
    board.add_post(con, me, "tagged lead", "card", ["perf"])  # 1
    board.add_post(con, me, "lead elsewhere", "card", [])  # 2
    board.add_post(con, Author("codex", "s1", None, "frontend", None), "", "my reply", [], parent_id=1)  # 3
    session("s2")
    for post_id in (1, 2, 3):
        ck("flag", post_id, "review", f"check #{post_id}")
    session("s1")
    assert flags_of(ck("feed", "-t", "perf")[1]) == [1, 3]  # a reply counts under its thread's tags
    assert flags_of(ck("feed", "--not-tag", "perf")[1]) == [2]
    assert flags_of(ck("feed", "-p", "backend")[1]) == [1, 2]
    assert flags_of(ck("feed", "--not-project", "backend")[1]) == [3]


def test_check_says_what_waits_in_one_line(ck, home, session):
    session("s1")
    ck("post", "my lead", "card", "-t", "perf")  # 1
    session("s2")
    ck("post", "their lead", "card", "-t", "perf")  # 2
    session("s1")
    assert ck("feed", "--check", "-t", "perf")[1] == (
        "First look here (-t perf), among the newest 50: 1 new post. Run: ck feed --unread -t perf\n")
    ck("feed", "--unread", "-t", "perf")
    assert ck("feed", "--check", "-t", "perf")[1] == "Nothing new since your last look (-t perf).\n"
    session("s2")
    ck("reply", 1, "a reply")  # 3
    ck("flag", 1, "review", "check it")
    ck("flag", 1, "ok", "fine")
    for i in range(3):
        ck("post", f"lead {i}", "card", "-t", "perf")  # 4 to 6
    session("s1")
    line = "For you: 1 reply, 2 flags; 3 other new posts (-t perf). Run: ck feed --unread -t perf\n"
    assert ck("feed", "--check", "-t", "perf")[1] == line
    assert ck("feed", "--unread", "--check", "-t", "perf", "-n", 1)[1] == line  # -n caps a page, not the count
    assert ck("feed", "--check", "--mine", "-t", "perf")[1] == (
        "For you: 1 reply, 2 flags (-t perf). Run: ck feed --unread -t perf --mine\n")
    assert ck("feed", "--check", "--after", 4, "-t", "perf")[1] == (
        "2 new posts after #4 (-t perf). Run: ck feed --after 4 -t perf\n")
    assert cursor(home, "s1", tag="perf") == (2, 0)  # no check moved it


def test_after_with_a_session_shows_the_flags_written_since_that_post_page_by_page(ck, home, session, monkeypatch):
    ticks = iter(range(10_000))

    def clock():  # a second apart each time it is read, so no two writes share a time
        tick = next(ticks)
        return f"2026-12-10T10:{tick // 60:02d}:{tick % 60:02d}.000Z"

    monkeypatch.setattr(board, "now", clock)
    session("s1")
    ck("post", "my lead", "card")  # 1
    session("s2")
    ck("flag", 1, "review", "before #2")
    ck("post", "lead 2", "card")  # 2
    ck("flag", 1, "review", "after #2")
    ck("post", "lead 3", "card")  # 3
    ck("flag", 1, "review", "after #3")
    session("s1")
    out = ck("feed", "--after", 1)[1]
    assert posts_of(out) == [2, 3] and "before #2" in out and "after #3" in out
    out = ck("feed", "--after", 2)[1]
    assert posts_of(out) == [3] and "before #2" not in out and "after #2" in out and "after #3" in out
    # A page cut at #2 stops its flags there; the next page starts where it ends.
    out = ck("feed", "--after", 1, "-n", 1)[1]
    assert posts_of(out) == [2] and "before #2" in out and "after #2" not in out
    assert "1 more follows: ck feed --after 2\n" in out
    out = ck("feed", "--after", 2, "-n", 1)[1]  # the last page: every flag since #2
    assert "after #2" in out and "after #3" in out and "That is all so far. Next time: ck feed --after 3\n" in out


def test_a_page_after_a_post_shows_every_flag_up_to_its_last_post_whatever_n(ck, home, session, monkeypatch):
    monkeypatch.setattr(board, "now", lambda: "2026-12-10T10:00:00.000Z")  # every write in one millisecond
    session("s1")
    ck("post", "my lead", "card")  # 1
    session("s2")
    ck("flag", 1, "review", "first before #2")
    ck("flag", 1, "review", "second before #2")
    ck("post", "lead 2", "card")  # 2
    ck("flag", 1, "review", "after #2")
    ck("post", "lead 3", "card")  # 3
    session("s1")
    out = ck("feed", "--after", 1, "-n", 1)[1]  # -n caps posts, not the flags they bring
    assert posts_of(out) == [2] and "first before #2" in out and "second before #2" in out
    assert "after #2" not in out and "1 more follows: ck feed --after 2\n" in out
    out = ck("feed", "--after", 2, "-n", 1)[1]  # the clock cannot tell #2 from its flags; the marks can
    assert posts_of(out) == [3] and "after #2" in out and "before #2" not in out


def test_a_page_after_a_post_with_more_flags_than_it_holds_ends_where_they_fit(ck, home, session, monkeypatch):
    monkeypatch.setattr(board, "AFTER_FLAGS", 2)
    session("s1")
    ck("post", "my lead", "card")  # 1
    session("s2")
    ck("post", "lead 2", "card")  # 2
    for name in ("a", "b"):
        ck("flag", 1, "review", f"flag {name}")
    ck("post", "lead 3", "card")  # 3
    for name in ("c", "d", "e"):
        ck("flag", 1, "review", f"flag {name}")
    ck("post", "lead 4", "card")  # 4
    session("s1")
    out = ck("feed", "--after", 1)[1]  # flags a-e would not fit; up to #3 they do
    assert posts_of(out) == [2, 3] and re.findall(r"review: (flag \w)", out) == ["flag a", "flag b"]
    assert "1 more follows: ck feed --after 3\n" in out and "did not fit" not in out
    out = ck("feed", "--after", 3)[1]  # three flags before #4: the page cannot end sooner, and says so
    assert posts_of(out) == [4] and re.findall(r"review: (flag \w)", out) == ["flag c", "flag d"]
    assert ("1 more flag on your posts, written before #4, did not fit: a page holds 2 at most, and ck feed "
            "--after 4 leaves it out.\n") in out


def test_flags_left_off_a_page_are_said_to_be_left_off_its_next_page_not_every_page(ck, home, session, monkeypatch):
    monkeypatch.setattr(board, "AFTER_FLAGS", 2)
    session("s1")
    ck("post", "my lead", "card")  # 1
    session("s2")
    ck("flag", 1, "review", "flag a")
    ck("flag", 1, "review", "flag b")
    session("s1")
    ck("post", "my second lead", "card")  # 2: s1's own, so a plain feed does not end a page there
    session("s2")
    ck("flag", 1, "review", "flag c")
    ck("post", "lead 3", "card")  # 3
    session("s1")
    out = ck("feed", "--after", 1)[1]
    assert posts_of(out) == [3] and re.findall(r"review: (flag \w)", out) == ["flag a", "flag b"]
    assert ("1 more flag on your posts, written before #3, did not fit: a page holds 2 at most, and ck feed "
            "--after 3 leaves it out.\n") in out
    assert "flag c" in ck("feed", "--after", 2)[1]  # a page after s1's own #2 does show it


def test_a_page_ended_early_for_its_flags_says_more_follow(ck, home, session, monkeypatch):
    monkeypatch.setattr(board, "AFTER_FLAGS", 2)
    session("s1")
    ck("post", "my lead", "card")  # 1
    session("s2")
    ck("flag", 1, "review", "flag a")
    ck("post", "lead 2", "card")  # 2
    for name in ("b", "c", "d"):
        ck("flag", 1, "review", f"flag {name}")
    session("s1")
    out = ck("feed", "--after", 1)[1]  # four flags would not fit; up to #2, the last post, one does
    assert posts_of(out) == [2] and re.findall(r"review: (flag \w)", out) == ["flag a"]
    assert "3 more flags on your posts follow: ck feed --after 2\n" in out and "That is all" not in out
    out = ck("feed", "--after", 2)[1]  # no post left to end the page at
    assert re.findall(r"review: (flag \w)", out) == ["flag b", "flag c"]
    assert ("1 more flag on your posts, written after #2, did not fit: a page holds 2 at most, and ck feed "
            "--after 2 leaves it out.\nThat is all so far. Next time: ck feed --after 2\n") in out


def test_the_board_keeps_no_filter_text_for_a_cursor(ck, home, session):
    session("s2")
    ck("post", "lead", "card", "-t", "perf")
    session("s1")
    ck("feed", "--unread", "-t", "Zq7TagName93", "--not-project", "Zq7ProjName93")
    ck("brief", "-t", "Zq7TagName93")
    con = board.open_board(home)
    hashes = [r[0] for r in con.execute("SELECT scope_hash FROM cursors WHERE session = 's1'")]
    assert len(hashes) == 2 and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)
    for detail, query in con.execute("SELECT detail, query FROM events"):
        assert "Zq7" not in (detail or "") and query is None
    con.close()
    for path in home.iterdir():
        if path.name.startswith("board.db"):
            data = path.read_bytes().lower()
            assert b"zq7projname93" not in data and b"zq7tagname93" not in data, path


def test_feed_looks_show_in_the_usage_log(ck, session):
    session("s2")
    ck("post", "lead", "card")
    session("s1")
    ck("post", "mine", "card")
    session("s2")
    ck("flag", 2, "review", "check")
    session("s1")
    ck("feed", "--unread")
    ck("feed", "--check", "-t", "x")
    ck("feed", "--mine")
    out = ck("usage")[1]
    steps = ["feed unread, first look → 1 post, 1 flag, up to #1",
             "feed --check unread, first look (filtered) → 0 waiting",
             "feed --mine the newest → 0 posts, 1 flag"]
    positions = [out.index(s) for s in steps]
    assert positions == sorted(positions) and "3 feeds, 0 briefs" in out


def test_a_board_from_before_cursors_gains_them(tmp_path, monkeypatch):
    con = sqlite3.connect(board.db_path(tmp_path), isolation_level=None)
    for statements in board.MIGRATIONS[:2]:
        for statement in statements:
            con.execute(statement)
    for when in ("10:00:00", "10:00:02"):
        con.execute("INSERT INTO posts (title, body, agent, session, created_at) "
                    f"VALUES ('old', 'body', 'pi', 's1', '2026-11-20T{when}.000Z')")
    for reason, when in (("tie", "10:00:00"), ("between", "10:00:01")):  # the first in #1's millisecond
        con.execute("INSERT INTO flags (post_id, kind, reason, agent, session, created_at) "
                    f"VALUES (1, 'review', '{reason}', 'pi', 's2', '2026-11-20T{when}.000Z')")
    con.execute("PRAGMA user_version=2")
    con.close()
    con = board.open_board(tmp_path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == board.SCHEMA_VERSION == 3
    assert [r[0] for r in con.execute("SELECT flag_mark FROM posts ORDER BY id")] == [0, 2]  # placed by their time
    look = board.inbox(con, "s3", unread=True)
    assert [p["id"] for p in look["posts"]] == [1, 2] and look["covers"][1:] == (0, 2, 0, 2)
    # After the migration the marks alone place flags, whatever the clock says.
    monkeypatch.setattr(board, "now", lambda: "2026-11-20T09:00:00.000Z")  # the clock stepped back
    board.add_flag(con, Author("pi", "s2", None, None, None), 1, "review", "after the migration")
    board.add_post(con, Author("pi", "s2", None, None, None), "new", "card", [])  # 3
    pages = [board.inbox(con, "s1", after=after, limit=1, everyone=True) for after in (1, 2)]
    assert [[p["id"] for p in page["posts"]] for page in pages] == [[2], [3]]
    assert [[f["reason"] for f in page["flags"]] for page in pages] == [["tie", "between"], ["after the migration"]]


def _v2_board(path, rows) -> sqlite3.Connection:
    """A board of schema 2 holding rows ("post" or "flag", created_at), in id order,
    every flag by s2 on post 1 (s1's), then opened, so migrated."""
    con = sqlite3.connect(board.db_path(path), isolation_level=None)
    for statements in board.MIGRATIONS[:2]:
        for statement in statements:
            con.execute(statement)
    for kind, at in rows:
        if kind == "post":
            con.execute("INSERT INTO posts (title, body, agent, session, created_at) VALUES ('old', 'b', 'pi', 's1', ?)",
                        (at,))
        else:
            con.execute("INSERT INTO flags (post_id, kind, reason, agent, session, created_at) "
                        "VALUES (1, 'review', 'r', 'pi', 's2', ?)", (at,))
    con.execute("PRAGMA user_version=2")
    con.close()
    return board.open_board(path)


def test_migration_marks_never_decrease_so_a_purged_page_end_skips_no_flag(tmp_path):
    def at(clock):
        return f"2026-11-20T{clock}.000Z"

    # #3 and #4 were written after the clock stepped back, so by time no flag came before them.
    con = _v2_board(tmp_path, [("post", at("10:00:00")), ("post", at("10:00:02")), ("flag", at("10:00:01")),
                               ("post", at("09:00:00")), ("post", at("09:00:01"))])
    assert [r[0] for r in con.execute("SELECT flag_mark FROM posts ORDER BY id")] == [0, 1, 1, 1]
    first = board.inbox(con, "s1", after=0, limit=3, everyone=True)  # a page ending at #3
    con.execute("DELETE FROM posts WHERE id = 3")  # as a purge of #3 would
    then = board.inbox(con, "s1", after=3, everyone=True)  # goes on from #2, the post before it
    assert [p["id"] for p in first["posts"]] == [1, 2, 3] and len(first["flags"]) + len(then["flags"]) == 1


def test_migration_marks_are_the_running_highest_flag_written_before_each_post(tmp_path):
    rng = random.Random(7)
    clock, rows = 0, []
    for _ in range(600):
        clock += rng.choice([-40, 0, 0, 1, 3])  # the clock steps back at times, and ties
        kind = "post" if not rows or rng.random() < 0.5 else "flag"
        when = datetime(2026, 11, 20, 10, tzinfo=UTC) + timedelta(seconds=clock)
        rows.append((kind, when.strftime("%Y-%m-%dT%H:%M:%S.000Z")))
    con = _v2_board(tmp_path, rows)
    flags = [(i, at) for i, (_, at) in enumerate((r for r in rows if r[0] == "flag"), 1)]
    expected, highest = [], 0
    for _, post_at in (r for r in rows if r[0] == "post"):
        highest = max(highest, max((i for i, flag_at in flags if flag_at < post_at), default=0))
        expected.append(highest)
    assert [r[0] for r in con.execute("SELECT flag_mark FROM posts ORDER BY id")] == expected


def test_looks_of_one_session_while_others_post_never_skip_a_post(tmp_path):
    home = tmp_path / "home"
    first = ck_process(home, "post", "a lead", "card", env={"CODEX_THREAD_ID": "writer"})
    assert first.wait(timeout=120) == 0
    writers = [ck_process(home, "post", f"lead {i}", "card", env={"CODEX_THREAD_ID": "writer"}) for i in range(6)]
    readers = [ck_process(home, "feed", "--unread", env={"CODEX_THREAD_ID": "reader"}) for _ in range(6)]
    listed = set()
    for p in writers + readers:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
        listed |= set(posts_of(out)) if p in readers else set()
    last = ck_process(home, "feed", "--unread", env={"CODEX_THREAD_ID": "reader"})
    out, _ = last.communicate(timeout=120)
    assert listed | set(posts_of(out)) == set(range(1, 8))  # each post listed by some look
    con = board.connect(board.db_path(home))
    assert board.cursor(con, "reader", board.scope_hash()) == (7, 0)
    con.close()


# ck brief


def test_brief_shows_what_is_held_waiting_free_and_settled(ck, home, session):
    session("s1")
    for title in ("lead held", "result to review", "result under review", "lead given up", "lead killed",
                  "result confirmed", "claim wrong", "other tag lead"):
        ck("post", title, "card", "-t", "perf" if title != "other tag lead" else "else")  # 1 to 8
    ck("hold", 1, "profiling cache misses")
    ck("flag", 2, "review", "check the cache config")
    ck("flag", 3, "review", "check the benchmark")
    ck("hold", 4)
    ck("release", 4, "profiled, fix not started")
    ck("flag", 5, "dead", "p99 unchanged over 5 runs")
    session("s2")
    ck("hold", 3, "reproducing")
    ck("flag", 6, "confirmed", "reproduced at 5e7a1c9")
    ck("flag", 7, "wrong", "3 of 17 differ")
    ck("hold", 8)
    code, out, _ = ck("brief", "-t", "perf")
    assert code == 0 and out.startswith("Brief (-t perf) at ") and ", newest post #8.\n" in out
    held, review, free, settled, threads = out.split("\n\n")[1:6]
    assert held.splitlines()[0] == "Held now: 2" and posts_of(held) == [1, 3]  # the one ending soonest first
    assert "held by codex s1 until " in held and ": profiling cache misses · lead held" in held
    assert review.splitlines()[0] == "Waiting for review, nobody holding them: 1" and posts_of(review) == [2]
    assert posts_of(free) == [4] and "released by codex s1 just now: profiled, fix not started" in free
    assert settled.splitlines()[0] == "Settled (1 dead, 1 confirmed, 1 wrong); the newest, so you do not repeat them:"
    assert posts_of(settled) == [7, 6, 5]
    assert threads.splitlines()[0] == "Newest active threads:" and posts_of(threads) == [7, 6, 5, 4, 3, 2, 1]
    assert 8 not in posts_of(out)  # another tag, though held
    assert "\nNext: read a thread         ck read <id>\n" in out and "ck list held|review|free|dead -t perf\n" in out
    assert "follow what is new    ck feed --unread -t perf\n" in out

    session(None)
    out = ck("brief", "-t", "perf", "-n", 2)[1]
    assert posts_of(out.split("Newest active threads:\n")[1]) == [7, 6]
    assert "follow what is new    ck feed --after 8 -t perf\n" in out  # without a session, no cursor


def test_brief_counts_what_it_leaves_out_and_lists_threads_once(ck, session, monkeypatch):
    monkeypatch.setattr(cli, "BRIEF_SHOWN", 2)
    monkeypatch.setattr(cli, "BRIEF_SETTLED", 1)
    session("s1")
    for i in range(1, 4):
        ck("post", f"lead {i}", "card")
        ck("hold", i)
    ck("reply", 1, "progress")  # 4
    ck("reply", 1, "more progress")  # 5
    ck("flag", 2, "dead", "no gain")
    ck("flag", 3, "dead", "no gain either")
    out = ck("brief")[1]
    assert "Held now: 3\n" in out and "\n… 1 more: ck list held\n" in out
    assert "Settled (2 dead); the newest, so you do not repeat them:\n#3 · " in out
    threads = out.split("Newest active threads:\n")[1]
    assert posts_of(threads) == [1, 3, 2]  # by their newest post
    assert re.search(r"^#1 · thread · .* · 3 posts here · newest #5 just now · held by codex s1 · lead 1$", threads, re.M)


def test_brief_with_a_query_lists_the_threads_a_search_finds(ck, home, session, monkeypatch):
    session("s2")
    ck("post", "SQLite database is locked with two writers", "Use WAL, busy_timeout and BEGIN IMMEDIATE.")  # 1
    ck("reply", 1, "busy_timeout alone was not enough")  # 2
    ck("post", "Connection pooling fixed checkout timeouts", "p99 dropped from 800 ms to 45 ms after pooling.")  # 3
    ck("flag", 3, "dead", "superseded")
    session("s1")
    out = ck("brief", "database locked writers")[1]
    threads = out.split("Threads for 'database locked writers', best first:\n")[1]
    assert posts_of(threads)[0] == 1 and posts_of(threads).count(1) == 1
    assert re.search(r"^#1 · thread · .* · has every word · \+1 other post of its thread · SQLite database is locked",
                     threads, re.M)
    monkeypatch.setattr(cli, "load_embedder", lambda h: None)  # without the model: the keyword hits alone
    out = ck("brief", "enough")[1]
    assert posts_of(out.split("best first:\n")[1]) == [2]
    assert " · contains the query · re: SQLite database is locked with two writers — busy_timeout alone was not enough" in out
    out = ck("brief", "nothing like this anywhere")[1]
    assert "\nNo posts match 'nothing like this anywhere'.\n" in out
    con = board.open_board(home)
    rows = con.execute("SELECT query, detail FROM events WHERE kind = 'brief' ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["database locked writers", "enough", "nothing like this anywhere"]
    assert json.loads(rows[1][1]) == {"shown": [2], "filtered": False, "asked": True}
    out = ck("usage")[1]
    assert "brief 'enough' → #2" in out and "brief 'nothing like this anywhere' → nothing" in out


def test_brief_starts_the_feed_where_it_ends(ck, home, session):
    session("s2")
    ck("post", "lead", "card", "-t", "perf")
    ck("flag", 1, "review", "check")
    session("s1")
    ck("brief", "-t", "perf")
    assert cursor(home, "s1", tag="perf") == (1, 1)
    assert ck("feed", "--unread", "-t", "perf")[1].startswith("Nothing new since your last look")
    session("s2")
    ck("post", "lead 2", "card", "-t", "perf")
    session("s1")
    assert posts_of(ck("feed", "--unread", "-t", "perf")[1]) == [2]
    con = board.open_board(home)
    board.log_look(con, Author("codex", "s1", None, None, None), "brief", (board.scope_hash(tag="perf"), 0, 0, 0, 0),
                   detail="{}")  # an older snapshot never takes it back
    assert cursor(home, "s1", tag="perf") == (2, 1)
    session(None)
    ck("brief")
    assert count(home, "SELECT count(*) FROM cursors") == 1


def test_brief_stays_within_the_cap_whatever_its_posts_carry(ck, home):
    con = board.open_board(home)
    long_name = Author("n" * 30_000, "s" * 40, None, "p" * 5_000, None)
    for i in range(60):
        post_id = board.add_post(con, long_name, "t" * board.TITLE_MAX, "b" * board.BODY_MAX, [])[0]
        if i < 20:
            board.hold(con, long_name, post_id, note="h" * board.REASON_MAX)
        elif i < 40:
            board.add_flag(con, long_name, post_id, "dead", "r" * board.REASON_MAX)
        else:
            board.add_flag(con, long_name, post_id, "review", "r" * board.REASON_MAX)
    code, out, _ = ck("brief", "-n", 50, "-t", "x" * 30_000, "--not-tag", "y" * 30_000)
    assert code == 0 and len(out) <= cli.READ_MAX
    code, out, _ = ck("brief", "-n", 50)
    assert code == 0 and len(out) <= cli.READ_MAX and "(cut:" not in out
    assert all(len(line) <= cli.BRIEF_WIDTH for line in out.splitlines())


def test_a_brief_with_a_query_waits_for_a_running_purge(home):
    with board.board_lock(home):  # what purge and backup hold
        asked = ck_process(home, "brief", "anything")
        plain = ck_process(home, "brief")
        assert plain.wait(timeout=60) == 0  # nothing of it to clear: no lock
        time.sleep(1.5)
        assert asked.poll() is None
    asked.communicate(timeout=60)
    assert asked.returncode == 0


@pytest.mark.parametrize("first_to_write", ["A", "B"])
def test_two_first_looks_at_once_never_move_the_cursor_past_what_neither_showed(ck, home, session, monkeypatch,
                                                                                 capsys, first_to_write):
    """Look A, the session's first, reads posts #2-#3 and flags 1-2; posts #4-#6 and
    flags 3-5 come; look B reads, then both write their cursor, in either order. Neither
    showed #4 or flag 3, so the next --unread must."""
    session("s1")
    ck("post", "my lead", "card")  # 1: its flags are for s1
    session("s2")
    ck("post", "lead 2", "card")
    ck("post", "lead 3", "card")
    ck("flag", 1, "review", "flag 1")
    ck("flag", 1, "review", "flag 2")
    session("s1")
    read = {"A": threading.Event(), "B": threading.Event()}
    wrote = {"A": threading.Event(), "B": threading.Event()}
    real_inbox, real_log = board.inbox, board.log_look

    def inbox(*args, **kwargs):
        look = real_inbox(*args, **kwargs)
        read[threading.current_thread().name].set()
        return look

    def log_look(*args, **kwargs):  # both looks read before either writes, then in the order asked
        name = threading.current_thread().name
        assert read["B"].wait(30)
        if name != first_to_write:
            assert wrote[first_to_write].wait(30)
        real_log(*args, **kwargs)
        wrote[name].set()

    monkeypatch.setattr(board, "inbox", inbox)
    monkeypatch.setattr(board, "log_look", log_look)
    codes = {}

    def look(name):
        codes[name] = cli.main(["feed", "--unread", "-n", "2"])

    a = threading.Thread(target=look, args=("A",), name="A")
    a.start()
    assert read["A"].wait(30)
    session("s2")
    for i in range(4, 7):
        ck("post", f"lead {i}", "card")
    for i in range(3, 6):
        ck("flag", 1, "review", f"flag {i}")
    session("s1")
    b = threading.Thread(target=look, args=("B",), name="B")
    b.start()
    a.join(30)
    b.join(30)
    assert codes == {"A": 0, "B": 0}
    capsys.readouterr()
    monkeypatch.setattr(board, "inbox", real_inbox)
    monkeypatch.setattr(board, "log_look", real_log)
    out = ck("feed", "--unread")[1]
    assert posts_of(out) == [4, 5, 6]
    assert re.findall(r"review: (flag \d)", out) == ["flag 3", "flag 4", "flag 5"]


def test_a_first_look_whose_output_fails_starts_the_cursor_before_what_it_showed(ck, home, session, monkeypatch):
    session("s2")
    for i in range(1, 4):
        ck("post", f"lead {i}", "card")
    session("s1")
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", _ClosedPipe())
        assert cli.main(["feed", "--unread", "-n", "2"]) == 1
    assert cursor(home, "s1") == (1, 0)  # where the page it could not show begins
    assert posts_of(ck("feed", "--unread")[1]) == [2, 3]
    assert ck("feed", "--check")[1].startswith("Nothing new since your last look")


def test_the_commands_a_feed_prints_keep_all(ck, home, session):
    session("s1")
    ck("post", "mine 1", "card")
    ck("post", "mine 2", "card")
    out = ck("feed", "--unread", "--all", "-n", 1)[1]
    assert posts_of(out) == [2] and "older" not in out
    assert "That is all so far. Next time: ck feed --unread --all\n" in out
    ck("post", "mine 3", "card")
    ck("post", "mine 4", "card")
    out = ck("feed", "--unread", "--all", "-n", 1)[1]
    assert posts_of(out) == [3] and "1 more post follows: ck feed --unread --all\n" in out
    assert ck("feed", "--check", "--all")[1] == "1 new post. Run: ck feed --unread --all\n"
    out = ck("feed", "--after", 2, "--all", "-n", 1)[1]
    assert "1 more follows: ck feed --after 3 --all\n" in out
    assert ck("feed", "--unread", "--all", "-t", "x")[1] == "Nothing new (-t x).\n"  # a first look here
    assert ck("feed", "--unread", "--all", "-t", "x")[1] == (
        "Nothing new since your last look (-t x). Check again later with: ck feed --check -t x --all\n")
    assert cursor(home, "s1") == (3, 0)
    ck("feed", "--unread", "-n", 1)  # without --all its own #4 is no news: the cursor passes it
    assert cursor(home, "s1") == (4, 0)


class _ClosedPipe:
    def write(self, text):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


def test_a_feed_or_brief_no_one_read_leaves_the_cursor(ck, home, session, monkeypatch):
    session("s2")
    ck("post", "lead", "card")
    session("s1")
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", _ClosedPipe())  # `ck feed --unread | head -0`
        assert cli.main(["feed", "--unread"]) == 1
        assert cli.main(["brief"]) == 1
    assert cursor(home, "s1") == (0, 0)  # started where the first look began, and moved no further
    assert count(home, "SELECT count(*) FROM events WHERE kind IN ('feed', 'brief')") == 0
    assert posts_of(ck("feed", "--unread")[1]) == [1]


def test_a_closed_pipe_ends_ck_with_1_and_moves_nothing(ck, home, session):
    session("s2")
    ck("post", "lead", "card")
    for args in (["feed", "--unread"], ["brief"], ["feed", "--after", "0"]):
        read_end, write_end = os.pipe()
        os.close(read_end)  # the reader is gone before ck writes: `ck ... | true`
        proc = subprocess.Popen([sys.executable, "-c", LAUNCHER, *args], stdout=write_end, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True,
                                env=clean_env(CK_HOME=str(home), CODEX_THREAD_ID="s1"))
        os.close(write_end)
        err = proc.communicate(timeout=60)[1]
        assert proc.returncode == 1 and err == "", (args, err)
    assert cursor(home, "s1") == (0, 0)
    assert count(home, "SELECT count(*) FROM events WHERE kind IN ('feed', 'brief')") == 0


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="no /proc/self/fd here")
def test_a_closed_pipe_leaves_no_descriptor_open(ck, home, session, monkeypatch):
    session("s2")
    ck("post", "lead", "card")
    session("s1")
    read_end, write_end = os.pipe()
    os.close(read_end)

    class Pipe(_ClosedPipe):
        def fileno(self):
            return write_end

    def devnulls():
        return sum(os.path.realpath(f"/proc/self/fd/{fd}") == os.devnull for fd in os.listdir("/proc/self/fd"))

    before = devnulls()
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", Pipe())
        for _ in range(3):
            assert cli.main(["brief"]) == 1
    assert devnulls() == before + 1  # the pipe's descriptor, now /dev/null, and no other
    os.close(write_end)


def test_a_first_look_that_cannot_start_the_cursor_still_shows_the_feed(ck, home, session, monkeypatch):
    session("s2")
    ck("post", "lead", "card")
    session("s1")

    def locked(con, fn):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(board, "write", locked)  # a writer held on past the retries, or a read-only board
        code, out, err = ck("feed", "--unread")
    assert code == 0 and posts_of(out) == [1]
    assert "ck: your ck feed --unread cursor did not start, so this look moved none: database is locked\n" in err
    assert cursor(home, "s1") is None
    assert posts_of(ck("feed", "--unread")[1]) == [1]  # a first look again


def test_a_first_look_that_cannot_start_the_cursor_moves_none_another_look_started(ck, home, session, monkeypatch):
    session("s2")
    ck("post", "lead", "card")
    session("s1")
    real_write, failed = board.write, []

    def busy_once(con, fn):  # the first look's write fails; meanwhile another look starts the cursor
        if failed:
            return real_write(con, fn)
        failed.append(True)
        other = board.open_board(home)
        other.execute("INSERT INTO cursors VALUES ('s1', ?, 0, 0, '2026-12-10T10:00:00.000Z')", (board.scope_hash(),))
        other.close()
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(board, "write", busy_once)
        code, out, err = ck("feed", "--unread")
    assert code == 0 and posts_of(out) == [1] and "cursor did not start, so this look moved none" in err
    assert cursor(home, "s1") == (0, 0)


@pytest.mark.parametrize("filters", [["--tag=-x"], ["--not-project", ""], ["--project=-p", "--not-tag=-y"]])
def test_printed_commands_keep_filters_that_start_with_a_dash_or_are_empty(ck, home, session, filters):
    con = board.open_board(home)
    board.add_post(con, Author("pi", "s2", None, "-p", None), "a lead", "card", ["-x"])  # 1
    session("s1")
    out = ck("feed", "--unread", *filters)[1]
    assert posts_of(out) == [1]
    command = out.split("That is all so far. Next time: ck ", 1)[1].split("\n", 1)[0]
    code, out, err = ck(*shlex.split(command))  # the printed command, as a shell would pass it
    assert code == 0 and out.startswith("Nothing new since your last look"), (command, err)


def test_a_queryless_brief_shows_a_thread_by_its_newest_post_in_scope(ck, home):
    con = board.open_board(home)
    board.add_post(con, Author("pi", "s2", None, "elsewhere", None), "a lead elsewhere", "card", [])  # 1
    board.add_post(con, Author("pi", "s2", None, "here", None), "", "a reply from here", [], parent_id=1)  # 2
    board.add_post(con, Author("pi", "s2", None, "here", None), "a lead here", "card", [])  # 3
    out = ck("brief", "--not-project", "elsewhere")[1]
    threads = out.split("Newest active threads:\n")[1].split("\n\n")[0]
    assert posts_of(threads) == [3, 2]
    assert re.search(r"^#2 · in #1 · here · .* · 1 post here · re: a lead elsewhere — a reply from here$", threads, re.M)
    assert "a lead elsewhere · " not in out  # its first post is out of scope


def test_a_widened_brief_says_which_threads_hold_some_of_the_words(ck, home, session, monkeypatch):
    monkeypatch.setattr(cli, "load_embedder", lambda h: None)  # the keyword hits alone
    session("s2")
    ck("post", "Connection pooling on postgres", "Idle pool size 8 after tuning.")  # 1
    ck("post", "Backpressure on workers", "A bounded queue.")  # 2
    out = ck("brief", "pooling backpressure")[1]  # no post holds both words
    threads = out.split("best first:\n")[1].split("\n\n")[0]
    assert sorted(posts_of(threads)) == [1, 2] and threads.count(" · has some words · ") == 2
    assert "close in meaning" not in threads


def bash_reads(word: str) -> str:
    """What bash makes of a word typed on its command line."""
    return subprocess.run(["bash", "-c", f"printf %s {word}"], capture_output=True, check=True,
                          env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}).stdout.decode()


@pytest.mark.parametrize("value", ["a\nb", "esc\x1b[2Jape", "it's\ta tab", "back\\slash\r", "line\u2028sep é", "ok"])
def test_printed_commands_quote_a_filter_on_one_line_as_bash_reads_it(ck, home, session, value):
    session("s2")
    ck("post", "lead", "card")
    session("s1")
    out = ck("feed", "--check", "--not-tag", value)[1]
    assert out.count("\n") == 1 and "\x1b" not in out and "Run: ck feed --unread --not-tag " in out
    word = out.rsplit("ck feed --unread --not-tag ", 1)[1].removesuffix("\n")
    session(None)
    out = ck("feed", "--check", "--after", 0, "--not-tag", value)[1]
    assert out.count("\n") == 1 and out.endswith(f"Run: ck feed --after 0 --not-tag {word}\n")
    if "\\u" in word and bash_reads("$'\\u00e9'") != "é":
        pytest.skip("this bash reads no \\u escapes: they came in bash 4.2, and macOS ships 3.2 as /bin/bash")
    assert bash_reads(word) == value
