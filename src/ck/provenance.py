"""Who is calling ck: agent, session, T3 thread, project and commit.

The agent is the nearest agent process above ck. When ancestors are hidden
(a sandbox with its own PID namespace), the environment decides instead.
Agents started inside other agents inherit the outer agent's variables:
Codex sets no AI_AGENT, so a Codex session started from Claude Code still
carries Claude's AI_AGENT and CLAUDE_CODE_SESSION_ID.
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Basename of argv[0] of an agent process -> the agent's name on the board.
AGENT_PROCESSES = {"claude": "claude-code", "codex": "codex", "pi": "pi", "antigravity": "antigravity"}

# Variables each agent sets to its own session id, most preferred first.
SESSION_VARS = {
    "claude-code": ("CLAUDE_CODE_SESSION_ID",),
    "codex": ("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
    "pi": ("PI_SESSION_ID",),
    "antigravity": ("ANTIGRAVITY_CONVERSATION_ID",),
}


@dataclass(frozen=True)
class Author:
    agent: str
    session: str | None
    t3_thread: str | None
    project: str | None
    git_commit: str | None


def ancestors(pid: int | None = None, limit: int = 32):
    """Yield the argv[0] basename of each ancestor process, nearest first."""
    pid = os.getppid() if pid is None else pid
    while pid > 1 and limit > 0:
        try:
            argv0 = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0", 1)[0]
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return
        words = argv0.decode(errors="replace").split()
        yield os.path.basename(words[0]) if words else ""
        # The command name in field 2 may contain spaces; ppid follows the state.
        pid = int(stat.rsplit(")", 1)[1].split()[1])
        limit -= 1


def detect_agent(env, names) -> tuple[str, str | None]:
    """Return (agent, session) from ancestor names (nearest first) and env."""
    for name in names:
        agent = AGENT_PROCESSES.get(name)
        if agent:
            return agent, _session(env, agent)
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"):
        agent = "codex"
    elif env.get("AI_AGENT") == "pi":
        agent = "pi"
    elif env.get("ANTIGRAVITY_AGENT") or env.get("ANTIGRAVITY_CONVERSATION_ID"):
        agent = "antigravity"
    elif env.get("AI_AGENT", "").startswith("claude-code") or env.get("CLAUDE_CODE_SESSION_ID"):
        agent = "claude-code"
    else:
        return "user", None
    return agent, _session(env, agent)


def _session(env, agent: str) -> str | None:
    return next((env[v] for v in SESSION_VARS[agent] if env.get(v)), None)


def git_info(cwd: str) -> tuple[str | None, str | None]:
    """Return (project, commit) for the git checkout containing cwd.

    The project is the main checkout's directory name, so a worktree counts
    as its repository.
    """
    out = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel")
    if not out:
        return None, None
    common, top = (out.splitlines() + ["", ""])[:2]
    common_dir = Path(common)
    project = common_dir.parent.name if common_dir.name == ".git" else Path(top).name
    return project or None, _git(cwd, "rev-parse", "--verify", "-q", "HEAD")


def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def detect(as_agent: str | None = None, with_git: bool = True) -> Author:
    env = os.environ
    agent, session = detect_agent(env, ancestors())
    project, commit = git_info(os.getcwd()) if with_git else (None, None)
    return Author(
        agent=as_agent or agent,
        session=session,
        t3_thread=env.get("T3CODE_THREAD_ID") or None,
        project=project,
        git_commit=commit,
    )
