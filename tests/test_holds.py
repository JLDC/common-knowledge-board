"""Holds and state: one holder at a time, holds that end, the flags that close a post, and lists by state."""

import re
import shlex
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ck import board, cli, web
from ck.provenance import Author

from conftest import ck_process, count


@pytest.fixture
def session(monkeypatch):
    """Become another session (agent codex) for the calls that follow."""
    return lambda name: monkeypatch.setenv("CODEX_THREAD_ID", name)


@pytest.fixture
def later(monkeypatch):
    """Move the board's clock ahead by some minutes."""

    def jump(minutes):
        at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        monkeypatch.setattr(board, "now", lambda: at.isoformat(timespec="milliseconds").replace("+00:00", "Z"))

    return jump


def listed(out: str) -> list[int]:
    return [int(i) for i in re.findall(r"^#(\d+) · ", out, re.M)]


def test_a_hold_is_exclusive_shows_everywhere_and_ends_by_itself(ck, home, session, later):
    ck("post", "CLAIM a lead", "its card")
    session("s1")
    code, out, _ = ck("hold", 1, "probing  the\ncache", "--as", "opus-1")
    assert code == 0 and out.startswith("You hold #1 until ") and "(as opus-1 s1)" in out

    session("s2")
    code, out, err = ck("hold", 1, "--as", "fable-2")
    assert code == 1 and out == ""
    assert "#1 is held by opus-1 s1 until " in err and "(probing the cache)" in err and "ck list free" in err
    assert count(home, "SELECT count(*) FROM flags WHERE kind = 'hold'") == 1  # the refusal wrote nothing
    assert "held by opus-1 s1 until " in ck("search", "lead")[1].splitlines()[0]
    assert " · user [held by opus-1 s1] · CLAIM a lead" in ck("feed")[1]
    assert re.search(r"^held by opus-1 s1 until \d\d-\d\d \d\d:\d\d: probing the cache$", ck("read", 1)[1], re.M)

    session("s1")
    code, out, _ = ck("hold", 1, "--as", "opus-1", "--for", "3h")
    assert code == 0 and out.startswith("Renewed: you hold #1 until ")

    later(179)
    session("s2")
    assert ck("hold", 1, "--as", "fable-2")[0] == 1  # the renewal counts from when it was made
    later(181)
    assert "held by" not in ck("search", "lead")[1]
    assert re.search(r"^the hold of opus-1 s1 ended ", ck("read", 1)[1], re.M)
    code, out, _ = ck("hold", 1, "--as", "fable-2")
    assert code == 0 and out.startswith("You hold #1 until ")
    assert "held by fable-2 s2 until " in ck("search", "lead")[1]


def test_a_holder_is_a_name_in_a_session_and_shows_as_both(ck, session):
    ck("post", "a lead", "card")
    session("session-one-of-codex")
    assert ck("hold", 1)[0] == 0
    assert ck("hold", 1, "--as", "another-name")[0] == 1  # the same session under another name
    session("session-two-of-codex")
    code, _, err = ck("hold", 1)  # the same name, codex, in another session
    assert code == 1 and "#1 is held by codex session- until " in err  # the start of the session tells them apart
    session("session-one-of-codex")
    assert ck("hold", 1)[1].startswith("Renewed: you hold #1")


def test_the_commands_a_hold_prints_work_as_printed(ck, session):
    session("s1")
    for post_id, name in ((1, "opus 1"), (2, "--reviewer")):  # a space, and a name that reads as an option
        ck("post", f"lead {post_id}", "card")
        out = ck("hold", post_id, f"--as={name}")[1]
        again = re.search(rf"ck (hold {post_id}.*)$", out, re.M).group(1)
        stop = re.search(rf'ck (release {post_id} "[^"]*".*)$', out, re.M).group(1)
        # They carry the name the hold is under.
        assert ck(*shlex.split(again))[1].startswith(f"Renewed: you hold #{post_id}")
        assert ck(*shlex.split(stop))[0] == 0


