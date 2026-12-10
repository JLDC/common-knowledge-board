"""The board's store: one SQLite file, its schema, and every read and write.

Every write runs in BEGIN IMMEDIATE with a busy timeout and a short retry,
so several sessions can write at once. Slow work (embedding) happens before
a write transaction opens. The keyword index and the vectors are derived
from the posts table and can be rebuilt from it.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .provenance import Author

TITLE_MAX = 300  # a title states the finding; 200 turned away one post in eight (2026-11-22)
BODY_MAX = 10_000
TAGS_MAX = 8
TAG_MAX = 40
REASON_MAX = 500
FLAG_KINDS = ("wrong", "outdated", "solved", "dead", "review", "confirmed", "ok")
# A post with one of these as its latest flag is settled: nobody need take it up.
CLOSING_KINDS = ("wrong", "outdated", "solved", "dead", "confirmed")
# Holds live in the flags table as rows of these two kinds, with `until` set on
# a hold. They are not flags: every query for a post's flags leaves them out.
IS_HOLD = "kind IN ('hold', 'release')"
NOT_HOLD = "kind NOT IN ('hold', 'release')"
HOLD_MINUTES = 120  # the default: a probe or a review fits, and a dropped hold frees the same day
HOLD_MAX_MINUTES = 24 * 60
STATES = ("held", "free", "review", "dead", "confirmed", "solved", "wrong", "outdated")
BUSY_TIMEOUT_MS = 5000
BEGIN_ATTEMPTS = 5
RRF_K = 60
BACKUP_KEEP = 14
BACKUP_NAME = re.compile(r"board-\d{8}T\d{6}Z\.db")
# Files ck creates: writable by the accounts that a directory's ACL names (see
# README, "Sharing the board with another account"), and by no one else.
SHARED_MODE = 0o660


class BoardError(Exception):
    """A refusal or failure the user should read; the message names a next step."""


MIGRATIONS = [
    [
        """CREATE TABLE posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_id INTEGER,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '',
            agent TEXT NOT NULL,
            session TEXT,
            t3_thread TEXT,
            project TEXT,
            git_commit TEXT,
            created_at TEXT NOT NULL,
            dedupe_key TEXT UNIQUE
        )""",
        "CREATE INDEX posts_parent ON posts(parent_id)",
        """CREATE VIRTUAL TABLE posts_fts USING fts5(
            title, body, tags, content='posts', content_rowid='id', tokenize='porter unicode61'
        )""",
        """CREATE TRIGGER posts_ai AFTER INSERT ON posts BEGIN
            INSERT INTO posts_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags);
        END""",
        """CREATE TRIGGER posts_ad AFTER DELETE ON posts BEGIN
            INSERT INTO posts_fts(posts_fts, rowid, title, body, tags)
            VALUES ('delete', old.id, old.title, old.body, old.tags);
        END""",
        """CREATE TABLE flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            reason TEXT NOT NULL,
            agent TEXT NOT NULL,
            session TEXT,
            t3_thread TEXT,
            project TEXT,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX flags_post ON flags(post_id, id)",
        """CREATE TABLE embeddings (
            post_id INTEGER PRIMARY KEY,
            model TEXT NOT NULL,
            vector BLOB NOT NULL
        )""",
        # The usage log: search (query, detail = JSON result ids), read
        # (post_id), cite (post_id = cited post, detail = citing post id),
        # feed (post_id = last post listed, detail = JSON after/shown/filtered),
        # brief (query or NULL, detail = JSON shown ids/filtered).
        """CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            kind TEXT NOT NULL,
            agent TEXT NOT NULL,
            session TEXT,
            t3_thread TEXT,
            project TEXT,
            query TEXT,
            post_id INTEGER,
            detail TEXT
        )""",
        "CREATE INDEX events_at ON events(at)",
    ],
    ["ALTER TABLE flags ADD COLUMN until TEXT"],  # when a hold ends; NULL on every other row
    # Where `ck feed --unread` stopped, per session and filters: the last post and the last
    # flag row it has passed. The filters are kept as a hash (scope_hash), never as text.
    # A post's flag_mark is the highest flag row id given out when it was written (see
    # add_post): the flags after it are those above, whatever the clock said, and marks
    # never decrease from one post to the next. Posts from before get the highest flag id
    # written before their time (a flag of the same millisecond counts as after the
    # post), raised to the mark of any earlier post, in one pass over both tables in
    # time order. Pages of flags by such marks have none between two, even when a post
    # that ended one is gone and the next starts at the post before it.
    [
        "ALTER TABLE posts ADD COLUMN flag_mark INTEGER",
        """UPDATE posts SET flag_mark = marks.mark FROM (
               SELECT post_id, max(coalesce(timed, 0)) OVER (ORDER BY post_id ROWS UNBOUNDED PRECEDING) AS mark
               FROM (SELECT post_id, flag_id IS NULL AS is_post,
                            max(flag_id) OVER (ORDER BY at, flag_id IS NOT NULL ROWS UNBOUNDED PRECEDING) AS timed
                     FROM (SELECT created_at AS at, id AS flag_id, NULL AS post_id FROM flags
                           UNION ALL SELECT created_at, NULL, id FROM posts))
               WHERE is_post
           ) AS marks WHERE marks.post_id = posts.id""",
        """CREATE TABLE cursors (
            session TEXT NOT NULL,
            scope_hash TEXT NOT NULL,
            last_post_id INTEGER NOT NULL,
            last_flag_id INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (session, scope_hash)
        )""",
    ],
]
SCHEMA_VERSION = len(MIGRATIONS)


def home() -> Path:
    return Path(os.environ.get("CK_HOME") or Path.home() / ".local/share/common-knowledge")


