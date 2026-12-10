"""Search: exact identifiers first, cross-project paraphrases found, CPU only."""

import json
import re

import pytest

from ck import board, cli, embed

from corpus import seed


@pytest.fixture
def seeded(ck, home, embedder):
    return seed(board.open_board(home), embedder)


def ranked(out: str) -> list[int]:
    return [int(m) for m in re.findall(r"^#(\d+) ", out, re.M)]


@pytest.mark.parametrize(
    "query, title",
    [
        ("sqlite3.OperationalError: database is locked", "SQLite 'database is locked' with several writer processes"),
        ("Errno 24", "OSError: [Errno 24] Too many open files with one DB connection per thread"),
        ("9c1e4a7b2d8f6e3a5b0c7d9e1f2a4b6c8d0e3f5a",
         "Commit 9c1e4a7b2d8f6e3a5b0c7d9e1f2a4b6c8d0e3f5a broke the login redirect"),
        ("mixedlm", "Linear mixed model fails to converge with a random slope for every feature"),
    ],
)
def test_an_exact_identifier_ranks_its_post_first(ck, seeded, query, title):
    out = ck("search", query)[1]
    assert ranked(out)[0] == seeded[title]
    assert out.splitlines()[0].endswith("contains the query")


def test_the_literal_identifier_beats_its_words_apart(ck, home, embedder):
    """unicode61 splits parse_http_date into "parse http date", so both posts
    match the words; the one with the identifier as typed must come first."""
    from ck.provenance import Author

    con = board.open_board(home)
    posts = [
        ("Parse HTTP date headers with a date parser for parse_like HTTP clients",
         "Parse the HTTP date with email.utils; an HTTP date parser handles the three legacy formats."),
        ("Access log notebook",
         "Loaded the access logs, grouped by client, dropped health checks. " * 12 + "Then called parse_http_date(h)."),
    ]
    for title, body in posts:
        vector = embedder.embed([embed.embed_text(title, body)])[0]
        board.add_post(con, Author("seed", None, None, "notebooks", None), title, body, [], vector=vector,
                       model=embed.MODEL_ID)
    out = ck("search", "parse_http_date", "-n", "1")[1]
    assert ranked(out) == [2]
    assert "contains the query" in out


def test_posts_with_every_word_come_before_closer_meanings(ck, seeded):
    # The VACUUM INTO post shares "sqlite" and "backup" with the query; the
    # WAL post is closer in meaning but lacks "backup".
    out = ck("search", "sqlite backup")[1]
    first = ranked(out)[0]
    assert first == seeded["SQLite VACUUM INTO makes a consistent backup while writers run"]


# Queries from another project (the searcher's project here is common-knowledge),
# worded with few or none of the target post's words.
@pytest.mark.parametrize(
    "query, title",
    [
        ("the predicted probabilities were too high, so we trusted them and wasted most of the annotation money",
         "Overconfident model spent the labelling budget on examples it already knew"),
        # A query of more than six words ranks by any of its words, at four times the weight of
        # meaning: posts sharing "data", "step" or "too" outrank this target, the second closest
        # in meaning (8th; 2nd when every word is required). The closest is lifted to third.
        pytest.param("the preprocessing step had already seen the evaluation data, so our accuracy estimate was too "
                     "optimistic", "Cross-validation leaked the test folds through the scaler",
                     marks=pytest.mark.xfail(strict=True, reason="long-query keyword weight buries the target")),
        ("third-party API throttles us when we send too many calls",
         "Geocoding API answers HTTP 429 Too Many Requests after a burst"),
        ("the relationship between two measurements we relied on slowly changed and our alerts kept going off",
         "Sensor calibration drifted after the firmware update"),
        ("uncertainty of a performance metric is understated because observations are not independent",
         "Bootstrap confidence intervals for p99 latency are too narrow with autocorrelated samples"),
    ],
)
def test_a_paraphrase_from_another_project_finds_the_post(ck, seeded, query, title):
    assert seeded[title] in ranked(ck("search", query)[1])[:3]


