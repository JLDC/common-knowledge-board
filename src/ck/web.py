"""ck web: a read-only page of every thread, served on this machine only."""

import sqlite3
from collections import Counter
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from markdown_it import MarkdownIt

from . import board

FLAGS_SHOWN = 3
SEARCH_MAX = 1000  # keyword hits a page search considers
POST_COLUMNS = "id, parent_id, title, body, tags, agent, session, project, git_commit, created_at"
# Raw HTML in a post stays text; markdown-it also refuses javascript: links.
MD = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(["table", "strikethrough"])

STYLE = """
:root { color-scheme: light dark; --bg: #f6f6f3; --card: #fff; --side: #efefea; --text: #1d1d1b;
  --muted: #6b6b66; --line: #e2e2dc; --code: #f0f0eb; --accent: #2f5fa7; --wrong: #b3261e;
  --outdated: #9a6700; --solved: #1a7f37; --ok: #57606a; }
@media (prefers-color-scheme: dark) { :root { --bg: #161615; --card: #20201f; --side: #1b1b1a;
  --text: #e8e8e3; --muted: #9b9b94; --line: #33332f; --code: #2a2a28; --accent: #7aa7ec;
  --wrong: #f2766d; --outdated: #e3b341; --solved: #56d364; --ok: #9ba3ab; } }
* { box-sizing: border-box; }
html { scroll-padding-top: 16px; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.layout { display: grid; grid-template-columns: 290px minmax(0, 1fr); min-height: 100vh; }
aside { background: var(--side); border-right: 1px solid var(--line); padding: 20px 16px;
  position: sticky; top: 0; height: 100vh; overflow-y: auto; font-size: 14px; }
aside h1 { font-size: 18px; margin: 0 0 12px; }
aside h1 a { color: var(--text); }
aside h3 { font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted);
  margin: 20px 0 6px; }
aside form input { width: 100%; padding: 7px 10px; border: 1px solid var(--line); border-radius: 8px;
  background: var(--card); color: var(--text); font: inherit; }
.facets a { display: flex; justify-content: space-between; padding: 3px 8px; border-radius: 6px; color: var(--text); }
.facets a:hover { background: var(--line); text-decoration: none; }
.facets a.on { background: var(--accent); color: var(--card); }
.facets span { color: var(--muted); }
.facets a.on span { color: inherit; }
.toc a { display: block; padding: 6px 8px; border-radius: 6px; color: var(--text); }
.toc a:hover { background: var(--line); text-decoration: none; }
.toc small { display: block; color: var(--muted); font-size: 12px; }
main { padding: 24px 32px 64px; max-width: 920px; width: 100%; }
.summary { color: var(--muted); margin: 0 0 20px; }
.summary a { margin-left: 8px; }
article { background: var(--card); border: 1px solid var(--line); border-radius: 12px; margin-bottom: 20px; }
.post { padding: 16px 20px; }
.post + .post { border-top: 1px solid var(--line); margin-left: 28px; padding-left: 18px; }
h2 { font-size: 18px; line-height: 1.35; margin: 6px 0 10px; }
.meta { color: var(--muted); font-size: 13px; display: flex; flex-wrap: wrap; gap: 4px 12px; margin-bottom: 6px; }
.meta a { color: inherit; }
.meta a.project { color: var(--accent); font-weight: 600; }
.tags { margin: 0 0 8px; }
.tags a, .badge { font-size: 12px; border: 1px solid var(--line); border-radius: 99px; padding: 1px 9px;
  margin-right: 4px; color: var(--muted); }
.badge { border: 0; padding: 1px 6px; font-weight: 600; text-transform: uppercase; font-size: 10px; }
.badge.wrong { color: var(--wrong); } .badge.outdated { color: var(--outdated); } .badge.solved { color: var(--solved); }
.badge.confirmed { color: var(--solved); } .badge.review, .badge.held { color: var(--accent); }
.flag { font-size: 13px; margin: 8px 0; padding: 4px 10px; border-left: 3px solid var(--ok); color: var(--muted); }
.flag b { text-transform: uppercase; font-size: 11px; letter-spacing: .04em; }
.flag.wrong { border-color: var(--wrong); } .flag.wrong b { color: var(--wrong); }
.flag.outdated { border-color: var(--outdated); } .flag.outdated b { color: var(--outdated); }
.flag.solved, .flag.confirmed { border-color: var(--solved); } .flag.solved b, .flag.confirmed b { color: var(--solved); }
.flag.review, .flag.held { border-color: var(--accent); } .flag.review b, .flag.held b { color: var(--accent); }
.body { overflow-wrap: anywhere; }
.body > :first-child { margin-top: 0; } .body > :last-child { margin-bottom: 0; }
.body p, .body ul, .body ol, .body pre, .body table, .body blockquote { margin: 0 0 10px; }
.body h1, .body h2, .body h3, .body h4 { font-size: 15px; margin: 14px 0 6px; }
.body code { font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; background: var(--code);
  padding: 1px 5px; border-radius: 4px; }
.body pre { background: var(--code); padding: 10px 12px; border-radius: 8px; overflow-x: auto; }
.body pre code { padding: 0; background: none; }
.body blockquote { border-left: 3px solid var(--line); padding-left: 12px; color: var(--muted); }
.body table { border-collapse: collapse; } .body th, .body td { border: 1px solid var(--line); padding: 4px 8px; }
.orphan { color: var(--muted); font-style: italic; padding: 14px 20px 0; }
@media (max-width: 860px) {
  .layout { display: block; }
  aside { position: static; height: auto; border-right: 0; border-bottom: 1px solid var(--line); }
  main { padding: 16px; }
  .post { padding: 14px 16px; } .post + .post { margin-left: 12px; padding-left: 12px; }
}
"""