def db_path(home_dir: Path) -> Path:
    return home_dir / "board.db"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def local_time(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")


def _busy(e: sqlite3.OperationalError) -> bool:
    return getattr(e, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (
        "locked" in str(e)
    )


def _backoff(attempt: int) -> None:
    time.sleep(random.uniform(0.05, 0.2) * (attempt + 1))


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return con


def write(con: sqlite3.Connection, fn):
    """Run fn(con) in one BEGIN IMMEDIATE transaction, retrying a busy start."""
    for attempt in range(BEGIN_ATTEMPTS):
        try:
            con.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as e:
            if not _busy(e) or attempt == BEGIN_ATTEMPTS - 1:
                raise
            _backoff(attempt)
    try:
        result = fn(con)
        con.execute("COMMIT")
        return result
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


def open_board(home_dir: Path) -> sqlite3.Connection:
    """Open the board, creating the file and schema on first use."""
    home_dir.mkdir(parents=True, exist_ok=True)
    # SQLite would create the file 0644, which caps an ACL granting another
    # account write access at read-only; its -wal and -shm copy this mode.
    with contextlib.suppress(FileExistsError):
        os.close(os.open(db_path(home_dir), os.O_CREAT | os.O_EXCL | os.O_WRONLY, SHARED_MODE))
    con = connect(db_path(home_dir))
    for attempt in range(BEGIN_ATTEMPTS):
        try:
            con.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as e:
            if not _busy(e) or attempt == BEGIN_ATTEMPTS - 1:
                raise
            _backoff(attempt)
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise BoardError(
            f"{db_path(home_dir)} has schema {version}, newer than this ck ({SCHEMA_VERSION}). "
            "Install the current ck: uv tool install --reinstall --managed-python --python 3.14 "
            "git+https://github.com/jldc/common-knowledge-board"
        )
    if version < SCHEMA_VERSION:
        write(con, _migrate)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    version = con.execute("PRAGMA user_version").fetchone()[0]  # re-read under the lock
    for statements in MIGRATIONS[version:]:
        for statement in statements:
            con.execute(statement)
    con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextlib.contextmanager
def board_lock(home_dir: Path, shared: bool = False):
    """Backup and purge hold it exclusively, so no backup copies a post being
    purged. A search, or a brief given a query, holds it shared, so the query
    it logs cannot land after a purge has cleared quoted text."""
    home_dir.mkdir(parents=True, exist_ok=True)
    with open(home_dir / "board.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


# Writing


def check_post(title: str, body: str, tags: list[str]) -> list[str]:
    """Validate a post before any slow work; return the cleaned tags."""
    if len(title) > TITLE_MAX:
        raise BoardError(
            f"The title has {len(title)} characters; the cap is {TITLE_MAX}. Keep the finding in the title "
            "and move the detail into the body."
        )
    if len(body) > BODY_MAX:
        raise BoardError(
            f"The body has {len(body):,} characters; the cap is {BODY_MAX:,}. Put long output in a file "
            "and post its path with a short summary of what it shows."
        )
    cleaned = [t.strip() for t in tags if t.strip()]
    if len(cleaned) > TAGS_MAX or any(len(t) > TAG_MAX for t in cleaned):
        raise BoardError(f"Use at most {TAGS_MAX} tags of at most {TAG_MAX} characters each.")
    return cleaned


def thread_root(con: sqlite3.Connection, post_id: int) -> tuple[int, str]:
    """Return (root id, root title) of the thread holding post_id."""
    row = con.execute("SELECT id, parent_id, title FROM posts WHERE id = ?", (post_id,)).fetchone()
    if row is None:
        raise BoardError(f"No post #{post_id}. Find posts with: ck search <words>")
    if row[1] is None:
        return row[0], row[2]
    root = con.execute("SELECT title FROM posts WHERE id = ?", (row[1],)).fetchone()
    return row[1], root[0] if root else ""


def add_post(
    con: sqlite3.Connection,
    author: Author,
    title: str,
    body: str,
    tags: list[str],
    parent_id: int | None = None,
    cites: list[int] = (),
    vector=None,
    model: str | None = None,
    corrects: list[int] = (),
) -> tuple[int, bool]:
    """Insert a post or reply; return (id, created). A retry is not a new post.

    A reply always attaches to its thread's root. The dedupe key covers the
    session and the content, so only a repeat from the same session matches.
    Each post in corrects is flagged wrong in the same transaction, with the
    new post as the reason.
    """
    tags = check_post(title, body, tags)

    def tx(c):
        root = thread_root(c, parent_id)[0] if parent_id is not None else None
        for other in (*cites, *corrects):
            thread_root(c, other)
        key = None
        if author.session:
            content = [author.agent, author.session, root, title, body, tags, sorted(cites)]
            payload = json.dumps(content + ([sorted(corrects)] if corrects else []))
            key = hashlib.sha256(payload.encode()).hexdigest()
            row = c.execute("SELECT id FROM posts WHERE dedupe_key = ?", (key,)).fetchone()
            if row:
                return row[0], False
        at = now()
        post_id = c.execute(
            """INSERT INTO posts (parent_id, title, body, tags, agent, session, t3_thread, project,
               git_commit, created_at, dedupe_key, flag_mark)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,
                       (SELECT coalesce(max(seq), 0) FROM sqlite_sequence WHERE name = 'flags'))""",
            (root, title, body, " ".join(tags), author.agent, author.session, author.t3_thread,
             author.project, author.git_commit, at, key),
        ).lastrowid
        if vector is not None:
            c.execute(
                "INSERT INTO embeddings (post_id, model, vector) VALUES (?,?,?)",
                (post_id, model, vector.tobytes()),
            )
        for cited in dict.fromkeys(cites):
            _event(c, author, "cite", post_id=cited, detail=str(post_id), at=at)
        for corrected in dict.fromkeys(corrects):
            _flag(c, author, corrected, "wrong", correction_reason(post_id), at)
        return post_id, True

    return write(con, tx)


def correction_reason(post_id: int) -> str:
    return f"corrected in #{post_id}"


def _flag(c, author: Author, post_id: int, kind: str, reason: str, at: str, until: str | None = None) -> int:
    return c.execute(
        """INSERT INTO flags (post_id, kind, reason, agent, session, t3_thread, project, created_at, until)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (post_id, kind, reason, author.agent, author.session, author.t3_thread, author.project, at, until),
    ).lastrowid


def add_flag(con: sqlite3.Connection, author: Author, post_id: int, kind: str, reason: str) -> int:
    if kind not in FLAG_KINDS:
        raise BoardError(f"Unknown flag {kind!r}. Use one of: {', '.join(FLAG_KINDS)}.")
    reason = reason.strip()
    if not reason or len(reason) > REASON_MAX:
        raise BoardError(f"Give a reason of 1 to {REASON_MAX} characters, e.g. \"see #45\".")

    def tx(c):
        thread_root(c, post_id)
        if kind == "confirmed":
            agent, session = c.execute("SELECT agent, session FROM posts WHERE id = ?", (post_id,)).fetchone()
            # A session is the same author under any --as name; without one, the name decides.
            own = session == author.session if session or author.session else agent == author.agent
            if own:
                raise BoardError(
                    f"#{post_id} is your own post, and confirmed tells readers that another agent checked it. "
                    f"Ask for that check: ck flag {post_id} review \"<what to check, and where>\""
                )
        return _flag(c, author, post_id, kind, reason, now())

    return write(con, tx)


# Holds: one agent takes a post to work on it, and the hold ends by itself.


def _latest_hold(c, post_id: int, at: str) -> dict | None:
    """The newest hold or release on a post; "live" says whether it still holds the post."""
    row = c.execute(
        f"""SELECT kind, reason, agent, session, created_at, until FROM flags
            WHERE post_id = ? AND {IS_HOLD} ORDER BY id DESC LIMIT 1""",
        (post_id,),
    ).fetchone()
    return _hold_row(row, at) if row else None


def _hold_row(row, at: str) -> dict:
    kind, reason, agent, session, created_at, until = row
    return dict(kind=kind, reason=reason, agent=agent, session=session, created_at=created_at, until=until,
                live=kind == "hold" and until > at)


def holder(hold: dict) -> str:
    """A holder as shown: the name with the start of its session id, since two
    sessions of one agent share the name."""
    return hold["agent"] + (f" {hold['session'][:8]}" if hold["session"] else "")


def _later(at: str, minutes: int) -> str:
    then = datetime.fromisoformat(at.replace("Z", "+00:00")) + timedelta(minutes=minutes)
    return then.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _note(text: str, required: str | None = None) -> str:
    text = " ".join(text.split())
    if len(text) > REASON_MAX or (required and not text):
        raise BoardError(required or f"Keep the note within {REASON_MAX} characters.")
    return text


def hold(con: sqlite3.Connection, author: Author, post_id: int, minutes: int = HOLD_MINUTES, note: str = "") -> dict:
    """Take the hold on a post, or renew the caller's own.

    Returns the hold now on the post. "taken" is False, and nothing was
    written, when another agent's live hold stands, or when the post's latest
    flag has settled it; that flag is then under "closed". The checks and the
    write share one transaction, so of two agents asking at once one gets it.
    A holder is an agent name with its session.
    """
    if not 1 <= minutes <= HOLD_MAX_MINUTES:
        raise BoardError(f"A hold lasts from 1 minute to {HOLD_MAX_MINUTES // 60} hours; renew it to keep it longer.")
    note = _note(note)

    def tx(c):
        thread_root(c, post_id)
        at = now()
        flag = c.execute(
            f"""SELECT kind, reason, agent, created_at FROM flags
                WHERE post_id = ? AND {NOT_HOLD} ORDER BY id DESC LIMIT 1""",
            (post_id,),
        ).fetchone()
        if flag and flag[0] in CLOSING_KINDS:  # a list read a while ago may still have shown it open
            return {"taken": False, "closed": dict(kind=flag[0], reason=flag[1], agent=flag[2], created_at=flag[3])}
        current = _latest_hold(c, post_id, at)
        mine = bool(current) and (current["agent"], current["session"]) == (author.agent, author.session)
        if current and current["live"] and not mine:
            return current | {"taken": False}
        until = _later(at, minutes)
        _flag(c, author, post_id, "hold", note, at, until)
        return dict(kind="hold", reason=note, agent=author.agent, session=author.session, created_at=at,
                    until=until, live=True, taken=True, renewed=bool(current) and current["live"])

    return write(con, tx)


def release(con: sqlite3.Connection, author: Author, post_id: int, reason: str) -> None:
    """End the caller's hold on a post, live or run out, with where they leave it."""
    reason = _note(reason, f"Say where you leave it, in 1 to {REASON_MAX} characters, e.g. \"killed, see #45\".")

    def tx(c):
        thread_root(c, post_id)
        at = now()
        current = _latest_hold(c, post_id, at)
        if not current or current["kind"] == "release":
            raise BoardError(f"Nobody holds #{post_id}. Take it with: ck hold {post_id}")
        if (current["agent"], current["session"]) != (author.agent, author.session):
            verb = "holds" if current["live"] else "held"
            raise BoardError(f"#{post_id} is not yours to release: {holder(current)} {verb} it until "
                             f"{local_time(current['until'])}. A hold ends by itself.")
        _flag(c, author, post_id, "release", reason, at)

    write(con, tx)


def _event(c, author: Author, kind: str, query=None, post_id=None, detail=None, at=None) -> None:
    c.execute(
        """INSERT INTO events (at, kind, agent, session, t3_thread, project, query, post_id, detail)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (at or now(), kind, author.agent, author.session, author.t3_thread, author.project,
         query, post_id, detail),
    )


def log_event(con: sqlite3.Connection, author: Author, kind: str, **fields) -> None:
    write(con, lambda c: _event(c, author, kind, **fields))


# Embeddings


def missing_embeddings(con: sqlite3.Connection, model: str, limit: int | None = None):
    """Return [(id, title, body)] for posts lacking a vector from model."""
    return con.execute(
        """SELECT p.id, p.title, p.body FROM posts p
           LEFT JOIN embeddings e ON e.post_id = p.id AND e.model = ?
           WHERE e.post_id IS NULL ORDER BY p.id LIMIT ?""",
        (model, -1 if limit is None else limit),
    ).fetchall()


def store_embeddings(con: sqlite3.Connection, model: str, items) -> None:
    """Store [(post id, vector)], skipping posts purged meanwhile."""

    def tx(c):
        for post_id, vector in items:
            c.execute(
                """INSERT OR REPLACE INTO embeddings (post_id, model, vector)
                   SELECT id, ?, ? FROM posts WHERE id = ?""",
                (model, vector.tobytes(), post_id),
            )
        c.execute("DELETE FROM embeddings WHERE model != ?", (model,))

    write(con, tx)


def rebuild_fts(con: sqlite3.Connection) -> None:
    write(con, lambda c: c.execute("INSERT INTO posts_fts(posts_fts) VALUES ('rebuild')"))


# Reading


# Words a long post holds whatever it is about. Requiring them would put any
# long post above the one that answers a question typed in full.
STOP_WORDS = frozenset(
    "a about after all also an and any are as at be been before but by can could did do does for from had has "
    "have how i if in into is it its just my no not of on only or our should so than that the their them then "
    "there these they this those to up was we were what when where which who why will with would you your".split()
)


LONG_QUERY = 6  # whitespace-separated parts; a longer query is a question typed in full
ANY_LIMIT = 1000  # posts the keyword half takes, best first, when it asks for any word
ANY_WEIGHT = 4  # a long query's keyword rank counts this many times its meaning rank
SEMANTIC_SLOT = 3  # in a widened search the closest in meaning ranks no lower than this,
SEMANTIC_REACH = 10  # if it ranks within this many anyway
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _words(query: str) -> list[str]:
    """The query's words, common words aside unless it has no others; punctuation is ignored."""
    words = re.findall(r"\w+", query)
    return [w for w in words if w.casefold() not in STOP_WORDS] or words


def fts_query(query: str) -> str:
    """Every word of the query must appear (implicit AND), common words aside
    unless the query has no others; punctuation is ignored."""
    return " ".join(f'"{w}"' for w in _words(query))


def fts_any_query(query: str) -> str:
    """Any word of the query may appear (OR), with the same words as fts_query; a word
    repeated in another ASCII case is asked once, any other repeat counts twice."""
    first = {}
    for w in _words(query):
        # ASCII case only: the index keeps some spellings apart that Python's case folding
        # joins (Straße and Strasse, Georgian capitals), so both stay.
        first.setdefault(w.translate(ASCII_LOWER), w)
    return " OR ".join(f'"{w}"' for w in first.values())


def _matches(con, match: str, where: str, scoped: list) -> bool:
    return con.execute(
        f"SELECT 1 FROM posts_fts f JOIN posts p ON p.id = f.rowid {ROOT} WHERE posts_fts MATCH ? AND {where} LIMIT 1",
        (match, *scoped),
    ).fetchone() is not None


def widened(con, query: str, project=None, tag=None, not_projects=(), not_tags=()) -> bool:
    """Whether the keyword half asks for any word of the query instead of every word.

    It does for a long query (more than LONG_QUERY parts: a question typed in full
    rarely has all its words in one post, and the posts that do are mostly long logs),
    and for a short one that no post holds every word of, when a post holds one of them.
    A short query that matches keeps the every-word ranking, which identifiers need."""
    where, scoped = scope(project, tag, not_projects, not_tags)
    if not fts_query(query):
        return False
    if len(query.split()) <= LONG_QUERY and _matches(con, fts_query(query), where, scoped):
        return False
    return _matches(con, fts_any_query(query), where, scoped)


def search(con, query: str, qvec=None, model=None, project=None, limit=10, tag=None, not_projects=(), not_tags=(),
           wide=None):
    """Rank posts by reciprocal rank fusion of keyword (bm25) and vector ranks.

    Returns [(post id, match)], best first, where match is "exact" (the post
    contains the query text as typed, case aside), "words" (every query word,
    common words aside) or None. Exact matches come first, then word matches,
    then the rest, so an identifier such as parse_http_date finds its posts at the
    top; within each group the fused score decides. A widened search (see
    widened) ranks by any query word instead: exact matches still come first,
    then everything else by the fused score, in which a long query's keyword
    rank weighs ANY_WEIGHT times its meaning rank. project and tag keep only
    their posts; not_projects and not_tags leave theirs out. wide, when given,
    is that decision made by the caller (False keeps every word required).
    """
    ranking = _ranked(con, query, qvec, model, project, tag, not_projects, not_tags, wide)
    return [(post_id, match) for post_id, _, match in ranking[:limit]]


def search_threads(con, query: str, qvec=None, model=None, project=None, limit=10, tag=None, not_projects=(),
                   not_tags=(), wide=None) -> list[list[tuple[int, str | None]]]:
    """The same ranking as search, with one entry per thread.

    Returns the best `limit` threads, best first. Each is its posts as
    [(post id, match)] in ranking order: the best-ranked one, then every other
    post of that thread ranked above the best post of the first thread left out.
    """
    threads: dict[int, list] = {}
    for post_id, root_id, match in _ranked(con, query, qvec, model, project, tag, not_projects, not_tags, wide):
        if root_id not in threads:
            if len(threads) == limit:
                break
            threads[root_id] = []
        threads[root_id].append((post_id, match))
    return list(threads.values())


def _ranked(con, query: str, qvec, model, project, tag, not_projects, not_tags,
            wide=None) -> list[tuple[int, int, str | None]]:
    """Every post the query reaches as (post id, id of its thread's first post, match), best first."""
    where, scoped = scope(project, tag, not_projects, not_tags)
    keyword_ids, exact, root_of = [], set(), {}
    match = fts_query(query)
    if wide is None:
        wide = widened(con, query, project, tag, not_projects, not_tags)
    if match:
        # SQLite's lower() folds ASCII only; casefold also matches ÉCHEC_CODE to échec_code.
        con.create_function("casefold", 1, lambda s: s.casefold(), deterministic=True)
        for post_id, root_id, is_exact in con.execute(
            f"""SELECT f.rowid, coalesce(p.parent_id, p.id),
                       instr(casefold(p.title || char(10) || p.body || char(10) || p.tags), ?) > 0
                FROM posts_fts f JOIN posts p ON p.id = f.rowid {ROOT}
                WHERE posts_fts MATCH ? AND {where} ORDER BY f.rank""",
            (query.strip().casefold(), match, *scoped),
        ):
            keyword_ids.append(post_id)
            root_of[post_id] = root_id
            if is_exact:
                exact.add(post_id)
    any_ids = []
    if wide and match:
        for post_id, root_id in con.execute(
            f"""SELECT f.rowid, coalesce(p.parent_id, p.id) FROM posts_fts f JOIN posts p ON p.id = f.rowid {ROOT}
                WHERE posts_fts MATCH ? AND {where} ORDER BY f.rank LIMIT {ANY_LIMIT}""",
            (fts_any_query(query), *scoped),
        ):
            any_ids.append(post_id)
            root_of[post_id] = root_id
    vector_ids = []
    if qvec is not None:
        import numpy as np

        rows = con.execute(
            f"""SELECT e.post_id, coalesce(p.parent_id, p.id), e.vector
                FROM embeddings e JOIN posts p ON p.id = e.post_id {ROOT}
                WHERE e.model = ? AND {where}""",
            (model, *scoped),
        ).fetchall()
        if rows:
            matrix = np.frombuffer(b"".join(r[2] for r in rows), dtype="<f4").reshape(len(rows), -1)
            order = np.argsort(-(matrix @ qvec), kind="stable")
            vector_ids = [rows[i][0] for i in order]
            root_of.update((r[0], r[1]) for r in rows)
    scores: dict[int, float] = {}
    for ranking in (keyword_ids, vector_ids):
        for rank, post_id in enumerate(ranking, start=1):
            scores[post_id] = scores.get(post_id, 0.0) + 1.0 / (RRF_K + rank)
    keyword = set(keyword_ids)

    def kind(p):
        return "exact" if p in exact else "words" if p in keyword else None

    if not wide:
        tier = {"exact": 0, "words": 1, None: 2}
        best = sorted(scores, key=lambda p: (tier[kind(p)], -scores[p], -p))
        return [(p, root_of[p], kind(p)) for p in best]
    # Exact matches keep their place and order; the rest is fused again with the
    # any-word ranking, which a long query weighs above meaning.
    first = sorted(exact, key=lambda p: (-scores[p], -p))
    weight = ANY_WEIGHT if len(query.split()) > LONG_QUERY else 1
    fused: dict[int, float] = {}
    for rank, post_id in enumerate(any_ids, start=1):
        fused[post_id] = weight / (RRF_K + rank)
    for rank, post_id in enumerate(vector_ids, start=1):
        fused[post_id] = fused.get(post_id, 0.0) + 1.0 / (RRF_K + rank)
    rest = sorted(fused.keys() - exact, key=lambda p: (-fused[p], -p))
    # A long query's keyword ranking can bury the post closest in meaning under posts
    # that share one rare word; lift it to SEMANTIC_SLOT if it was near anyway.
    if vector_ids and vector_ids[0] in rest[SEMANTIC_SLOT - 1 : SEMANTIC_REACH]:
        rest.remove(vector_ids[0])
        rest.insert(SEMANTIC_SLOT - 1, vector_ids[0])
    return [(p, root_of[p], kind(p)) for p in first + rest]


SNIPPET_TOKENS = 24  # words of the body shown around a keyword match
# Put around each query word in a second copy of a snippet, to find where the first one
# is. Control characters: the index splits words at them, so no word begins with one, and
# the two copies first differ exactly where the first mark is, whatever the body holds.
MATCH_START, MATCH_END = "\x01", "\x02"


def snippets(con, query: str, ids: list[int], any_word: bool = False) -> dict[int, tuple[str, tuple[int, int] | None]]:
    """For each of these posts that holds every query word (with any_word, one of them):
    the part of its body with the most of them, as the body has it, and where the first
    of them is in that part (start, end); or the body's opening and None when the words
    are in the title or tags."""
    match = fts_any_query(query) if any_word else fts_query(query)
    if not match or not ids:
        return {}
    rows = con.execute(
        f"""SELECT rowid, snippet(posts_fts, 1, '', '', '…', {SNIPPET_TOKENS}),
                   snippet(posts_fts, 1, ?, ?, '…', {SNIPPET_TOKENS}) FROM posts_fts
            WHERE posts_fts MATCH ? AND rowid IN ({",".join("?" * len(ids))})""",
        (MATCH_START, MATCH_END, match, *ids),
    )
    found = {}
    for post_id, part, marked in rows:
        start = next((i for i, (a, b) in enumerate(zip(part, marked)) if a != b), None)
        where = None
        if start is not None:
            # Past the opening mark the copies agree, one character apart, up to the closing
            # one. A match of two words (parse_date) can hold the body's own \x02 between
            # them, so the closing mark is not searched for by its character.
            length = next((i for i, (a, b) in enumerate(zip(part[start:], marked[start + 1:])) if a != b),
                          len(part) - start)
            where = (start, start + length)
        found[post_id] = (part, where)
    return found


# A reply belongs to its thread, so the root's tags count as its own.
TAGS_OF = "(' ' || lower(coalesce(root.tags, '') || ' ' || p.tags) || ' ')"
ROOT = "LEFT JOIN posts root ON root.id = p.parent_id"


def scope(project=None, tag=None, not_projects=(), not_tags=()) -> tuple[str, list]:
    """An SQL condition on posts p joined with ROOT, with its parameters:
    only posts of a project, only posts in threads with a tag, and the
    projects and tags to leave out."""
    sql, params = ["1"], []
    if project:
        sql.append("p.project = ?")
        params.append(project)
    if tag:
        sql.append(f"instr({TAGS_OF}, ' ' || lower(?) || ' ') > 0")
        params.append(tag.strip())
    for name in not_projects:
        sql.append("coalesce(p.project, '') != ?")
        params.append(name)
    for name in not_tags:
        sql.append(f"instr({TAGS_OF}, ' ' || lower(?) || ' ') = 0")
        params.append(name.strip())
    return " AND ".join(sql), params


def feed(con, after: int | None = None, project=None, tag=None, limit: int = 50, not_projects=(),
         not_tags=()) -> tuple[list[int], int]:
    """Post ids in the order written, for catching up: the first `limit` after
    an id, or without one the newest `limit`. Returns (ids, how many more follow)."""
    where, params = scope(project, tag, not_projects, not_tags)
    posts = f"FROM posts p {ROOT} WHERE {where}"
    if after is None:
        rows = con.execute(f"SELECT p.id {posts} ORDER BY p.id DESC LIMIT ?", (*params, limit))
        return [r[0] for r in rows][::-1], 0
    rows = con.execute(f"SELECT p.id {posts} AND p.id > ? ORDER BY p.id LIMIT ?", (*params, after, limit))
    ids = [r[0] for r in rows]
    total = con.execute(f"SELECT count(*) {posts} AND p.id > ?", (*params, after)).fetchone()[0]
    return ids, total - len(ids)


def by_state(con, state: str, project=None, tag=None, limit: int = 50, not_projects=(),
             not_tags=()) -> tuple[list[dict], int]:
    """The posts in one state, as summaries, and how many more there are.

    held: a live hold, the one ending soonest first. free: held before, not
    now, and no closing flag since, the latest given up or run out first.
    review: the latest flag asks for a check, those nobody holds first, then
    the longest waiting. Any other state: that kind is the post's latest
    flag, newest first. One snapshot and one reading of the clock decide which
    posts are listed and what each summary says, so the two agree.
    """
    at = now()
    con.execute("BEGIN")
    try:
        return _by_state(con, state, scope(project, tag, not_projects, not_tags), limit, at)
    finally:
        con.execute("COMMIT")


# A post's latest flag (f) and its latest hold or release (h).
STATE_JOINS = f"""LEFT JOIN flags f ON f.id = (SELECT max(id) FROM flags WHERE post_id = p.id AND {NOT_HOLD})
        LEFT JOIN flags h ON h.id = (SELECT max(id) FROM flags WHERE post_id = p.id AND {IS_HOLD})"""


def _by_state(con, state: str | tuple, scoped: tuple[str, list], limit: int, at: str,
              unheld: bool = False) -> tuple[list[dict], int]:
    """by_state inside the caller's snapshot. state may also be a tuple of flag kinds:
    posts whose latest flag is one of them, newest first. unheld keeps, of the review
    state, the posts nobody holds."""
    where, params = scoped
    live = "(h.kind = 'hold' AND h.until > ?)"
    if state == "held":
        test, order, extra = live, "h.until", [at]
    elif state == "free":
        closing = ",".join(f"'{k}'" for k in CLOSING_KINDS)
        test = f"h.id IS NOT NULL AND NOT {live} AND coalesce(f.kind, '') NOT IN ({closing})"
        # A release has no end: the time it was written is when the post came free.
        order, extra = "coalesce(h.until, h.created_at) DESC, h.id DESC", [at]
    elif state == "review":
        test, order, extra = "f.kind = 'review'", f"coalesce({live}, 0), f.id", []
        if unheld:
            test, extra = f"{test} AND NOT coalesce({live}, 0)", [at]
    elif isinstance(state, tuple):
        test, order, extra = f"f.kind IN ({','.join('?' * len(state))})", "f.id DESC", list(state)
    else:
        test, order, extra = "f.kind = ?", "f.id DESC", [state]
    posts = f"FROM posts p {ROOT} {STATE_JOINS} WHERE {where} AND {test}"
    ordered = [at] if state == "review" else []
    total = con.execute(f"SELECT count(*) {posts}", (*params, *extra)).fetchone()[0]
    rows = con.execute(f"SELECT p.id {posts} ORDER BY {order} LIMIT ?", (*params, *extra, *ordered, limit))
    ids = [r[0] for r in rows]
    info = summaries(con, ids, at)
    return [info[i] for i in ids], total - len(ids)


def latest_flag_counts(con, kinds: tuple, scoped: tuple[str, list]) -> dict[str, int]:
    """How many posts have each of these kinds as their latest flag."""
    where, params = scoped
    return dict(con.execute(
        f"""SELECT f.kind, count(*) FROM posts p {ROOT} {STATE_JOINS}
            WHERE {where} AND f.kind IN ({','.join('?' * len(kinds))}) GROUP BY f.kind""",
        (*params, *kinds),
    ))


def active_threads(con, scoped: tuple[str, list], limit: int) -> list[tuple[int, int, int, bool]]:
    """The threads with the newest posts in scope, newest first: (thread id, its newest
    post in scope, how many of its posts are in scope, whether its first post is)."""
    where, params = scoped
    return con.execute(
        f"""SELECT coalesce(p.parent_id, p.id), max(p.id), count(*), max(p.parent_id IS NULL)
            FROM posts p {ROOT} WHERE {where}
            GROUP BY coalesce(p.parent_id, p.id) ORDER BY max(p.id) DESC LIMIT ?""",
        (*params, limit),
    ).fetchall()


# Following the board: a session's own posts, the replies and flags meant for it,
# and where its `ck feed --unread` stopped.


def scope_hash(project=None, tag=None, not_projects=(), not_tags=()) -> str:
    """The filters a cursor belongs to, as a hash: the board keeps no filter text.
    Tags are matched in any ASCII case, so -t Perf and -t perf share a cursor."""
    def fold(t: str) -> str:
        return t.strip().translate(ASCII_LOWER)

    key = [project or None, fold(tag) if tag else None, sorted(set(not_projects)),
           sorted({fold(t) for t in not_tags})]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def cursor(con, session: str, scope_key: str) -> tuple[int, int] | None:
    """(last post id, last flag id) that this session's feed has passed in this scope."""
    row = con.execute("SELECT last_post_id, last_flag_id FROM cursors WHERE session = ? AND scope_hash = ?",
                      (session, scope_key)).fetchone()
    return (row[0], row[1]) if row else None


def _advance(c, session: str, scope_key: str, post_from: int, post_to: int, flag_from: int, flag_to: int) -> None:
    """Move a cursor to (post_to, flag_to) after a look that showed everything from
    (post_from, flag_from) on: from a cursor that reached that far, forward and never
    back, so of two looks the one that reached further wins. A cursor short of it stays,
    since the posts or flags between it and the look were not shown; with no cursor yet,
    the look starts one. Looks read before this write, so another may have moved it."""
    c.execute(
        """INSERT INTO cursors (session, scope_hash, last_post_id, last_flag_id, updated_at) VALUES (?,?,?,?,?)
           ON CONFLICT (session, scope_hash) DO UPDATE SET
             last_post_id = CASE WHEN last_post_id >= ? THEN max(last_post_id, excluded.last_post_id)
                                 ELSE last_post_id END,
             last_flag_id = CASE WHEN last_flag_id >= ? THEN max(last_flag_id, excluded.last_flag_id)
                                 ELSE last_flag_id END,
             updated_at = excluded.updated_at""",
        (session, scope_key, post_to, flag_to, now(), post_from, flag_from),
    )


def log_look(con: sqlite3.Connection, author: Author, kind: str, covers=None, **fields) -> None:
    """Log a feed or brief and, given covers = (scope hash, post from, post to, flag from,
    flag to), move the session's cursor (see _advance): one transaction, so the log and
    the cursor agree."""

    def tx(c):
        _event(c, author, kind, **fields)
        if covers and author.session:
            _advance(c, author.session, *covers)

    write(con, tx)


def newest_ids(con) -> tuple[int, int]:
    """The highest post id and flag row id on the board (0 when there is none)."""
    return (con.execute("SELECT coalesce(max(id), 0) FROM posts").fetchone()[0],
            con.execute("SELECT coalesce(max(id), 0) FROM flags").fetchone()[0])


# Posts a session wrote or holds, or held before. Two parameters: the session, twice.
MINE = "(SELECT id FROM posts WHERE session = ? UNION SELECT post_id FROM flags WHERE kind = 'hold' AND session = ?)"
# A reply by another session in a thread with one of those. Three parameters: the session, thrice.
FOR_YOU = (f"p.parent_id IN (SELECT coalesce(parent_id, id) FROM posts WHERE id IN {MINE}) "
           "AND coalesce(p.session, '') != ?")


def inbox(con, session: str, after: int | None = None, unread: bool = False, project=None, tag=None,
          limit: int = 50, not_projects=(), not_tags=(), everyone: bool = False, mine: bool = False,
          start: bool = False) -> dict:
    """What `ck feed` shows a session, read in one snapshot.

    posts: the window of posts, oldest first, as summaries; "for_you" holds the ids
    among them that are replies by another session in a thread where this session
    wrote or holds (or held) a post. flags: flags other than holds that another
    session put on a post this session wrote or holds (or held), oldest first, each
    with its post's summary under "post". Both leave out the session's own posts and
    flags unless everyone; with mine, posts are only those for it.

    The window: posts after `after`; with unread, after the stored cursor; otherwise
    (or with no cursor yet) the newest `limit`. Flags follow the same rule by their own
    ids, except with `after`: those written after that post (see _flags_by), up to the
    last post shown when more posts follow, all of them, since the next page starts at a
    post; past AFTER_FLAGS the page ends at its last post whose flags all fit (or, when
    even the first post's do not, shows AFTER_FLAGS of them and counts the rest in
    "more_flags"). `limit` caps posts, and flags but with `after`. "more_posts" and
    "more_flags" count what the window left for the next page; "waiting" counts the
    whole window: replies for you, other posts, flags. "unshown" counts the posts and
    flags since the cursor that the newest left out.

    "covers" is what this look showed, for moving the cursor (see _advance), or None
    when it may not move it (with after or mine): (scope hash, post from, post to, flag
    from, flag to). Up to the newest post and flag on the board, or to the last shown
    when the window was cut; from the cursor it read, or for the newest from the last
    post and flag before the first shown.

    start: the caller will move the cursor with covers. A first look (no cursor yet)
    then reads in a write transaction that starts the cursor where its covers begin, so
    of two first looks at once the second reads the first's cursor and does not jump
    past what lies between their windows; output that fails leaves it there. When that
    write cannot be had, the look reads as any other, with no covers (it may not move a
    cursor it did not start) and the reason in "cursor_error". "later_flags" counts the
    flags of the window past the page's last post (with after).
    """
    scoped = scope(project, tag, not_projects, not_tags)
    where, params = scoped
    key = scope_hash(project, tag, not_projects, not_tags)
    you = [session, session, session]
    if mine:
        visible, shown_to = FOR_YOU, you
    elif everyone:
        visible, shown_to = "1", []
    else:
        visible, shown_to = "coalesce(p.session, '') != ?", [session]
    posts = f"FROM posts p {ROOT} WHERE {where} AND {visible}"
    pparams = [*params, *shown_to]
    flags = (f"FROM flags f JOIN posts p ON p.id = f.post_id {ROOT} WHERE {where} "
             f"AND f.kind NOT IN ('hold', 'release') AND f.post_id IN {MINE}"
             + ("" if everyone else " AND coalesce(f.session, '') != ?"))
    fparams = [*params, session, session, *([] if everyone else [session])]
    at = now()

    def look(con) -> dict:
        stored = cursor(con, session, key)
        top_post, top_flag = newest_ids(con)
        mode = "after" if after is not None else "since" if unread and stored else "newest"
        if mode == "newest":
            ids = [r[0] for r in con.execute(f"SELECT p.id {posts} ORDER BY p.id DESC LIMIT ?", (*pparams, limit))][::-1]
            fids = [r[0] for r in con.execute(f"SELECT f.id {flags} ORDER BY f.id DESC LIMIT ?", (*fparams, limit))][::-1]
            total, ftotal, fpage = len(ids), len(fids), len(fids)
            for_you_total = None
        else:
            low = after if mode == "after" else stored[0]
            ids = [r[0] for r in con.execute(f"SELECT p.id {posts} AND p.id > ? ORDER BY p.id LIMIT ?",
                                              (*pparams, low, limit))]
            total = con.execute(f"SELECT count(*) {posts} AND p.id > ?", (*pparams, low)).fetchone()[0]
            for_you_total = con.execute(f"SELECT count(*) FROM posts p {ROOT} WHERE {where} AND {FOR_YOU} AND p.id > ?",
                                        (*params, *you, low)).fetchone()[0]
            if mode == "since":
                (window, wparams), (page, pparams_f), flimit = ("f.id > ?", [stored[1]]), ("1", []), limit
            else:
                # Flags have ids of their own: those written after post `after`, and up to the
                # last post shown when more follow, so the next page (--after that post) starts
                # where this one ends. All of them: a cut there would leave the rest to no page.
                window, wparams = _flags_by(con, after, ">")
                page, pparams_f = _flags_by(con, ids[-1], "<=") if total > len(ids) else ("1", [])
                over = con.execute(f"SELECT f.id {flags} AND {window} AND {page} ORDER BY f.id LIMIT 1 OFFSET ?",
                                   (*fparams, *wparams, *pparams_f, AFTER_FLAGS)).fetchone()
                if over and ids:  # more than a page holds: end it at the last post whose flags all fit
                    marks = dict(con.execute(f"SELECT id, coalesce(flag_mark, 0) FROM posts "
                                             f"WHERE id IN ({','.join('?' * len(ids))})", ids))
                    fit = [k for k, i in enumerate(ids) if marks[i] < over[0]]
                    ids = ids[: fit[-1] + 1 if fit else 1]
                    page, pparams_f = _flags_by(con, ids[-1], "<=")
                flimit = AFTER_FLAGS
            fids = [r[0] for r in con.execute(f"SELECT f.id {flags} AND {window} AND {page} ORDER BY f.id LIMIT ?",
                                               (*fparams, *wparams, *pparams_f, flimit))]
            ftotal = con.execute(f"SELECT count(*) {flags} AND {window}", (*fparams, *wparams)).fetchone()[0]
            fpage = con.execute(f"SELECT count(*) {flags} AND {window} AND {page}",
                                (*fparams, *wparams, *pparams_f)).fetchone()[0]
        marks = ",".join("?" * len(ids))
        for_you = set(ids) if mine else {r[0] for r in con.execute(
            f"SELECT p.id FROM posts p WHERE p.id IN ({marks}) AND {FOR_YOU}", (*ids, *you))}
        flag_rows = con.execute(
            f"""SELECT f.id, f.post_id, f.kind, f.reason, f.agent, f.session, f.created_at, p.session
                FROM flags f JOIN posts p ON p.id = f.post_id
                WHERE f.id IN ({",".join("?" * len(fids))}) ORDER BY f.id""", fids).fetchall()
        info = summaries(con, list(dict.fromkeys(ids + [r[1] for r in flag_rows])), at)
        if for_you_total is None:
            for_you_total = len(for_you)
        covers, unshown = None, (0, 0)
        if mode == "newest" and stored is not None:
            # The newest since the cursor, when more came than fit, leave older ones out.
            unshown = (
                con.execute(f"SELECT count(*) {posts} AND p.id > ? AND p.id < ?",
                            (*pparams, stored[0], ids[0] if ids else stored[0] + 1)).fetchone()[0],
                con.execute(f"SELECT count(*) {flags} AND f.id > ? AND f.id < ?",
                            (*fparams, stored[1], fids[0] if fids else stored[1] + 1)).fetchone()[0],
            )
        if mode == "since" and not mine:
            covers = (stored[0], ids[-1] if total > len(ids) else top_post,
                      stored[1], fids[-1] if ftotal > len(fids) else top_flag)
        elif mode == "newest" and not mine:  # shown from the last post and flag before the first shown
            before = con.execute(f"SELECT coalesce(max(p.id), 0) {posts} AND p.id < ?",
                                 (*pparams, ids[0])).fetchone()[0] if ids else 0
            fbefore = con.execute(f"SELECT coalesce(max(f.id), 0) {flags} AND f.id < ?",
                                  (*fparams, fids[0])).fetchone()[0] if fids else 0
            covers = (before, top_post, fbefore, top_flag)
        shown = [info[i] for i in ids if i in info]
        for p in shown:
            p["for_you"] = p["id"] in for_you
        flag_list = [dict(id=r[0], post_id=r[1], kind=r[2], reason=r[3], agent=r[4], session=r[5],
                          created_at=r[6], post_session=r[7], post=info.get(r[1])) for r in flag_rows]
        return dict(posts=shown, flags=flag_list, more_posts=total - len(ids), more_flags=fpage - len(fids),
                    later_flags=ftotal - fpage,
                    waiting=dict(replies=for_you_total, posts=0 if mine else total - for_you_total, flags=ftotal),
                    unshown=unshown, cursor=stored, covers=(key, *covers) if covers else None, mode=mode,
                    cursor_error=None)

    if start and after is None and not mine and cursor(con, session, key) is None:

        def first(c) -> dict:
            found = look(c)
            if found["cursor"] is None:  # still none, and no other look can start one until this commits
                _, post_from, _, flag_from, _ = found["covers"]
                c.execute("INSERT INTO cursors (session, scope_hash, last_post_id, last_flag_id, updated_at) "
                          "VALUES (?,?,?,?,?)", (session, key, post_from, flag_from, now()))
            return found

        try:
            return write(con, first)
        except sqlite3.OperationalError as e:  # read-only, or a writer held on past the retries
            failed = str(e)
    else:
        failed = None
    con.execute("BEGIN")
    try:
        found = look(con)
    finally:
        con.execute("COMMIT")
    if failed:  # a first look that could not start the cursor moves none, nor one another look started since
        found |= {"covers": None, "cursor_error": failed}
    return found


AFTER_FLAGS = 500  # flags one `ck feed --after` page shows at most


def _flags_by(con, post_id: int, op: str) -> tuple[str, list]:
    """An SQL condition on flags f: written after (op ">") or up to ("<=") a post, by
    its flag_mark, or the post before it when it is gone; with no post before it, every
    flag is after it and none up to it."""
    row = con.execute("SELECT coalesce(flag_mark, 0) FROM posts WHERE id <= ? ORDER BY id DESC LIMIT 1",
                      (post_id,)).fetchone()
    if row is None:
        return ("1", []) if op == ">" else ("0", [])
    return f"f.id {op} ?", [row[0]]


SETTLED_KINDS = ("dead", "confirmed", "wrong")  # what a new worker should know was settled, and how


def brief(con, query: str | None = None, qvec=None, model=None, project=None, tag=None, limit: int = 10,
          not_projects=(), not_tags=(), shown: int = 8, settled_shown: int = 5) -> dict:
    """What a session starting work needs, read in one snapshot: the held, unheld
    review and free posts (each (summaries, how many more)), the newest settled
    posts and how many of each settled kind, the threads a query finds (or without
    one the threads with the newest posts), and the newest post and flag ids.

    "threads" holds, with a query, (best post's summary, its match, how many other
    posts of its thread ranked), the match "some" in a widened search for a post with
    some of the query's words; without, (first post's summary, or None when it was
    removed or is out of scope, newest post's summary in scope, how many posts of the
    thread are in scope).
    """
    scoped = scope(project, tag, not_projects, not_tags)
    at = now()
    con.execute("BEGIN")
    try:
        found = dict(
            held=_by_state(con, "held", scoped, shown, at),
            review=_by_state(con, "review", scoped, shown, at, unheld=True),
            free=_by_state(con, "free", scoped, shown, at),
            settled=_by_state(con, SETTLED_KINDS, scoped, settled_shown, at),
            settled_counts=latest_flag_counts(con, SETTLED_KINDS, scoped),
            top=newest_ids(con),
        )
        if query is not None:
            wide = widened(con, query, project, tag, not_projects, not_tags)
            hits = search_threads(con, query, qvec, model, project, limit, tag, not_projects, not_tags, wide)
            best = [posts[0] for posts in hits]
            some = snippets(con, query, [p for p, match in best if not match], any_word=True) if wide else {}
            info = summaries(con, [p for p, _ in best], at)
            found["threads"] = [(info[p], match or ("some" if p in some else None), len(posts) - 1)
                                for (p, match), posts in zip(best, hits)]
        else:
            active = active_threads(con, scoped, limit)
            info = summaries(con, list({i for root, last, _, _ in active for i in (root, last)}), at)
            found["threads"] = [(info.get(root) if first else None, info[last], n) for root, last, n, first in active]
    finally:
        con.execute("COMMIT")
    return found


def summaries(con, ids: list[int], at: str | None = None) -> dict[int, dict]:
    """Preview fields for each post: provenance, replies, root title, its thread's
    tags, latest flag, and its latest hold or release (live at `at`, or not)."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = con.execute(
        f"""SELECT p.id, p.parent_id, p.title, p.body, p.agent, p.project, p.created_at,
                   (SELECT count(*) FROM posts r WHERE r.parent_id = p.id), root.title,
                   trim(coalesce(root.tags, '') || ' ' || p.tags)
            FROM posts p {ROOT}
            WHERE p.id IN ({marks})""",
        ids,
    ).fetchall()
    out = {
        r[0]: dict(id=r[0], parent_id=r[1], title=r[2], body=r[3], agent=r[4], project=r[5],
                   created_at=r[6], replies=r[7], root_title=r[8], tags=" ".join(dict.fromkeys(r[9].split())),
                   flag=None, hold=None)
        for r in rows
    }
    for f in latest_flags(con, ids):
        out[f["post_id"]]["flag"] = f
    for post_id, h in holds(con, ids, at).items():
        out[post_id]["hold"] = h
    return out


def latest_flags(con, ids: list[int]) -> list[dict]:
    marks = ",".join("?" * len(ids))
    rows = con.execute(
        f"""SELECT post_id, kind, reason, agent, created_at FROM flags WHERE id IN
            (SELECT max(id) FROM flags WHERE post_id IN ({marks}) AND {NOT_HOLD} GROUP BY post_id)""",
        ids,
    ).fetchall()
    return [dict(post_id=r[0], kind=r[1], reason=r[2], agent=r[3], created_at=r[4]) for r in rows]


def holds(con, ids: list[int] | None = None, at: str | None = None) -> dict[int, dict]:
    """The newest hold or release of each post that has one (of every post without
    ids); "live" says whether it holds the post at `at` (default: now)."""
    only = f"post_id IN ({','.join('?' * len(ids))}) AND" if ids is not None else ""
    at = at or now()
    return {
        r[0]: _hold_row(r[1:], at)
        for r in con.execute(
            f"""SELECT post_id, kind, reason, agent, session, created_at, until FROM flags WHERE id IN
                (SELECT max(id) FROM flags WHERE {only} {IS_HOLD} GROUP BY post_id)""",
            ids or [],
        )
    }


def handoffs(con, ids: list[int] | None = None) -> dict[int, dict]:
    """For each post taken again after a release (of every post without ids): that
    release, which says where the holder before left it."""
    only = f"r.post_id IN ({','.join('?' * len(ids))}) AND" if ids is not None else ""
    return {
        r[0]: _hold_row(r[1:], "")
        for r in con.execute(
            f"""SELECT r.post_id, r.kind, r.reason, r.agent, r.session, r.created_at, r.until FROM flags r
                WHERE {only} r.kind = 'release'
                  AND r.id = (SELECT max(id) FROM flags WHERE post_id = r.post_id AND kind = 'release')
                  AND EXISTS (SELECT 1 FROM flags h WHERE h.post_id = r.post_id AND h.kind = 'hold' AND h.id > r.id)""",
            ids or [],
        )
    }


POST_COLUMNS = "id, parent_id, title, body, tags, agent, session, t3_thread, project, git_commit, created_at"


def thread(con, post_id: int) -> list[dict]:
    """The thread holding post_id: its root (when it still exists), then replies, oldest first."""
    con.execute("BEGIN")  # one snapshot, so a purge meanwhile cannot leave half a thread
    try:
        return _thread(con, post_id)
    finally:
        con.execute("COMMIT")


def _thread(con, post_id: int) -> list[dict]:
    root_id = thread_root(con, post_id)[0]
    rows = con.execute(
        f"SELECT {POST_COLUMNS} FROM posts WHERE id = ? OR parent_id = ? ORDER BY id",
        (root_id, root_id),
    ).fetchall()
    posts = [dict(zip(POST_COLUMNS.split(", "), r)) for r in rows]
    flags: dict[int, list] = {}
    ids = [p["id"] for p in posts]
    for r in con.execute(
        f"""SELECT post_id, kind, reason, agent, created_at FROM flags
            WHERE post_id IN ({",".join("?" * len(posts))}) AND {NOT_HOLD} ORDER BY id DESC""",
        ids,
    ):
        flags.setdefault(r[0], []).append(dict(kind=r[1], reason=r[2], agent=r[3], created_at=r[4]))
    held, left = holds(con, ids), handoffs(con, ids)
    cites, cited_by = citations(con, ids)
    for p in posts:
        p["flags"] = flags.get(p["id"], [])
        p["hold"] = held.get(p["id"])
        p["handoff"] = left.get(p["id"])
        p["cites"] = cites.get(p["id"], [])
        p["cited_by"] = cited_by.get(p["id"], [])
    return posts


def citations(con, ids: list[int]) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    """For these posts: the posts each one cites, and the posts citing each, lowest id first.

    Read from the usage log, where --cites records them. A purged post is on
    neither side: the log keeps its id, and the join on posts leaves it out.
    The citing post must have been written at the event's time, so a post
    that took a purged post's id after a restore does not inherit its citations.
    """
    marks = ",".join("?" * len(ids))
    asked = set(ids)
    cites: dict[int, set] = {}
    cited_by: dict[int, set] = {}
    for cited, citing in con.execute(
        f"""SELECT e.post_id, b.id FROM events e
            JOIN posts a ON a.id = e.post_id
            JOIN posts b ON b.id = CAST(e.detail AS INTEGER) AND b.created_at = e.at
            WHERE e.kind = 'cite' AND (e.post_id IN ({marks}) OR b.id IN ({marks}))""",
        (*ids, *ids),
    ):
        if citing in asked:  # a post outside ids would get only the part of its list that touches them
            cites.setdefault(citing, set()).add(cited)
        if cited in asked:
            cited_by.setdefault(cited, set()).add(citing)
    return {k: sorted(v) for k, v in cites.items()}, {k: sorted(v) for k, v in cited_by.items()}


def usage(con, since: str) -> list[dict]:
    """Every search, brief, read, feed, citation, post and flag since a time, oldest first."""
    rows = []
    for at, kind, agent, session, t3, project, query, post_id, detail in con.execute(
        """SELECT at, kind, agent, session, t3_thread, project, query, post_id, detail
           FROM events WHERE at >= ? ORDER BY id""",
        (since,),
    ):
        rows.append(dict(at=at, kind=kind, agent=agent, session=session, t3_thread=t3, project=project,
                         query=query, post_id=post_id,
                         results=json.loads(detail) if kind == "search" else None,
                         feed=json.loads(detail) if kind == "feed" else None,
                         brief=json.loads(detail) if kind == "brief" else None,
                         listed=json.loads(detail) if kind == "list" else None,
                         citing=int(detail) if kind == "cite" else None))
    for at, post_id, parent_id, agent, session, t3, project, title in con.execute(
        """SELECT created_at, id, parent_id, agent, session, t3_thread, project, title
           FROM posts WHERE created_at >= ?""",
        (since,),
    ):
        rows.append(dict(at=at, kind="reply" if parent_id else "post", agent=agent, session=session,
                         t3_thread=t3, project=project, post_id=post_id, parent_id=parent_id, title=title))
    for at, post_id, kind, agent, session, t3, project in con.execute(
        "SELECT created_at, post_id, kind, agent, session, t3_thread, project FROM flags WHERE created_at >= ?",
        (since,),
    ):
        rows.append(dict(at=at, kind=kind if kind in ("hold", "release") else "flag", flag=kind, agent=agent,
                         session=session, t3_thread=t3, project=project, post_id=post_id))
    order = {"search": 0, "brief": 0, "read": 1, "feed": 1, "list": 1, "post": 2, "reply": 2, "cite": 3, "flag": 4,
             "hold": 4, "release": 4}
    return sorted(rows, key=lambda r: (r["at"], order[r["kind"]]))


def post_projects(con) -> dict[int, str | None]:
    """The project of every post on the board."""
    return dict(con.execute("SELECT id, project FROM posts"))


# Backups and purge


def quick_check(con: sqlite3.Connection, what) -> None:
    result = con.execute("PRAGMA quick_check").fetchone()[0]
    if result != "ok":
        raise BoardError(f"quick_check failed on {what}: {result}")


def backups(directory: Path) -> list[Path]:
    """The copies `ck backup` wrote in directory, oldest first."""
    return sorted(p for p in directory.iterdir() if BACKUP_NAME.fullmatch(p.name))


# Both live beside the board, not in it, so restoring an older copy of the
# board cannot make purge forget a backup directory or an unfinished purge.
BACKUP_DIRS = "backup-dirs.json"
PURGE_PENDING = "purge-pending.json"


def _write_json(path: Path, value) -> None:
    """Replace path atomically and durably."""
    partial = path.with_name(path.name + ".partial")
    with open(partial, "w") as f:
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(partial, path)
    _fsync_dir(path.parent)


MARKER = ".ck-backup-dir"  # holds the directory's random id


def backup_dirs(home_dir: Path) -> list[dict]:
    """Every directory `ck backup` has used: {"path", "id"}."""
    path = home_dir / BACKUP_DIRS
    return json.loads(path.read_text()) if path.exists() else []


def _reachable(entry: dict) -> bool:
    """The directory is there and is the one first used, not one recreated in
    its place or an empty mount point whose disk is away: its marker matches."""
    try:
        return (Path(entry["path"]) / MARKER).read_text().strip() == entry["id"]
    except OSError:
        return False


def backup(home_dir: Path, dest: Path, keep: int = BACKUP_KEEP):
    """Copy the board to dest/board-<UTC time>.db and keep the newest `keep` copies.

    An unfinished purge is retried first. Returns (copy, None or the retried
    purge's (report, complete)).
    """
    dest = dest.resolve()
    with board_lock(home_dir):
        retried = _purge_locked(home_dir, []) if (home_dir / PURGE_PENDING).exists() else None
        used = backup_dirs(home_dir)
        entry = next((e for e in used if e["path"] == str(dest)), None)
        if entry and not _reachable(entry):
            raise BoardError(f"The backup directory {dest} is missing or was replaced; is its disk mounted? "
                             "Nothing was copied.")
        if entry is None:
            dest.mkdir(mode=0o700, parents=True, exist_ok=True)  # its parent may be open to every user
            marker = dest / MARKER
            if not marker.exists():
                with open(marker, "w") as f:
                    f.write(uuid.uuid4().hex)
                    f.flush()
                    os.fsync(f.fileno())
                _fsync_dir(dest)
            _write_json(home_dir / BACKUP_DIRS, used + [{"path": str(dest), "id": marker.read_text().strip()}])
        con = open_board(home_dir)
        try:
            quick_check(con, db_path(home_dir))
            for stale in dest.glob(".board-*.partial"):
                stale.unlink()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            partial = dest / f".board-{stamp}.partial"
            con.execute("VACUUM INTO ?", (str(partial),))
        finally:
            con.close()
        copy = connect(partial)
        try:
            copy.execute("PRAGMA journal_mode=DELETE")
            quick_check(copy, partial)
        finally:
            copy.close()
        os.chmod(partial, SHARED_MODE)  # so purge can rewrite it from either account
        with open(partial, "rb") as f:
            os.fsync(f.fileno())
        final = dest / f"board-{stamp}.db"
        os.replace(partial, final)
        _fsync_dir(dest)
        for old in backups(dest)[:-keep]:
            old.unlink()
    return final, retried


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _pending(home_dir: Path) -> tuple[set[tuple[int, str]], set[str]]:
    """An unfinished purge: the posts (id, creation time) it still has to remove,
    and the hashed terms whose logged searches it has to clear."""
    path = home_dir / PURGE_PENDING
    if not path.exists():
        return set(), set()
    record = json.loads(path.read_text())
    return {(int(i), created) for i, created in record["targets"]}, set(record["scrub"])


def pending_purge(home_dir: Path) -> set[tuple[int, str]]:
    return _pending(home_dir)[0]


TERM_WORDS = 8  # longest run of words, within one whitespace-separated span, kept as a term


def _terms(text: str) -> set[str]:
    """Each whitespace-separated span (surrounding quotes and brackets trimmed),
    and every run of up to TERM_WORDS consecutive words inside one, with the
    characters between them: so blue-horse-battery inside
    API_TOKEN=blue-horse-battery and a whole span like staple# both count, even
    when each word of the secret is common."""
    terms = set()
    for span in text.casefold().split():
        terms.add(span.strip(".,;:!?'\"`()[]{}<>"))
        words = [(m.start(), m.end()) for m in re.finditer(r"\w+", span)]
        for i, (start, _) in enumerate(words):
            for _, end in words[i : i + TERM_WORDS]:
                terms.add(span[start:end])
    return terms


def _hash(term: str) -> str:
    return hashlib.sha256(term.encode()).hexdigest()


def _only_in(con, targets: set[tuple[int, str]]) -> set[str]:
    """Hashes of the terms that the target posts contain and no other post does.
    A logged search with one of them quotes a purged post (a leaked key)."""
    mine, others = set(), set()
    for post_id, created, title, body, tags in con.execute("SELECT id, created_at, title, body, tags FROM posts"):
        (mine if (post_id, created) in targets else others).update(_terms(f"{title}\n{body}\n{tags}"))
    return {_hash(t) for t in mine - others}


def purge(home_dir: Path, ids: list[int]):
    """Remove posts completely from the board and from every backup.

    Returns (report, complete): report holds (file, ids removed there) for
    each file touched; complete is False when a backup directory was missing.
    """
    with board_lock(home_dir):
        return _purge_locked(home_dir, ids)


def _purge_locked(home_dir: Path, ids: list[int]):
    # A post is its id plus its creation time: after restoring an older copy,
    # a new post can reuse an id that a newer backup holds for another post.
    targets, scrub = _pending(home_dir)
    con = open_board(home_dir)
    try:
        for post_id in ids:
            row = con.execute("SELECT created_at FROM posts WHERE id = ?", (post_id,)).fetchone()
            if row:
                targets.add((post_id, row[0]))
            elif post_id not in {i for i, _ in targets}:
                raise BoardError(
                    f"No post #{post_id} on the board and no unfinished purge of it. Purge removes posts on "
                    "the board with their copies; a backup file that alone holds a post can be deleted."
                )
        scrub |= _only_in(con, targets)  # from the board, then applied to every copy
    finally:
        con.close()
    # Recorded before any copy changes, so a killed purge is finished later
    # (by the next ck purge or ck backup) instead of leaving copies behind.
    _write_json(home_dir / PURGE_PENDING, {"targets": sorted(targets), "scrub": sorted(scrub)})
    report = [(str(db_path(home_dir)), _purge_file(db_path(home_dir), targets, scrub))]
    complete = True
    for entry in backup_dirs(home_dir):
        d = Path(entry["path"])
        if not _reachable(entry):
            report.append((f"{d} (missing or replaced: copies there were not purged)", []))
            complete = False
            continue
        for stale in d.glob(".board-*.partial"):
            stale.unlink()
        for f in backups(d):
            report.append((str(f), _purge_file(f, targets, scrub)))
        if not _reachable(entry):  # swapped while it was being processed
            report.append((f"{d} (replaced during the purge: copies there may remain)", []))
            complete = False
    if complete:
        (home_dir / PURGE_PENDING).unlink()
    return report, complete


def _purge_file(path: Path, targets: set[tuple[int, str]], scrub: set[str]) -> list[int]:
    con = connect(path)
    try:
        con.execute("PRAGMA secure_delete=ON")

        def tx(c):
            ids = []
            for post_id, created in sorted(targets):
                ids += [r[0] for r in c.execute(
                    "SELECT id FROM posts WHERE id = ? AND created_at = ?", (post_id, created))]
            if ids:
                marks = ",".join("?" * len(ids))
                c.execute(f"DELETE FROM flags WHERE post_id IN ({marks})", ids)
                c.execute(f"DELETE FROM embeddings WHERE post_id IN ({marks})", ids)
                c.execute(f"DELETE FROM posts WHERE id IN ({marks})", ids)
            # Every copy, even one made before the post existed, may hold a search or a brief
            # that quoted it: any logged query, whatever its kind.
            for event_id, query in c.execute("SELECT id, query FROM events WHERE query IS NOT NULL").fetchall():
                if {_hash(t) for t in _terms(query)} & scrub:
                    c.execute("UPDATE events SET query = NULL WHERE id = ?", (event_id,))
            # Merge the index segments so the deleted tokens leave the index too.
            c.execute("INSERT INTO posts_fts(posts_fts) VALUES ('optimize')")
            return ids

        removed = write(con, tx)
        con.execute("VACUUM")
        for attempt in range(50):
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            if not busy:
                break
            time.sleep(0.1)
        else:
            raise BoardError(f"Readers kept {path}-wal busy; the old text may remain there. Run ck purge again.")
        return removed
    finally:
        con.close()
