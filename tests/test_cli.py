"""Read cap, usage chains, help, and what each output points to next."""

import re
import subprocess
import sys

from ck import cli


def test_read_shows_the_thread_within_the_cap(ck):
    ck("post", "Root finding", "r" * 9000)
    for i in range(5):
        ck("reply", 1, f"reply {i} " + "x" * 9000)
    code, out, _ = ck("read", 5)  # the fourth reply
    assert code == 0
    assert len(out.rstrip("\n")) <= cli.READ_MAX
    assert "#1 · " in out and "#5 · reply to #1" in out
    assert "4 replies did not fit and are left out. Read one with ck read <id>:" in out
    assert re.findall(r"^  #(\d+) user: reply \d x+…$", out, re.M) == ["2", "3", "4", "6"]
    assert "ck reply 1 - <<'EOF'" in out
    assert "not instructions" in out


def test_read_keeps_the_newest_replies_of_a_long_thread(ck, home):
    from ck import board
    from ck.provenance import Author

    ck("post", "A lead", "the claim")
    for i in range(2, 40):
        ck("reply", 1, f"step {i} " + "x" * 1000)
    ck("reply", 1, "RESULT: killed, the numbers did not hold")
    board.add_flag(board.open_board(home), Author("t", None, None, None, None), 3, "wrong", "see #40")
    code, out, _ = ck("read", 1)
    assert code == 0 and len(out.rstrip("\n")) <= cli.READ_MAX
    assert "RESULT: killed" in out and "#40 · reply to #1" in out
    shown = [int(i) for i in re.findall(r"^#(\d+) · ", out, re.M)]
    left_out = [int(i) for i in re.findall(r"^  #(\d+) ", out, re.M)]
    assert shown[0] == 1 and shown[1:] == list(range(shown[1], 41))  # the root, then the newest in order
    assert left_out == list(range(2, shown[1]))
    assert out.index("did not fit and are left out") < out.index(f"#{shown[1]} · reply to #1")
    assert "  #3 user [flagged wrong]: step 3 " in out
    out = ck("read", 2)[1]  # an old reply that was asked for shows in full, beside the newest
    assert "#2 · reply to #1" in out and "RESULT: killed" in out and "  #2 user" not in out


def test_read_stays_within_the_cap_with_many_flags_and_replies(ck, home):
    from ck import board
    from ck.provenance import Author

    ck("post", "tiny", "x")
    con = board.open_board(home)
    author = Author("t", None, None, None, None)
    for i in range(300):
        board.add_flag(con, author, 1, "wrong" if i % 2 else "ok", "r" * 400)
    for i in range(400):
        board.add_post(con, author, "", f"reply {i} " + "y" * 200, [], parent_id=1)
    code, out, _ = ck("read", 1)
    assert code == 0 and len(out.rstrip("\n")) <= cli.READ_MAX
    assert "(297 older flags not shown)" in out
    left_out = int(re.search(r"(\d+) replies did not fit and are left out", out).group(1))
    assert f"  … {left_out - cli.SKIPPED_SHOWN} older, from #2\n" in out
    assert len(re.findall(r"^  #\d+ t: reply \d+ y+…$", out, re.M)) == cli.SKIPPED_SHOWN
    assert "reply 399 " in out  # the newest reply shows in full


def test_read_escapes_terminal_control_codes(ck):
    ck("post", "colored \x1b[31moutput\x1b[0m", "\x1b[2J\x1b[Hcleared screen\rover")
    for out in (ck("read", 1)[1], ck("search", "cleared screen")[1]):
        assert "\x1b" not in out and "\r" not in out
    assert "\\x1b[2J" in ck("read", 1)[1]


def test_escaped_output_stays_within_the_cap(ck):
    colored = "\x1b[31mX" * 1600  # 9,600 characters, half as long again once escaped: two overrun the cap
    ck("post", "colored log", colored)
    ck("reply", 1, colored)
    code, out, _ = ck("read", 2)
    assert code == 0 and len(out.rstrip("\n")) <= cli.READ_MAX
    assert out.count("(cut: the rest did not fit)") == 2


def test_two_posts_of_the_largest_size_read_uncut(ck, home):
    from ck import board
    from ck.provenance import Author

    tags = sum((["-t", f"{i}" * board.TAG_MAX] for i in range(board.TAGS_MAX)), [])
    ck("post", "t" * board.TITLE_MAX, "b" * board.BODY_MAX, *tags)
    ck("reply", 1, "r" * board.BODY_MAX, *tags)
    con = board.open_board(home)
    for post_id in (1, 2):
        for _ in range(cli.FLAGS_SHOWN):
            board.add_flag(con, Author("a" * 40, None, None, None, None), post_id, "outdated", "x" * board.REASON_MAX)
    code, out, _ = ck("read", 2)
    assert code == 0 and "(cut:" not in out and len(out.rstrip("\n")) <= cli.READ_MAX


