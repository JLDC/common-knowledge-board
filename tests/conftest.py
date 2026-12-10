import os
import subprocess
import sys
from pathlib import Path

import pytest

from ck import board, cli, embed, provenance

AGENT_VARS = ("AI_AGENT", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
              "PI_SESSION_ID", "PI_CODING_AGENT", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID",
              "T3CODE_THREAD_ID")

# Runs ck with ancestry hidden, so the environment alone decides the author
# (pytest may itself run under Claude Code or Codex).
LAUNCHER = (
    "import sys, ck.provenance as p; p.ancestors = lambda *a, **k: iter(()); "
    "from ck.cli import main; sys.exit(main(sys.argv[1:]))"
)


@pytest.fixture(scope="session")
def model_dir() -> Path:
    """The pinned model, from the installed board if present, else fetched once into ~/.cache."""
    installed = embed.model_dir(Path.home() / ".local/share/common-knowledge")
    if all((installed / n).exists() for n in embed.FILES):
        return installed
    cached = Path.home() / ".cache/ck-tests/models" / embed.MODEL_ID
    embed.fetch(cached)
    return cached


@pytest.fixture(scope="session")
def embedder(model_dir):
    return embed.Embedder(model_dir)


def clean_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in AGENT_VARS}
    env.update(extra)
    return env


@pytest.fixture
def home(tmp_path, monkeypatch, model_dir) -> Path:
    """An empty board with the model available; agent detection sees only the environment."""
    h = tmp_path / "home"
    (h / "models").mkdir(parents=True)
    (h / "models" / embed.MODEL_ID).symlink_to(model_dir)
    for var in AGENT_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CK_HOME", str(h))
    monkeypatch.setattr(provenance, "ancestors", lambda *a, **k: iter(()))
    return h


@pytest.fixture
def ck(home, embedder, monkeypatch, capsys):
    """Run ck in-process with a shared embedder; returns (exit code, stdout, stderr)."""
    monkeypatch.setattr(cli, "load_embedder", lambda h: embedder)

    def run(*args, stdin=None):
        if stdin is not None:
            monkeypatch.setattr(sys, "stdin", _Stdin(stdin))
        try:
            code = cli.main([str(a) for a in args])
        except SystemExit as e:  # argparse rejects bad arguments this way
            code = e.code
        out = capsys.readouterr()
        return code, out.out, out.err

    return run


class _Stdin:
    def __init__(self, text):
        self.text = text

    def read(self):
        return self.text

    def isatty(self):
        return False


def ck_process(home: Path, *args, env=None, cwd=None, stdin=None) -> subprocess.Popen:
    """Start ck as its own process (for concurrency)."""
    return subprocess.Popen(
        [sys.executable, "-c", LAUNCHER, *map(str, args)],
        env=clean_env(CK_HOME=str(home), **(env or {})),
        cwd=cwd,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def count(home: Path, sql: str, *params) -> int:
    con = board.connect(board.db_path(home))
    try:
        return con.execute(sql, params).fetchone()[0]
    finally:
        con.close()