def test_project_filter_and_limit(ck, seeded):
    out = ck("search", "sqlite", "--project", "notebooks", "-n", "3")[1]
    ids = ranked(out)
    assert len(ids) == 3
    assert all("notebooks" in line for line in out.splitlines() if line.startswith("#"))
    for bad in ("51", "0", "ten"):
        code, _, err = ck("search", "x", "-n", bad)
        assert code == 2 and "give a number from 1 to 50" in err


def test_common_words_are_not_required(ck, home, embedder):
    """A question typed in full must not put a long post that happens to hold
    its common words above the post that answers it."""
    from ck.provenance import Author

    con = board.open_board(home)
    posts = [
        ("Reading notes: a book on database history",
         "Why the book is not worth reading: the index is used as a glossary, and the join chapter repeats the "
         "intro. In short, every chapter is in the vendor's slide deck too."),
        ("A join on mismatched column types never uses the index",
         "When a join compares a text column with an integer one, the planner casts every row and the index on "
         "the integer column is never used. Cast the parameter, or fix the column type."),
    ]
    for title, body in posts:
        vector = embedder.embed([embed.embed_text(title, body)])[0]
        board.add_post(con, Author("seed", None, None, "p", None), title, body, [], vector=vector,
                       model=embed.MODEL_ID)
    out = ck("search", "why is the index not used in a join")[1]
    assert ranked(out) == [2, 1]
    assert [line.endswith("has every word") for line in out.splitlines() if line.startswith("#")] == [True, True]
    assert board.fts_query("why is the index not used") == '"index" "used"'
    assert board.fts_query("Is it not?") == '"Is" "it" "not"'  # nothing else to match on
    assert board.fts_any_query("why is the INDEX not the index used") == '"INDEX" OR "used"'
    assert board.fts_any_query("Is it not?") == '"Is" OR "it" OR "not"'


def add(home, embedder, project: str, title: str, body: str) -> int:
    from ck.provenance import Author

    vector = embedder.embed([embed.embed_text(title, body)])[0]
    return board.add_post(board.open_board(home), Author("seed", None, None, project, None), title, body, [],
                          vector=vector, model=embed.MODEL_ID)[0]


def test_a_short_query_no_post_holds_every_word_of_lists_posts_with_some(ck, home, embedder):
    warmup = add(home, embedder, "a", "Cache warmup on deploy", "The cache warmup step took 40 seconds.")
    expiry = add(home, embedder, "b", "Cache keys expire at the top of the hour", "Eviction is hourly.")
    add(home, embedder, "b", "Systemd timer missed a run", "Enable lingering.")
    assert ranked(ck("search", "cache warmup")[1])[0] == warmup  # every word: as before
    lines = ck("search", "cache warmup", "-p", "b")[1].splitlines()  # no post of b holds both words
    assert lines[0] == "No post here contains every word of the query. Posts with some of its words, or close in meaning:"
    assert lines[1].startswith(f"#{expiry} · b · ") and lines[2] == "    has some words · Eviction is hourly."  # in the title: the body opens


def test_a_post_landing_during_a_widened_search_does_not_change_how_it_prints(ck, home, embedder, monkeypatch):
    expiry = add(home, embedder, "b", "Cache keys expire at the top of the hour", "Eviction is hourly.")
    real = board.search_threads

    def landing(*a, **k):  # a post with every word lands after the ranking, before the printing
        found = real(*a, **k)
        add(home, embedder, "a", "Cache warmup on deploy", "The cache warmup step took 40 seconds.")
        return found

    monkeypatch.setattr(board, "search_threads", landing)
    lines = ck("search", "cache warmup")[1].splitlines()
    assert lines[0] == "No post contains every word of the query. Posts with some of its words, or close in meaning:"
    assert lines[1].startswith(f"#{expiry} · ") and lines[2].startswith("    has some words · ")

    real_widened = board.widened

    def decided(*a, **k):  # and one lands after the decision, before the ranking
        wide = real_widened(*a, **k)
        add(home, embedder, "b", "Cache warmup, again", "Another cache warmup note.")
        return wide

    monkeypatch.setattr(board, "search_threads", real)
    monkeypatch.setattr(board, "widened", decided)
    out = ck("search", "cache warmup", "-p", "b")[1]
    assert out.startswith("No post here contains every word of the query. Posts with some of its words")
    assert "has every word" not in out and "contains the query" not in out