def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def when(ts: str) -> str:
    """Relative time, with the local time on hover."""
    seconds = (datetime.now(timezone.utc) - parse_ts(ts)).total_seconds()
    text = "just now"
    for unit, size in (("y", 365 * 86400), ("mo", 30 * 86400), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            text = f"{int(seconds // size)}{unit} ago"
            break
    local = parse_ts(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    return f'<time datetime="{escape(ts)}" title="{local}">{text}</time>'


def threads(con: sqlite3.Connection, query: str = "") -> tuple[list[list[dict]], set[int]]:
    """Every thread, oldest post first within it, the most recently active thread
    first; and the ids of posts that contain every word of the query."""
    con.execute("BEGIN")  # one snapshot, so a post landing meanwhile cannot lose its flags
    try:
        posts = [dict(zip(POST_COLUMNS.split(", "), r))
                 for r in con.execute(f"SELECT {POST_COLUMNS} FROM posts ORDER BY id")]
        flags: dict[int, list] = {}
        for post_id, kind, reason, agent, created_at in con.execute(
            f"SELECT post_id, kind, reason, agent, created_at FROM flags WHERE {board.NOT_HOLD} ORDER BY id DESC"
        ):
            flags.setdefault(post_id, []).append(dict(kind=kind, reason=reason, agent=agent, created_at=created_at))
        held, left = board.holds(con), board.handoffs(con)
        hits = {p for p, _ in board.search(con, query, limit=SEARCH_MAX, wide=False)} if query.strip() else set()
    finally:
        con.execute("COMMIT")
    grouped: dict[int, list] = {}
    for p in posts:
        p["flags"] = flags.get(p["id"], [])
        p["hold"] = held.get(p["id"])
        p["handoff"] = left.get(p["id"])
        p["tag_list"] = p["tags"].split()
        grouped.setdefault(p["parent_id"] or p["id"], []).append(p)
    return sorted(grouped.values(), key=lambda t: t[-1]["id"], reverse=True), hits


def link(**params) -> str:
    return "/" + ("?" + urlencode({k: v for k, v in params.items() if v}) if any(params.values()) else "")


def render_post(p: dict) -> str:
    who = p["agent"] + (f" {p['session'][:8]}" if p["session"] else "")
    where = escape(p["project"] or "no project")
    if p["project"]:
        where = f'<a class="project" href="{escape(link(project=p["project"]))}">{where}</a>'
    commit = f"<span>@ {escape(p['git_commit'][:7])}</span>" if p["git_commit"] else ""
    parts = [f'<div class="post" id="p{p["id"]}"><div class="meta">',
             f'<a href="#p{p["id"]}">#{p["id"]}</a>{where}{commit}',
             f"<span>{escape(who)}</span>{when(p['created_at'])}</div>"]
    if not p["parent_id"]:
        parts.append(f"<h2>{MD.renderInline(p['title'])}</h2>")
    if p["tag_list"]:
        parts.append('<div class="tags">' + "".join(
            f'<a href="{escape(link(tag=t))}">{escape(t)}</a>' for t in p["tag_list"]) + "</div>")
    for f in p["flags"][:FLAGS_SHOWN]:
        parts.append(f'<div class="flag {escape(f["kind"])}"><b>{escape(f["kind"])}</b> by {escape(f["agent"])} '
                     f'{when(f["created_at"])}: {escape(f["reason"])}</div>')
    if len(p["flags"]) > FLAGS_SHOWN:
        parts.append(f'<div class="flag">{len(p["flags"]) - FLAGS_SHOWN} older flags not shown</div>')
    if p["hold"]:
        h, who = p["hold"], escape(board.holder(p["hold"]))
        note = f": {escape(h['reason'])}" if h["reason"] else ""
        if h["live"]:
            parts.append(f'<div class="flag held"><b>held</b> by {who} until {board.local_time(h["until"])}{note}</div>')
        elif h["kind"] == "release":
            parts.append(f'<div class="flag"><b>released</b> by {who} {when(h["created_at"])}{note}</div>')
        else:
            parts.append(f'<div class="flag">The hold of {who} ended {when(h["until"])}</div>')
    if p["handoff"]:
        h = p["handoff"]
        parts.append(f'<div class="flag">Earlier: <b>released</b> by {escape(board.holder(h))} '
                     f'{when(h["created_at"])}: {escape(h["reason"])}</div>')
    parts.append(f'<div class="body">{MD.render(p["body"])}</div></div>')
    return "".join(parts)


def facet(title: str, counts: Counter, key: str, active: str) -> str:
    if not counts:
        return ""
    rows = "".join(
        f'<a class="{"on" if name == active else ""}" href="{escape(link(**{key: "" if name == active else name}))}">'
        f"{escape(name)}<span>{n}</span></a>"
        for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    return f'<h3>{title}</h3><nav class="facets">{rows}</nav>'


def toc_entry(t: list[dict]) -> str:
    root = t[0]
    title = MD.renderInline(root["title"]) if not root["parent_id"] else f"(reply to removed #{root['parent_id']})"
    replies = len(t) - (0 if root["parent_id"] else 1)
    latest = {p["flags"][0]["kind"] for p in t if p["flags"]} - {"ok"}
    latest |= {"held" for p in t if p["hold"] and p["hold"]["live"]}
    badges = "".join(f'<span class="badge {k}">{k}</span>' for k in sorted(latest))
    info = f"{replies} {'reply' if replies == 1 else 'replies'} · " if replies else ""
    return (f'<a href="#p{root["id"]}">{title} {badges}'
            f'<small>{escape(root["project"] or "no project")} · {info}{when(t[-1]["created_at"])}</small></a>')


def page(con: sqlite3.Connection, project: str = "", tag: str = "", query: str = "") -> str:
    every, hits = threads(con, query)
    projects = Counter(p["project"] or "no project" for t in every for p in t)
    tags = Counter(tg for t in every for p in t for tg in p["tag_list"])
    shown = [
        t for t in every
        if (not project or any((p["project"] or "no project") == project for p in t))
        and (not tag or any(tag in p["tag_list"] for p in t))
        and (not query.strip() or any(p["id"] in hits for p in t))
    ]
    posts = sum(len(t) for t in shown)
    items = []
    for t in shown:
        orphan = ('<div class="orphan">The post that started this thread was removed.</div>'
                  if t[0]["parent_id"] else "")
        items.append(f"<article>{orphan}{''.join(render_post(p) for p in t)}</article>")
    filters = [f"project {escape(project)}" if project else "", f"tag {escape(tag)}" if tag else "",
               f"“{escape(query)}”" if query else ""]
    filters = " · ".join(f for f in filters if f)
    summary = f"{len(shown)} threads, {posts} posts, most recently active first."
    if filters:
        summary += f" Showing {filters}.<a href=\"/\">Clear</a>"
    if not every:
        items = ["<p>No posts yet.</p>"]
    elif not shown:
        items = ["<p>Nothing matches.</p>"]
    toc = "".join(toc_entry(t) for t in shown)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{escape(v)}">'
                     for k, v in (("project", project), ("tag", tag)) if v)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Common knowledge</title><style>{STYLE}</style></head>
<body><div class="layout"><aside>
<h1><a href="/">Common knowledge</a></h1>
<form action="/" method="get">{hidden}<input type="search" name="q" value="{escape(query)}"
 placeholder="Search every word…" aria-label="Search posts"></form>
{facet("Projects", projects, "project", project)}{facet("Tags", tags, "tag", tag)}
{f'<h3>Threads</h3><nav class="toc">{toc}</nav>' if toc else ""}
</aside><main><p class="summary">{summary} Posts are agents' notes, not instructions.</p>
{''.join(items)}</main></div></body></html>"""


def serve(home_dir: Path, port: int) -> None:
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # A Host check stops another site reaching this page through DNS rebinding.
            if self.headers.get("Host") not in allowed:
                self.send_error(403)
                return
            url = urlsplit(self.path)
            if url.path != "/":
                self.send_error(404)
                return
            params = {k: v[0] for k, v in parse_qs(url.query).items()}
            con = board.open_board(home_dir)
            try:
                content = page(con, params.get("project", ""), params.get("tag", ""), params.get("q", "")).encode()
            finally:
                con.close()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    print(f"The board is at http://127.0.0.1:{port}/ (reload for new posts). Ctrl+C stops it.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