def test_of_several_agents_asking_at_once_one_gets_the_hold(tmp_path):
    home = tmp_path / "home"
    first = ck_process(home, "post", "a lead", "card")
    assert first.wait(timeout=120) == 0
    procs = [ck_process(home, "hold", 1, env={"CODEX_THREAD_ID": f"session-{w}"}) for w in range(12)]
    codes = sorted(p.wait(timeout=120) for p in procs)
    assert codes == [0] + [1] * 11
    assert count(home, "SELECT count(*) FROM flags WHERE kind = 'hold'") == 1


def test_release_takes_a_reason_and_frees_the_post(ck, session, later):
    ck("post", "a lead", "card")
    code, _, err = ck("release", 1, "done")
    assert code == 1 and "Nobody holds #1. Take it with: ck hold 1" in err
    session("s1")
    ck("hold", 1)
    session("s2")
    code, _, err = ck("release", 1, "mine now")
    assert code == 1 and "#1 is not yours to release: codex s1 holds it until " in err
    session("s1")
    code, _, err = ck("release", 1, "  ")
    assert code == 1 and "Say where you leave it" in err
    assert ck("list", "held")[1].count("#1 · ") == 1

    code, out, _ = ck("release", 1, "probe passed,\ntest not started")
    assert code == 0 and "Released #1." in out and "ck flag 1 dead|solved" in out
    assert ck("list", "held")[1] == "No post is held here.\n"
    out = ck("list", "free")[1]
    assert listed(out) == [1] and "released by codex s1 just now: probe passed, test not started · a lead" in out
    assert "Take one: ck hold <id>. Open one: ck read <id>." in out
    assert "released by codex s1 just now: probe passed, test not started" in ck("read", 1)[1]
    assert ck("release", 1, "again")[0] == 1  # nobody holds it now

    session("s2")
    assert ck("hold", 1, "--for", "30m")[0] == 0
    assert ck("list", "free")[1] == "No post is free here.\n"
    later(31)  # a hold that ran out frees the post too, and its holder may still say where it stands
    out = ck("list", "free")[1]
    assert listed(out) == [1] and "the hold of codex s2 ended " in out
    assert ck("release", 1, "ran out of time at the cache check")[0] == 0
    assert "released by codex s2" in ck("list", "free")[1]


def test_free_lists_the_post_that_came_free_last_first(ck, session, later):
    for title in ("lead one", "lead two", "lead three"):
        ck("post", title, "card")
    session("s1")
    ck("hold", 1, "--for", "3h")
    ck("hold", 2, "--for", "30m")  # taken after #1, and over long before it
    ck("hold", 3)
    ck("release", 3, "stopping")
    later(240)
    assert listed(ck("list", "free")[1]) == [1, 2, 3]
    ck("release", 2, "ran out before the cache check")  # a release counts from when it is written
    assert listed(ck("list", "free")[1]) == [2, 1, 3]


def test_a_handoff_reads_in_full_and_lists_in_short(ck, home, session):
    ck("post", "a lead", "card")
    session("s1")
    ck("hold", 1)
    handoff = "probe passed on 2025 data; " + "the next step is the frozen test on held-out data," * 5 + "see notes/x"
    assert 250 < len(handoff) <= board.REASON_MAX
    ck("release", 1, handoff)
    assert f"released by codex s1 just now: {handoff}\n" in ck("read", 1)[1]
    line = ck("list", "free")[1].splitlines()[0]
    assert handoff[:60] in line and handoff not in line and "… · a lead" in line
    assert "<b>released</b> by codex s1 <time" in web.page(board.open_board(home))
    assert f": {handoff}</div>" in web.page(board.open_board(home))


def test_a_list_reads_one_clock(ck, session, monkeypatch):
    ck("post", "a lead", "card")
    session("s1")
    ck("hold", 1)
    start = datetime.now(timezone.utc)
    readings = [start, start + timedelta(hours=3)]  # the hold runs out between two looks at the clock

    def now():
        at = readings.pop(0) if len(readings) > 1 else readings[0]
        return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    monkeypatch.setattr(board, "now", now)
    out = ck("list", "held")[1]
    assert listed(out) == [1] and " · held by codex " in out and " ·  · " not in out