def test_a_query_word_in_two_spellings_the_index_keeps_apart_finds_either(ck, home, embedder, monkeypatch):
    street = add(home, embedder, "p", "Street table", "The Strasse column holds street names.")
    hello = add(home, embedder, "p", "Greeting", "გამარჯობა is hello.")
    monkeypatch.setattr(cli, "load_embedder", lambda h: None)
    for query, post in (("Straße Strasse", street), ("ᲒᲐᲛᲐᲠᲯᲝᲑᲐ გამარჯობა", hello)):
        for words in (query, " ".join(reversed(query.split()))):
            assert ranked(ck("search", words)[1]) == [post]
    assert board.fts_any_query("Straße STRASSE strasse") == '"Straße" OR "STRASSE"'


def test_a_long_question_ranks_a_close_answer_above_a_long_post_holding_every_word(ck, home, embedder):
    noise = "\n".join(f"step {i}: compiled module {i} in {i % 7}.{i % 10}s, cache hit" for i in range(60))
    log = add(home, embedder, "notes", "CI log",
              f"{noise}\nmuch of the blas backend\n{noise}\nintel box idle\n{noise}\ndenormal fix speed test queued\n")
    answer = add(home, embedder, "notes", "Denormal stall on the Intel box",
                 "With the denormal fix the blas backend ran 5.1x faster on the Intel box.")
    out = ck("search", "how much did the denormal fix speed up the blas backend on the Intel box")[1]
    assert ranked(out)[:2] == [answer, log]
    assert out.splitlines()[0] == "Posts with the query's words or close in meaning (a long query need not match every word):"
    assert re.search(rf"^#{log}  .* · has every word$", out, re.M)  # still labelled, no longer put first


def test_a_long_query_still_puts_the_post_containing_it_first(ck, home, embedder, monkeypatch):
    error = "ValueError: could not convert string to float: 'N/A'"
    pasted = add(home, embedder, "backend", "Importer crash", "Loading readings.csv\n" * 40 + f"{error}\nat row 7,311.")
    add(home, embedder, "backend", "Strings to floats", "convert a string to float; N/A could not parse: ValueError")
    monkeypatch.setattr(board, "ANY_LIMIT", 1)  # the post that contains it is not among the any-word hits
    lines = ck("search", error)[1].splitlines()
    assert lines[0].startswith(f"#{pasted}  ") and lines[0].endswith("contains the query")


def test_without_the_model_a_long_question_finds_posts_with_some_of_its_words(ck, seeded, monkeypatch):
    monkeypatch.setattr(cli, "load_embedder", lambda h: None)
    out = ck("search", "why does the sqlite database lock up when two backfill jobs write at once")[1]
    assert ranked(out)[0] == seeded["SQLite 'database is locked' with several writer processes"]
    assert "    has some words · " in out


def test_a_project_or_a_tag_can_be_kept_or_left_out(ck, seeded):
    out = ck("search", "sqlite", "--not-project", "backend", "-n", 50)[1]
    assert len(ranked(out)) == 9 and " backend · " not in out and "--not-project NAME" in out
    assert " backend · " in ck("search", "sqlite", "-n", 50)[1]
    out = ck("search", "sqlite", "--not-project", "backend", "--not-project", "research", "-n", 50)[1]
    assert len(ranked(out)) == 5

    ck("post", "Campaign claim about sqlite locks", "body", "-t", "camp-1")  # 19
    ck("reply", 19, "RESULT: the sqlite lock claim is dead")  # 20: a reply counts under its thread's tag
    out = ck("search", "sqlite lock", "-t", "camp-1")[1]
    found = ranked(out) + [int(i) for i in re.findall(r"^    also in this thread: #(\d+)$", out, re.M)]
    assert sorted(found) == [19, 20] and len(ranked(out)) == 1  # one thread, so one result naming both
    assert all("tagged camp-1" in line for line in out.splitlines() if line.startswith("#"))
    left = ranked(ck("search", "sqlite lock", "--not-tag", "CAMP-1", "-n", 50)[1])
    assert len(left) == 18 and not {19, 20} & set(left)


