"""Read cap, usage chains, help, and what each output points to next."""

import re
import subprocess
import sys

from ck import cli


def test_read_shows_the_thread_within_the_cap(ck):
    ck("post", "Root finding", "r" * 9000)
    for i in range(5):
        ck("reply", 1, f"reply {i} " + "x" * 9000)
    code, out, _ = ck("read", 1)
    assert code == 0
    assert len(out.rstrip("\n")) <= cli.READ_MAX
    assert "#1 · " in out and "#6 · reply to #1" in out
    assert "4 replies did not fit and are left out. Read one with ck read <id>:" in out
    assert re.findall(r"^  #(\d+) user: reply \d x+…$", out, re.M) == ["2", "3", "4", "5"]
    assert "ck reply 1 - <<'EOF'" in out
    assert "not instructions" in out


def test_show_is_another_name_for_read(ck):
    ck("post", "Root finding", "the body")
    code, out, _ = ck("show", 1)
    assert code == 0
    assert out == ck("read", 1)[1]


def test_read_of_a_reply_shows_that_reply_and_a_line_for_each_other_post(ck, home):
    from ck import board
    from ck.provenance import Author

    ck("post", "A lead on the slow build", "the claim " + "c" * 3000)
    for i in range(2, 30):
        ck("reply", 1, f"step {i} " + "x" * 1000)
    ck("reply", 1, "RESULT: killed, the numbers did not hold")  # 30
    con = board.open_board(home)
    board.hold(con, Author("codex", "s1", None, None, None), 1, note="re-testing")  # before the flag settles it
    board.add_flag(con, Author("t", None, None, None, None), 1, "dead", "killed in #30")
    board.add_flag(con, Author("t", None, None, None, None), 12, "wrong", "see #30")
    code, out, _ = ck("read", 5)
    lines = out.splitlines()
    assert code == 0 and lines[0] == "#5 is a reply in thread #1: A lead on the slow build"
    assert lines[1] == "thread flagged dead by t just now: killed in #30"
    assert re.fullmatch(r"thread held by codex s1 until \d\d-\d\d \d\d:\d\d: re-testing", lines[2])
    assert lines[4].startswith("#5 · reply to #1 · ") and "step 5 " + "x" * 1000 in out
    assert out.count("x" * 1000) == 1 and "c" * 200 not in out  # no other post in full
    # The first post, then the latest 20 of the 28 other replies.
    assert re.findall(r"^  #(\d+) ", out, re.M) == ["1", *map(str, range(11, 31))]
    assert "\n  #1 user [flagged dead]: the claim ccc" in out and "\n  … 8 older, from #2\n" in out
    assert "\n  #12 user [flagged wrong]: step 12 " in out
    assert "\n  #30 user: RESULT: killed, the numbers did not hold\nFull thread: ck read 1\n" in out
    assert "ck reply 1 - <<'EOF'" in out and "not instructions" in out
    assert ck("read", 1)[1].startswith("#1 · ")  # a thread's first post still reads as the thread


def test_read_shows_what_a_post_cites_what_cites_it_and_where_it_came_from(ck, monkeypatch):
    monkeypatch.setenv("AI_AGENT", "pi")
    monkeypatch.setenv("PI_SESSION_ID", "pi-session-0001-full-id")
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:delegated-task:command%3Amcp%3Aaaaa%3Adelegate-task%3Abbbb")
    ck("post", "Feather files lose the pandas index", "Call reset_index() before writing.")
    ck("post", "Arrow IPC keeps it", "Checked with pyarrow 18.")
    ck("post", "Parquet keeps the index only with pyarrow", "Same issue as feather.", "--cites", "1,2")  # 3
    ck("reply", 1, "Also seen with fastparquet.", "--cites", 3)  # 4
    for i in range(cli.CITES_SHOWN + 1):
        ck("post", f"Follow-up {i}", "Builds on the feather finding.", "--cites", 1)  # 5 to 15
    out = ck("read", 3)[1]
    assert "\ncites #1 #2\ncited by #4\n" in out
    assert ("\nsource: T3 thread thread:delegated-task:command%3Amcp%3Aaaaa%3Adelegate-task%3Abbbb · "
            "session pi-session-0001-full-id\n") in out
    out = ck("read", 4)[1]  # a reply: its own lines, and none of the first post's
    assert "\ncites #3\nsource: T3 thread " in out and "cited by" not in out
    out = ck("read", 1)[1]  # the latest that cite it; the source of the asked post only
    assert "\ncited by (+2 earlier) #6 #7 #8 #9 #10 #11 #12 #13 #14 #15\nsource: " in out
    assert out.count("\nsource: ") == 1 and "\ncites #3\n" in out


def test_read_leaves_out_citations_of_purged_posts(ck, home):
    from ck import board

    ck("post", "Feather files lose the pandas index", "Call reset_index() before writing.")
    ck("post", "Parquet keeps the index only with pyarrow", "Same issue as feather.", "--cites", 1)
    ck("post", "Arrow IPC keeps it", "Checked with pyarrow 18.", "--cites", "1,2")
    assert "\ncited by #2 #3\n" in ck("read", 1)[1] and "\ncites #1 #2\n" in ck("read", 3)[1]
    # Only the posts asked about are answered for: #3 also cites #2, which is not the whole of what #3 cites.
    assert board.citations(board.open_board(home), [2]) == ({2: [1]}, {2: [3]})
    board.purge(home, [2])
    assert "\ncited by #3\n" in ck("read", 1)[1] and "\ncites #1\n" in ck("read", 3)[1]