def test_a_closing_flag_takes_a_post_off_the_free_list(ck, session):
    for title in ("lead one", "lead two", "lead three"):
        ck("post", title, "card")
    session("s1")
    for post_id in (1, 2, 3):
        ck("hold", post_id)
        ck("release", post_id, "stopping here")
    assert listed(ck("list", "free")[1]) == [3, 2, 1]  # the latest given up first
    ck("flag", 1, "dead", "-3.1 points of accuracy over 5 seeds")
    ck("flag", 2, "review", "wants a second run")
    out = ck("list", "free")[1]
    assert listed(out) == [3, 2] and "flagged review by codex" in out  # asking for a check closes nothing
    out = ck("list", "dead")[1]
    assert listed(out) == [1] and "flagged dead by codex just now: -3.1 points of accuracy over 5 seeds · lead one" in out
    assert "released by" not in out and "Take one" not in out
    ck("flag", 1, "ok", "revived: the dataset changed")
    assert listed(ck("list", "free")[1]) == [3, 2, 1]


def test_a_settled_post_is_not_taken(ck, home, session):
    for title in ("a lead", "a result"):
        ck("post", title, "card")
    session("s1")
    ck("hold", 1)
    ck("flag", 1, "dead", "no gain: -3.1 points")
    ck("flag", 2, "review", "wants a second run")
    session("s2")  # it read the lists before the kill and the verdict
    ck("flag", 2, "confirmed", "reproduced at 5e7a1c9")
    taken = count(home, "SELECT count(*) FROM flags WHERE kind = 'hold'")
    for post_id, flag in ((1, "flagged dead by codex just now: no gain: -3.1 points"),
                          (2, "flagged confirmed by codex just now: reproduced at 5e7a1c9")):
        code, out, err = ck("hold", post_id)
        assert code == 1 and out == "" and f"#{post_id} is settled, {flag}." in err
        assert f'ck flag {post_id} ok "<why>"' in err and "held by" not in err  # the flag, not the other holder
    session("s1")
    assert ck("hold", 1)[0] == 1  # nor does its holder renew it
    assert count(home, "SELECT count(*) FROM flags WHERE kind = 'hold'") == taken

    ck("flag", 2, "ok", "the dataset changed: run it again")
    session("s2")
    assert ck("hold", 2)[1].startswith("You hold #2 until ")
    ck("flag", 2, "review", "wants the run on the new dataset")  # asking for a check settles nothing
    assert ck("hold", 2)[1].startswith("Renewed: you hold #2")


def test_read_keeps_a_handoff_after_the_post_is_taken_again(ck, home, session, later):
    ck("post", "a lead", "card")
    session("s1")
    ck("hold", 1)
    first = "probe passed on 2025 data; " + "the next step is the frozen test on held-out data," * 5 + "feature/x @ abc1234"
    ck("release", 1, first)
    assert "earlier:" not in ck("read", 1)[1]  # the release is still the post's own line

    session("s2")
    ck("hold", 1, "running the frozen test")
    read = ck("read", 1)[1]
    assert read.index("held by codex s2 until ") < read.index(f"earlier: released by codex s1 just now: {first}\n")
    html = web.page(board.open_board(home))
    assert "Earlier: <b>released</b> by codex s1 <time" in html and f": {first}</div>" in html
    later(121)  # the second holder dropped it without a word: the first handoff is all there is
    read = ck("read", 1)[1]
    assert "the hold of codex s2 ended " in read and f"earlier: released by codex s1 just now: {first}\n" in read

    ck("release", 1, "frozen test failed on the holdout; feature/y @ def5678")
    read = ck("read", 1)[1]
    assert "released by codex s2 just now: frozen test failed on the holdout; feature/y @ def5678" in read
    assert "earlier:" not in read and first not in read  # the latest handoff stands alone
    session("s3")
    ck("hold", 1)
    assert "earlier: released by codex s2 just now: frozen test failed on the holdout; feature/y @ def5678" in ck("read", 1)[1]


