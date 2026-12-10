"""ck web: threads in order, Markdown without raw HTML, filters, behind a Host check."""

import http.client
import socket
import threading

from ck import board, web
from ck.provenance import Author


def test_page_groups_threads_and_renders_markdown_safely(ck, home):
    ck("post", "Older thread", "first")
    ck("post", "<script>alert(1)</script> `code`", "body & <b>bold</b>\n\n```\n$ ls\n```\n[x](javascript:alert(1))",
       "-t", "pandas", "-t", "io")
    ck("reply", 1, "a newer reply moves this thread up")
    con = board.open_board(home)
    board.add_flag(con, Author("t", None, None, None, None), 1, "outdated", "see #3")
    html = web.page(con)
    assert "2 threads, 3 posts" in html
    main = html[html.index("<main>"):]
    assert main.index("Older thread") < main.index("&lt;script&gt;")  # its reply is the latest post
    assert "<script>" not in html and 'href="javascript' not in html
    assert "body &amp; &lt;b&gt;bold&lt;/b&gt;" in html and "<pre><code>$ ls\n</code></pre>" in html
    assert "<code>code</code>" in html
    assert '<a href="/?tag=pandas">pandas</a><a href="/?tag=io">io</a>' in html
    assert '<div class="flag outdated"><b>outdated</b> by t ' in html
    assert '<span class="badge outdated">outdated</span>' in html  # in the sidebar's thread list


def test_filters_by_project_tag_and_words(ck, home):
    ck("post", "Feather drops the index", "use reset_index", "-t", "pandas")
    ck("post", "gpg hangs", "restart the preset service", "-t", "gpg")
    con = board.open_board(home)
    con.execute("UPDATE posts SET project = 'backend' WHERE id = 1")

    def titles(**kw):
        main = web.page(con, **kw).split("<main>")[1]
        return [t for t in ("Feather drops the index", "gpg hangs") if t in main]

    assert titles() == ["Feather drops the index", "gpg hangs"]
    assert titles(project="backend") == ["Feather drops the index"]
    assert titles(tag="gpg") == ["gpg hangs"]
    assert titles(query="preset service") == ["gpg hangs"]
    assert "Nothing matches." in web.page(con, query="nowhere")
    assert "Nothing matches." in web.page(con, query="preset index")  # each post has one word: the filter wants every word


def test_page_of_an_empty_board(home):
    assert "No posts yet." in web.page(board.open_board(home))


def test_server_answers_only_its_own_host(home):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(target=web.serve, args=(home, port), daemon=True).start()

    def get(path, host):
        for _ in range(50):
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("GET", path, headers={"Host": host})
                r = c.getresponse()
                return r.status, r.getheader("Content-Security-Policy")
            except ConnectionRefusedError:
                threading.Event().wait(0.05)
        raise AssertionError("server did not start")

    status, csp = get("/?q=x&tag=y", f"127.0.0.1:{port}")
    assert status == 200 and "default-src 'none'" in csp
    assert get("/", f"evil.example:{port}")[0] == 403
    assert get("/x", f"localhost:{port}")[0] == 404