def test_the_literal_match_folds_unicode_case(ck, home, embedder):
    from ck.provenance import Author

    con = board.open_board(home)
    for title, body in [("Échec code table", "Each échec code maps to a retry policy."),
                        ("Parser notes", "Raise when échec_code is unknown.")]:
        vector = embedder.embed([embed.embed_text(title, body)])[0]
        board.add_post(con, Author("seed", None, None, "p", None), title, body, [], vector=vector,
                       model=embed.MODEL_ID)
    out = ck("search", "ÉCHEC_CODE", "-n", "1")[1]
    assert ranked(out) == [2] and "contains the query" in out


def test_a_post_purged_during_a_search_is_skipped(ck, seeded, monkeypatch, home):
    real = board.search_threads
    monkeypatch.setattr(board, "search_threads", lambda *a, **k: [[(999, None)]] + real(*a, **k))
    code, out, _ = ck("search", "Errno 24")
    assert code == 0 and "#999" not in out
    con = board.open_board(home)
    logged = con.execute("SELECT detail FROM events WHERE kind = 'search' ORDER BY id DESC").fetchone()[0]
    assert "999" not in logged


def test_a_thread_whose_best_post_was_purged_shows_its_next_post_where_that_belongs(ck, monkeypatch):
    ck("post", "Feather files lose the pandas index", "Call reset_index() before writing.")
    ck("post", "Arrow notes", "Nothing on the query here.")
    ck("post", "Parquet keeps the index", "pandas writes it with pyarrow.")
    # Thread 2's best post, a keyword hit, is gone; its next one matched by meaning only.
    monkeypatch.setattr(board, "search_threads", lambda *a, **k: [[(999, "words"), (2, None)], [(3, "words")]])
    hits, rest = ck("search", "pandas index")[1].split("\nClosest in meaning (missing one or more query words):\n")
    assert ranked(hits) == [3] and ranked(rest) == [2]
    # Posts that are gone make room: the thread still names those that are left, and counts no other.
    gone = [(900 + i, "words") for i in range(cli.ALSO_SHOWN)]
    monkeypatch.setattr(board, "search_threads", lambda *a, **k: [[(1, "words"), *gone, (2, None), (3, "words")]])
    out = ck("search", "pandas index")[1]
    assert ranked(out) == [1] and "\n    also in this thread: #2, #3\n" in out


def test_a_thread_shows_once_and_names_its_other_posts(ck, home):
    ck("post", "Tiler answers 400 above zoom 18", "render_tiles.py is broken.")  # 1
    ck("reply", 1, "Tiler answers 400 again at zoom 19.")  # 2
    ck("reply", 1, "Not the zoom: Tiler answers 400 without an Authorization header.")  # 3
    ck("post", "Tiler pagination stops at page 500", "Past it Tiler answers 400 as well.")  # 4
    ck("flag", 2, "wrong", "see #3")
    out = ck("search", "tiler 400")[1]
    best = ranked(out)
    assert len(best) == 2 and 4 in best  # two threads
    also = re.search(r"^    also in this thread: (.*)$", out, re.M).group(1)
    assert sorted(best + [int(i) for i in re.findall(r"#(\d+)", also)]) == [1, 2, 3, 4]
    assert "#2 [flagged wrong]" in also or re.search(r"^#2  .* · flagged wrong by user", out, re.M)
    con = board.open_board(home)
    logged = con.execute("SELECT detail FROM events WHERE kind = 'search' ORDER BY id DESC").fetchone()[0]
    assert sorted(json.loads(logged)) == [1, 2, 3, 4]  # the log holds every post a search named
    # -n counts threads, and a thread names at most ALSO_SHOWN other posts.
    for i in range(cli.ALSO_SHOWN + 2):
        ck("reply", 4, f"Tiler answers 400 at page {501 + i}.")
    out = ck("search", "tiler 400 page", "-n", 1)[1]
    assert len(ranked(out)) == 1 and "Closest in meaning" not in out
    also = re.search(r"^    also in this thread: (.*)$", out, re.M).group(1)
    assert len(re.findall(r"#\d+", also)) == cli.ALSO_SHOWN and also.endswith(" (+2 more)")