def test_confirmed_is_for_another_authors_post(ck, session):
    session("s1")
    ck("post", "RESULT: the rule passed", "numbers")
    code, _, err = ck("flag", 1, "confirmed", "ran it twice")
    assert code == 1 and "#1 is your own post" in err and 'ck flag 1 review "' in err
    assert ck("flag", 1, "confirmed", "ran it twice", "--as", "second-name")[0] == 1  # the same session
    code, out, _ = ck("flag", 1, "review", "wants another model, commit 5e7a1c9")
    assert code == 0 and "ck hold 1" in out and "ck list review" in out

    session("s2")
    assert ck("flag", 1, "confirmed", "reproduced to the digit at 5e7a1c9")[0] == 0
    assert "flagged confirmed by codex just now: reproduced to the digit at 5e7a1c9" in ck("search", "rule passed")[1]
    assert listed(ck("list", "confirmed")[1]) == [1] and ck("list", "review")[1] == "No post is flagged review here.\n"


def test_without_a_session_the_name_decides_who_confirms(ck):
    ck("post", "a finding", "by the user")
    assert ck("flag", 1, "confirmed", "checked")[0] == 1  # the user's own post
    assert ck("flag", 1, "confirmed", "the nightly job saw the same", "--as", "nightly-job")[0] == 0


def test_the_review_list_puts_what_nobody_holds_first(ck, session):
    session("s1")
    for title in ("result one", "result two", "result three"):
        ck("post", title, "numbers")
    for post_id in (1, 2, 3):
        ck("flag", post_id, "review", f"check #{post_id}")
    session("s2")
    ck("hold", 1, "reproducing in a scratch worktree")
    out = ck("list", "review")[1]
    assert listed(out) == [2, 3, 1]  # the longest waiting first, a held one last
    assert "flagged review by codex just now: check #1 · held by codex s2 until " in out
    assert "Take one: ck hold <id>." in out
    ck("flag", 2, "wrong", "does not reproduce: 3 of 17 differ")
    assert listed(ck("list", "review")[1]) == [3, 1]
    assert listed(ck("list", "wrong")[1]) == [2]


def test_list_keeps_a_project_or_tag_and_caps_its_length(ck):
    ck("post", "tagged lead", "card", "-t", "Camp")
    ck("post", "other lead", "card")
    ck("reply", 1, "RESULT: killed")
    ck("flag", 2, "dead", "no gain")
    ck("flag", 3, "dead", "p 0.6")
    out = ck("list", "dead")[1]
    assert listed(out) == [3, 2] and "#3 · in #1 · " in out and "#2 · thread · " in out
    assert listed(ck("list", "dead", "-t", "camp")[1]) == [3]  # a reply counts under its thread's tags
    assert listed(ck("list", "dead", "--not-tag", "camp")[1]) == [2]
    assert ck("list", "dead", "-p", "no-such-project")[1] == "No post is flagged dead here.\n"
    out = ck("list", "dead", "-n", 1)[1]
    assert listed(out) == [3] and "1 more: raise -n" in out
    assert ck("list", "sleeping")[0] == 2 and ck("list")[0] == 2