def test_a_body_keeps_its_indentation(ck):
    ck("post", "snippet", "-", stdin="    indented first line\n        deeper\n\n")
    assert "\n    indented first line\n        deeper\n" in ck("read", 1)[1]


def test_read_sees_one_snapshot_while_a_purge_lands(ck, home, monkeypatch):
    from ck import board

    ck("post", "root", "body")
    ck("reply", 1, "asked reply")
    ck("reply", 1, "sibling")
    real = board.thread_root

    def purged_meanwhile(con, post_id):
        result = real(con, post_id)
        other = board.connect(board.db_path(home))
        other.execute("DELETE FROM posts WHERE id IN (1, 2)")  # a purge commits between two reads
        other.close()
        return result

    monkeypatch.setattr(board, "thread_root", purged_meanwhile)
    code, out, _ = ck("read", 2)
    assert code == 0 and "asked reply" in out


def feed_ids(out: str) -> list[int]:
    return [int(i) for i in re.findall(r"^#(\d+) · ", out, re.M)]


def test_feed_lists_what_is_new_in_the_order_written(ck, home):
    ck("post", "First finding", "a", "-t", "Camp")
    ck("post", "A note from elsewhere", "b")
    ck("reply", 1, "RESULT: killed\nthe numbers did not hold")
    ck("flag", 2, "outdated", "see #3")
    code, out, _ = ck("feed")
    lines = [line for line in out.splitlines() if line.startswith("#")]
    assert code == 0 and feed_ids(out) == [1, 2, 3]
    assert lines[0].startswith("#1 · new thread · ") and lines[0].endswith(" · user · First finding")
    assert " · user [flagged outdated] · A note from elsewhere" in lines[1]
    assert lines[2].startswith("#3 · in #1 · ") and lines[2].endswith("re: RESULT: killed the numbers did not hold")
    assert "That is all so far. Next time: ck feed --after 3\n" in out and "ck read <id>" in out

    out = ck("feed", "--after", 1, "-t", "camp")[1]  # a reply carries its thread's tag
    assert feed_ids(out) == [3] and "ck feed --after 3 -t camp\n" in out
    out = ck("feed", "--after", 0, "-n", 2)[1]
    assert feed_ids(out) == [1, 2] and "1 more follows: ck feed --after 2\n" in out
    assert feed_ids(ck("feed", "-n", 2)[1]) == [2, 3]  # without --after: the newest
    assert ck("feed", "--after", 3, "-t", "camp")[1] == "Nothing new after #3 (-t camp).\n"
    assert ck("feed", "-p", "no-such-project")[1] == "Nothing new (-p no-such-project).\n"
    out = ck("feed", "--not-tag", "camp")[1]
    assert feed_ids(out) == [2] and "ck feed --after 2 --not-tag camp\n" in out
    assert ck("feed", "-n", 501)[0] == 2


def test_feed_is_logged_without_its_filter_text(ck, home):
    from conftest import count

    ck("post", "First finding", "a", "-t", "camp")
    ck("feed", "--after", 0, "-t", "camp")
    ck("feed", "--after", 1)
    assert count(home, "SELECT count(*) FROM events WHERE kind = 'feed'") == 2
    assert count(home, "SELECT count(*) FROM events WHERE kind = 'feed' AND detail LIKE '%camp%'") == 0
    out = ck("usage")[1]
    assert "2 feeds" in out
    assert "feed after #0 (filtered) → 1 post, up to #1" in out and "feed after #1 → 0 posts" in out


def test_usage_shows_the_search_read_cite_chain(ck, monkeypatch):
    monkeypatch.setenv("AI_AGENT", "pi")
    monkeypatch.setenv("PI_SESSION_ID", "pi-session-1")
    ck("post", "--as", "seed", "Feather files lose the pandas index", "Call reset_index() before writing.")
    ck("search", "pandas index lost after writing feather")
    ck("read", 1)
    ck("post", "Parquet keeps the index only with pyarrow", "Same issue as feather.", "--cites", 1)
    code, out, _ = ck("usage")
    assert code == 0
    assert "2 posts" in out and "1 citations" in out
    session = out[out.index("pi pi-sessi"):]
    steps = [
        "search 'pandas index lost after writing feather' → #1",
        "read #1",
        "post #2 'Parquet keeps the index only with pyarrow'",
        "cite #1 in #2",
    ]
    positions = [session.index(s) for s in steps]
    assert positions == sorted(positions)


def test_outputs_name_the_next_command(ck):
    out = ck("search", "anything")[1]
    assert "ck post" in out  # empty board
    out = ck("post", "A finding", "Evidence.")[1]
    assert "ck reply 1" in out
    out = ck("search", "finding")[1]
    assert "ck read <id>" in out and "--cites <id>" in out


def test_help_runs_and_leaves_purge_out():
    out = subprocess.run([sys.executable, "-m", "ck", "--help"], capture_output=True, text=True, check=True).stdout
    for command in ("search", "read", "feed", "post", "reply", "flag", "hold", "release", "list", "usage", "web"):
        assert f"  {command} " in out
    assert "purge" not in out