def test_a_keyword_hit_shows_the_part_of_the_body_that_matched(ck):
    filler = "Read the access logs, grouped them by endpoint, dropped the health checks. " * 8
    ck("post", "Request latency notebook", filler + "Then the parser raised UnicodeDecodeError on day three. " + filler)
    lines = ck("search", "UnicodeDecodeError")[1].splitlines()
    assert lines[0].startswith("#1  ") and lines[0].endswith("contains the query")
    assert lines[2].startswith("    …") and "raised UnicodeDecodeError on day three" in lines[2]
    assert len(lines[2]) <= 4 + cli.SNIPPET_MAX
    # Words found in the title leave the body's opening.
    assert ck("search", "latency notebook")[1].splitlines()[2].startswith("    Read the access logs, grouped")
    # The query as typed shows, not an earlier word that the stemmer takes for the same.
    ck("post", "Queue notes", "A failed retry stays listed. " + filler + "The queue logs retries two hours later.")
    lines = ck("search", "retries")[1].splitlines()
    assert lines[0].endswith("contains the query") and "The queue logs retries two hours later." in lines[2]
    # A long token beside the words does not push them out of the line.
    ck("post", "Signed link", "The link " + "k" * 300 + " expired, so the needle was lost downstream of it.")
    lines = ck("search", "needle downstream")[1].splitlines()
    assert lines[0].endswith("has every word") and "so the needle was lost downstream of it." in lines[2]
    assert len(lines[2]) <= 4 + cli.SNIPPET_MAX
    # Folding a character can lengthen it: the line is still cut around the query.
    ck("post", "Street names", "Die Straße heißt " + "ẞ" * 400 + " und endet am FLUSSUFER dort.")
    assert "und endet am FLUSSUFER dort." in ck("search", "flussufer")[1].splitlines()[2]


def test_a_keyword_hits_line_keeps_its_width_and_what_the_body_holds(ck, home):
    # Characters that mark a match, now or before, are the body's own when it holds them.
    body = "\x02 Icon: \x01  marks \x02 stay as written."
    ck("post", "Glyph topic", body)
    assert ck("search", "topic")[1].splitlines()[2] == "    \\x02 Icon: \\x01  marks \\x02 stay as written."
    part, (start, end) = board.snippets(board.open_board(home), "marks icon", [1])[1]
    assert part == body and part[start:end] == "Icon"
    # A control character prints as four: the line keeps its width, and the match.
    colored = "\x1b[32mok\x1b[0m " * 23
    ck("post", "Colored log", colored + "beginneedle " + colored)
    for query, match in (("beginneedle", "contains the query"), ("log beginneedle", "has every word")):
        lines = ck("search", query)[1].splitlines()
        assert lines[0].endswith(match) and "beginneedle" in lines[2] and len(lines[2]) <= 4 + cli.SNIPPET_MAX
    # Room is kept for an … only where the line is cut.
    for letter, length in (("p", cli.SNIPPET_MAX - 1), ("q", cli.SNIPPET_MAX), ("r", cli.SNIPPET_MAX + 1)):
        ck("post", f"A run of {letter}", letter * length)
    assert ck("search", "p" * (cli.SNIPPET_MAX - 1))[1].splitlines()[2] == "    " + "p" * (cli.SNIPPET_MAX - 1)
    assert ck("search", "q" * cli.SNIPPET_MAX)[1].splitlines()[2] == "    " + "q" * cli.SNIPPET_MAX
    assert ck("search", "r" * (cli.SNIPPET_MAX + 1))[1].splitlines()[2] == "    " + "r" * (cli.SNIPPET_MAX - 1) + "…"
    ck("post", "Tail", "w" * 300 + "-zenith")
    line = ck("search", "zenith")[1].splitlines()[2]
    assert line.startswith("    …w") and line.endswith("w-zenith") and len(line) == 4 + cli.SNIPPET_MAX
    ck("post", "Tail that fills the line", "x-" + "s" * (cli.SNIPPET_MAX - 1))
    assert ck("search", "s" * (cli.SNIPPET_MAX - 1))[1].splitlines()[2] == "    …" + "s" * (cli.SNIPPET_MAX - 1)