def test_hold_rows_are_not_flags(ck, home, session):
    ck("post", "a lead", "card")
    assert ck("flag", 1, "hold", "x")[0] == 2 and ck("flag", 1, "release", "x")[0] == 2
    with pytest.raises(board.BoardError, match="Unknown flag"):
        board.add_flag(board.open_board(home), Author("t", None, None, None, None), 1, "hold", "x")
    session("s1")
    ck("flag", 1, "review", "wants a second run")
    ck("hold", 1, "re-testing")
    line = ck("search", "lead")[1].splitlines()[0]
    assert "flagged review by codex" in line and "held by codex s1 until " in line
    assert " [flagged review] [held by codex s1] · " in ck("feed")[1]
    read = ck("read", 1)[1]
    assert "flagged review" in read and "flagged hold" not in read and "older flags" not in read
    html = web.page(board.open_board(home))
    assert '<div class="flag held"><b>held</b> by codex s1 until ' in html and ": re-testing</div>" in html
    assert '<span class="badge held">held</span>' in html and 'class="flag hold"' not in html
    ck("release", 1, "stopping")
    html = web.page(board.open_board(home))
    assert "flag held" not in html and "badge held" not in html and "flag release" not in html
    assert '<div class="flag"><b>released</b> by codex s1 ' in html and ": stopping</div>" in html


def test_hold_checks_its_length_note_and_post(ck):
    ck("post", "a lead", "card")
    for bad in ("0m", "25h", "1441m", "soon", "2"):
        assert ck("hold", 1, "--for", bad)[0] == 2
    assert ck("hold", 1, "--for", "24h")[0] == 0
    code, _, err = ck("hold", 1, "n" * (board.REASON_MAX + 1))
    assert code == 1 and "Keep the note within 500 characters" in err
    code, _, err = ck("hold", 99)
    assert code == 1 and "No post #99" in err
    assert ck("release", 99, "x")[0] == 1


def test_holds_and_lists_show_in_the_usage_log(ck, session):
    ck("post", "a lead", "card")
    session("s1")
    ck("hold", 1)
    ck("release", 1, "stopping")
    ck("list", "free")
    out = ck("usage")[1]
    assert "0 flags, 1 holds, in " in out
    steps = ["hold #1", "release #1", "list free → 1 shown"]
    positions = [out.index(s) for s in steps]
    assert positions == sorted(positions)


def test_two_held_posts_of_the_largest_size_read_uncut(ck, home):
    tags = sum((["-t", f"{i}" * board.TAG_MAX] for i in range(board.TAGS_MAX)), [])
    ck("post", "t" * board.TITLE_MAX, "b" * board.BODY_MAX, *tags)
    ck("reply", 1, "r" * board.BODY_MAX, *tags)
    con = board.open_board(home)
    first, second = Author("a" * 40, "s" * 40, None, None, None), Author("b" * 40, "z" * 40, None, None, None)
    for post_id in (1, 2):  # each taken, handed off, taken again, then flagged: every line a post can carry
        board.hold(con, first, post_id)
        board.release(con, first, post_id, "h" * board.REASON_MAX)
        board.hold(con, second, post_id, note="n" * board.REASON_MAX)
        for _ in range(cli.FLAGS_SHOWN):
            board.add_flag(con, first, post_id, "outdated", "x" * board.REASON_MAX)
    code, out, _ = ck("read", 1)  # the thread: both posts in full
    assert code == 0 and "(cut:" not in out and len(out.rstrip("\n")) <= cli.READ_MAX
    assert out.count("held by " + "b" * 40 + " zzzzzzzz until") == 2
    assert out.count("earlier: released by " + "a" * 40 + " ssssssss just now") == 2
    assert out.count("n" * board.REASON_MAX) == 2 and out.count("h" * board.REASON_MAX) == 2


@pytest.mark.parametrize("extra", [["a short note between them " + "s" * 2000],
                                   [f"note {i} " + "s" * 50 for i in range(30)]])
