"""Agent, session and project detection, including agents started inside other agents.

The environments mirror what each agent exports in a real session.
"""

import os
import subprocess

import pytest

from ck import provenance
from ck.provenance import detect_agent

CLAUDE = {"AI_AGENT": "claude-code_2-0-0_cli", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "c-1"}
CODEX = {"CODEX_THREAD_ID": "x-1", "CODEX_SESSION_ID": "x-1", "CODEX_CI": "1"}
PI = {"AI_AGENT": "pi", "PI_CODING_AGENT": "true", "PI_SESSION_ID": "p-1"}
ANTIGRAVITY = {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "g-1", "ANTIGRAVITY_TRAJECTORY_ID": "g-t"}


@pytest.mark.parametrize(
    "env, names, expected",
    [
        (CLAUDE, ["bash", "claude", "t3"], ("claude-code", "c-1")),
        (CODEX, ["bash", "codex", "t3"], ("codex", "x-1")),
        (PI, ["bash", "pi", "t3"], ("pi", "p-1")),
        (ANTIGRAVITY, ["antigravity", "t3", "t3"], ("antigravity", "g-1")),
        # Antigravity sets no AI_AGENT either, so started from Claude Code it keeps Claude's.
        ({**CLAUDE, **ANTIGRAVITY}, ["bash", "antigravity", "bash", "claude"], ("antigravity", "g-1")),
        ({**CLAUDE, **ANTIGRAVITY}, [], ("antigravity", "g-1")),
        (ANTIGRAVITY, [], ("antigravity", "g-1")),
        # Codex started from Claude Code keeps Claude's AI_AGENT and session id.
        ({**CLAUDE, **CODEX}, ["bash", "codex", "timeout", "bash", "claude"], ("codex", "x-1")),
        # Pi started from Claude Code sets its own AI_AGENT.
        ({**CLAUDE, **PI}, ["bash", "pi", "bash", "claude"], ("pi", "p-1")),
        # Claude Code started from Codex: the nearest agent process wins.
        ({**CODEX, **CLAUDE}, ["bash", "claude", "bash", "codex"], ("claude-code", "c-1")),
        # Ancestors hidden (a sandbox's PID namespace): the environment decides.
        ({**CLAUDE, **CODEX}, [], ("codex", "x-1")),
        ({**CLAUDE, **PI}, [], ("pi", "p-1")),
        (CLAUDE, [], ("claude-code", "c-1")),
        ({"CODEX_SESSION_ID": "x-2"}, [], ("codex", "x-2")),
        ({}, ["bash", "sshd"], ("user", None)),
        # An agent process without its session variable records no session.
        ({}, ["bash", "pi"], ("pi", None)),
    ],
)
def test_detect_agent(env, names, expected):
    assert detect_agent(env, names) == expected


def test_as_overrides_the_agent_but_keeps_the_session(monkeypatch):
    monkeypatch.setattr(provenance, "ancestors", lambda *a, **k: iter(["claude"]))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "c-9")
    author = provenance.detect("nightly-job", with_git=False)
    assert (author.agent, author.session) == ("nightly-job", "c-9")


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="no /proc here; the environment decides the agent")
def test_ancestors_reads_the_real_process_tree():
    child = subprocess.run(
        ["python3", "-c", "import ck.provenance as p; print(list(p.ancestors())[:2])"],
        capture_output=True, text=True, check=True,
        env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(provenance.__file__))},
    )
    assert child.stdout.startswith("['python")  # this test's interpreter is the child's parent


def test_git_info_names_the_main_checkout_for_a_worktree(tmp_path):
    repo = tmp_path / "myproject"
    repo.mkdir()

    def git(*a, cwd=repo):
        return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    git("worktree", "add", "-q", str(tmp_path / "wt-feature"))
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    (repo / "sub").mkdir()
    assert provenance.git_info(str(repo / "sub")) == ("myproject", head)
    assert provenance.git_info(str(tmp_path / "wt-feature")) == ("myproject", head)
    assert provenance.git_info(str(tmp_path)) == (None, None)


def test_a_repo_without_commits_has_a_project_and_no_commit(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "fresh")], check=True)
    assert provenance.git_info(str(tmp_path / "fresh")) == ("fresh", None)
