"""Search: exact identifiers first, cross-project paraphrases found, CPU only."""

import re

import pytest

from ck import board, embed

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
        ("the preprocessing step had already seen the evaluation data, so our accuracy estimate was too optimistic",
         "Cross-validation leaked the test folds through the scaler"),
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


def test_a_project_or_a_tag_can_be_kept_or_left_out(ck, seeded):
    out = ck("search", "sqlite", "--not-project", "backend", "-n", 50)[1]
    assert len(ranked(out)) == 9 and "  backend · " not in out and "--not-project NAME" in out
    out = ck("search", "sqlite", "--not-project", "backend", "--not-project", "research", "-n", 50)[1]
    assert len(ranked(out)) == 5

    ck("post", "Campaign claim about sqlite locks", "body", "-t", "camp-1")  # 19
    ck("reply", 19, "RESULT: the sqlite lock claim is dead")  # 20: a reply counts under its thread's tag
    out = ck("search", "sqlite lock", "-t", "camp-1")[1]
    assert sorted(ranked(out)) == [19, 20]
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
    real = board.search
    monkeypatch.setattr(board, "search", lambda *a, **k: [(999, None)] + real(*a, **k))
    code, out, _ = ck("search", "Errno 24")
    assert code == 0 and "#999" not in out
    con = board.open_board(home)
    logged = con.execute("SELECT detail FROM events WHERE kind = 'search' ORDER BY id DESC").fetchone()[0]
    assert "999" not in logged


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