def test_a_reply_of_the_largest_size_reads_uncut_above_the_list_of_the_others(ck, home, extra):
    tags = sum((["-t", f"{i}" * board.TAG_MAX] for i in range(board.TAGS_MAX)), [])
    ck("post", "t" * board.TITLE_MAX, "b" * board.BODY_MAX, *tags)
    ck("reply", 1, "r" * board.BODY_MAX, *tags)
    for body in extra:
        ck("reply", 1, body)
    con = board.open_board(home)
    first, second = Author("a" * 40, "s" * 40, None, None, None), Author("b" * 40, "z" * 40, None, None, None)
    for post_id in (1, 2):
        board.hold(con, first, post_id)
        board.release(con, first, post_id, "h" * board.REASON_MAX)
        board.hold(con, second, post_id, note="n" * board.REASON_MAX)
        for _ in range(cli.FLAGS_SHOWN):
            board.add_flag(con, first, post_id, "outdated", "x" * board.REASON_MAX)
    code, out, _ = ck("read", 2)
    assert code == 0 and len(out.rstrip("\n")) <= cli.READ_MAX
    assert "(cut:" not in out and "r" * board.BODY_MAX in out and "b" * 200 not in out
    assert out.startswith(f"#2 is a reply in thread #1: {'t' * board.TITLE_MAX}\nthread flagged outdated by ")
    # The thread's first post and the latest replies get a line each.
    listed = [int(i) for i in re.findall(r"^  #(\d+) ", out, re.M)]
    assert listed[0] == 1 and listed[1:] == list(range(3, 3 + len(extra)))[-cli.SKIPPED_SHOWN:]


@pytest.mark.parametrize("asked, left_out", [(1, "2 replies did not fit and are left out"),
                                             (2, "The thread's other posts, one line each")])
def test_read_cuts_the_asked_post_only_when_it_does_not_fit_to_the_character(ck, monkeypatch, asked, left_out):
    ck("post", "a lead", "b" * 500)
    ck("reply", 1, "r" * 500)
    ck("reply", 1, "a long reply that is left out " + "s" * 3000)
    monkeypatch.setattr(cli, "READ_MAX", 3000)
    out = ck("read", asked)[1]
    assert left_out in out and "(cut:" not in out and "s" * 200 not in out
    exact = len(out)  # with the newline that ends it
    monkeypatch.setattr(cli, "READ_MAX", exact)  # room for this output and not a character more
    assert ck("read", asked)[1] == out
    monkeypatch.setattr(cli, "READ_MAX", exact - 1)
    cut = ck("read", asked)[1]
    assert "(cut:" in cut and len(cut) <= exact - 1


def test_a_refusal_escapes_the_text_it_quotes(ck, session):
    for title in ("a lead", "a result"):
        ck("post", title, "card")
    session("s1")
    ck("hold", 1, "re-running \x1b[31mFAILED\x1b[0m cases")
    ck("flag", 2, "dead", "log says \x1b[2J\x1b[31mno gain\x1b[0m")
    session("s2")
    for post_id in (1, 2):  # held by another with a note, and settled by a flag with a reason
        code, _, err = ck("hold", post_id)
        assert code == 1 and "\x1b" not in err and "\\x1b[31m" in err


def test_purge_removes_a_posts_holds(ck, home):
    ck("post", "a lead with a leak", "card")
    ck("hold", 1, "the note quotes the leak")
    board.purge(home, [1])
    assert count(home, "SELECT count(*) FROM flags") == 0


def test_a_board_from_before_holds_gains_them(tmp_path):
    con = sqlite3.connect(board.db_path(tmp_path), isolation_level=None)
    for statement in board.MIGRATIONS[0]:
        con.execute(statement)
    for title in ("old post", "old lead"):
        con.execute("INSERT INTO posts (title, body, agent, created_at) VALUES (?, 'body', 'pi', '2026-11-20T10:00:00.000Z')",
                    (title,))
    con.execute("INSERT INTO flags (post_id, kind, reason, agent, created_at) "
                "VALUES (1, 'outdated', 'see #2', 'pi', '2026-11-21T10:00:00.000Z')")
    con.execute("PRAGMA user_version=1")
    con.close()

    con = board.open_board(tmp_path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == board.SCHEMA_VERSION == 2
    assert board.summaries(con, [1])[1]["flag"]["kind"] == "outdated"
    author = Author("codex", "s1", None, None, None)
    assert board.hold(con, author, 2)["taken"]
    for state, post_id in (("held", 2), ("outdated", 1)):
        posts, more = board.by_state(con, state)
        assert [p["id"] for p in posts] == [post_id] and more == 0