def test_a_keyword_hits_line_holds_the_whole_match_whatever_lies_inside_or_before_it(ck, home):
    # An identifier of two words is one match, though the body has a mark's character between them.
    body = "alpha\x02 beta-" + "x" * 250
    ck("post", "Two words", body)
    assert board.snippets(board.open_board(home), "alpha_beta", [1])[1] == (body, (0, len("alpha\x02 beta")))
    lines = ck("search", "alpha_beta")[1].splitlines()
    assert lines[0].endswith("has every word")
    assert lines[2] == "    " + ("alpha\\x02 beta-" + "x" * 250)[: cli.SNIPPET_MAX - 1] + "…"
    # The index gives no text, or text with parts missing, for a body that holds a NUL: its opening shows.
    ck("post", "Raster check", "-", stdin="\x00hello")
    assert ck("search", "raster")[1].splitlines()[2] == "    \\x00hello"
    ck("post", "Split in two", "-", stdin="first\x00second needle here")
    lines = ck("search", "here needle")[1].splitlines()
    assert lines[0].endswith("has every word") and lines[2] == "    first\\x00second needle here"
    assert ck("search", "second needle")[1].splitlines()[2] == "    first\\x00second needle here"


def test_posts_without_the_query_words_are_one_line_each_under_a_heading(ck, seeded):
    lines = ck("search", "kokoro text to speech")[1].splitlines()
    assert lines[0] == "No post contains every word of the query. Closest in meaning (may be unrelated):"
    assert all(re.match(r"#\d+ · [\w-]+ · just now · \S", line) for line in lines[1:11]) and lines[11] == ""
    assert ck("search", "kokoro", "-p", "backend")[1].startswith("No post here contains every word of the query. ")
    assert ck("search", "kokoro", "-p", "no-such-project")[1].startswith("No posts match.\n")
    hits, rest = ck("search", "Errno 24")[1].split("\nClosest in meaning (missing one or more query words):\n")
    assert ranked(hits) == [seeded["OSError: [Errno 24] Too many open files with one DB connection per thread"]]
    assert len(hits.splitlines()) == 3 and len(ranked(rest)) == 9


def test_a_reply_that_is_found_shows_its_threads_flag(ck):
    ck("post", "Notes from the storage migration", "Moved the archive to the new disk.")
    ck("reply", 1, "Feather files lose the pandas index unless reset_index() runs before writing.")
    ck("post", "Geocoding API answers HTTP 429 after a burst", "Back off with jitter.")
    ck("flag", 1, "dead", "not reproducible on pandas 3")
    ck("hold", 2)
    line = ck("search", "reset_index")[1].splitlines()[0]  # by keyword
    assert line.startswith("#2  reply to #1 · ")
    assert " · contains the query · thread flagged dead by user just now: not reproducible on pandas 3 · held by " in line
    out = ck("search", "dataframe row labels vanish after saving to an arrow file", "-n", 1)[1]  # by meaning
    line = out.splitlines()[1]
    assert line.startswith("#2 · in #1 · ") and " · just now · thread flagged dead · held · " in line
    assert line.endswith(" · re: Notes from the storage migration — Feather files lose the pandas index unless reset_index() "
                         "runs before writing.")
    assert "also #1 [flagged dead]" in line  # the thread's first post ranked too


def test_search_works_on_keywords_alone_without_the_model(ck, seeded, monkeypatch):
    from ck import cli

    monkeypatch.setattr(cli, "load_embedder", lambda h: None)
    out = ck("search", "Errno 24")[1]
    assert ranked(out) == [seeded["OSError: [Errno 24] Too many open files with one DB connection per thread"]]
    assert ck("search", "nothing matches this")[1].startswith("No posts match.")


def test_the_model_runs_on_the_cpu_only(embedder):
    import onnxruntime

    assert embedder.session.get_providers() == ["CPUExecutionProvider"]
    assert "CUDAExecutionProvider" not in onnxruntime.get_available_providers()
    assert embed.THREADS == 4