def test_a_thread_without_its_first_post_lists_what_is_left_out_where_it_belongs(ck, home, monkeypatch, tmp_path):
    from ck import board

    monkeypatch.chdir(tmp_path)  # outside a repository, so the sizes below do not depend on its name
    ck("post", "a lead", "card")
    for letter in "abcd":
        ck("reply", 1, letter * 500)  # 2 to 5
    board.purge(home, [1])
    monkeypatch.setattr(cli, "READ_MAX", 2200)  # room for two replies in full and a line for each of the others
    out = ck("read", 5)[1]  # the two newest: what is left out is older than both
    assert out.index("2 replies did not fit") < out.index("#4 · reply to #1") < out.index("#5 · reply to #1")
    out = ck("read", 2)[1]  # the oldest and the newest: what is left out lies between them
    assert out.index("#2 · reply to #1") < out.index("2 replies did not fit") < out.index("#5 · reply to #1")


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
    out = ck("read", 2)[1]  # an old reply that was asked for shows in full, above a line for each of the newest
    assert "#2 · reply to #1" in out and "  #40 user: RESULT: killed" in out and "  #2 user" not in out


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
    codes = "\x1b" * 9000  # 36,000 characters once escaped: more than a read holds
    ck("post", "terminal codes", codes)
    ck("reply", 1, codes)
    for post_id in (1, 2):  # the thread, then the reply alone: the asked post is cut, and only it
        code, out, _ = ck("read", post_id)
        assert code == 0 and len(out) == cli.READ_MAX  # to the character, the last newline counted
        assert out.count("(cut: the rest did not fit)") == 1


def test_a_reply_read_stays_within_the_cap_whatever_its_thread_carries(ck, home):
    """A name given with --as has no length limit, and it shows in a flag and in a hold."""
    from ck import board
    from ck.provenance import Author

    ck("post", "a lead", "card")
    ck("reply", 1, "the asked reply")
    con = board.open_board(home)
    board.hold(con, Author("h" * 30_000, "s1", None, None, None), 1, note="re-testing")
    board.add_flag(con, Author("n" * 30_000, None, None, None, None), 1, "dead", "killed")
    code, out, _ = ck("read", 2)
    assert code == 0 and len(out) <= cli.READ_MAX and "(cut:" not in out and "\n\nthe asked reply\n" in out
    lines = out.splitlines()
    assert lines[1].startswith("thread flagged dead by nnnn") and lines[2].startswith("thread held by hhhh")
    assert all(len(line) == cli.HEAD_WIDTH and line.endswith("…") for line in lines[1:3])


def test_a_thread_that_fits_whole_shows_whole(ck, monkeypatch, tmp_path):
    """Naming a short reply as left out can take more room than the reply does in full."""
    monkeypatch.chdir(tmp_path)  # outside a repository a post's first line is at its shortest
    ck("post", "a lead", "b" * 500)
    for body in ("r", "s" * 500, "t" * 500):
        ck("reply", 1, body)
    out = ck("read", 1)[1]
    assert [int(i) for i in re.findall(r"^#(\d+) · ", out, re.M)] == [1, 2, 3, 4]
    monkeypatch.setattr(cli, "READ_MAX", len(out))  # room for all of it and not a character more
    assert ck("read", 1)[1] == out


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
    code, out, _ = ck("read", 1)
    assert code == 0 and "(cut:" not in out and len(out.rstrip("\n")) <= cli.READ_MAX
    assert "b" * board.BODY_MAX in out and "r" * board.BODY_MAX in out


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


def test_usage_counts_reads_and_citations_of_another_projects_posts(ck, home, monkeypatch):
    from ck import board
    from ck.provenance import Author

    con = board.open_board(home)
    board.add_post(con, Author("seed", None, None, "backend", None), "From another project", "body", [])  # 1
    board.add_post(con, Author("seed", None, None, None, None), "From outside any repository", "body", [])  # 2
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:delegated-task:command%3Amcp%3Aaaaaaaaa-1%3Adelegate-task%3Abbbbbbbb-2")
    ck("post", "From this project", "body", "--cites", "1,2")  # 3
    for post_id in (1, 2, 3):
        ck("read", post_id)
    out = ck("usage")[1]
    # Counted among those with a project on both sides: read #1 crosses, read #3 does not.
    assert ("\nAcross projects: 1 of 2 reads and 1 of 1 citations took a post from another project. "
            "Left out, a project unknown or the post gone: reads 1, citations 1.\n") in out
    assert " · T3 bbbbbbbb\n" in out  # a delegated thread shows by its own id, not by its parent's
    monkeypatch.setenv("T3CODE_THREAD_ID", "cccccccc-3")
    monkeypatch.setenv("AI_AGENT", "pi")
    ck("read", 1)
    assert "\nAcross projects: 2 of 3 reads" in (out := ck("usage")[1]) and " · T3 cccccccc\n" in out
    board.purge(home, [1])  # its reads and its citation stay in the log, with nothing left to compare
    assert ("\nAcross projects: 0 of 1 reads and 0 of 0 citations took a post from another project. "
            "Left out, a project unknown or the post gone: reads 3, citations 2.\n") in ck("usage")[1]


def test_outputs_name_the_next_command(ck):
    out = ck("search", "anything")[1]
    assert "ck post" in out  # empty board
    out = ck("post", "A finding", "Evidence.")[1]
    assert "ck reply 1" in out
    out = ck("search", "finding")[1]
    assert "ck read <id>" in out and "--cites <id>" in out


def test_help_runs_and_leaves_purge_out():
    out = subprocess.run([sys.executable, "-m", "ck", "--help"], capture_output=True, text=True, check=True).stdout
    for command in ("brief", "search", "read", "feed", "post", "reply", "flag", "hold", "release", "list", "usage",
                    "web"):
        assert f"  {command} " in out
    assert "purge" not in out
