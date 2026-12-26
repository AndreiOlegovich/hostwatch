"""Branches, worktrees and containers: what commands say, and what the host helper sees."""

from __future__ import annotations

import subprocess
from pathlib import Path

from agent_repos import Repositories
from api import artifacts
from api.common import Parsed


def session(*runs: tuple[str, str]) -> Parsed:
    parsed = Parsed(source="claude", id="me", cwds={"/repo"}, times=[1000.0, 1100.0])
    for command, output in runs:
        artifacts.record(parsed, command, "/repo", 1000.0, 1001.0, output)
    return parsed


def events(parsed: Parsed) -> list[tuple[str, str, str]]:
    return [(e.kind, e.name, e.action) for e in parsed.events]


def test_commands_are_read_and_quoted_text_is_not() -> None:
    parsed = session(
        ("W=/w/a; git -C /repo worktree add -q $W -b agent/a main && git switch -c topic", ""),
        ("docker run -d --name web -p 80:80 nginx && docker run --rm alpine ls --name no", ""),
        ("echo 'git switch -c quoted'\ncat > x <<'EOF'\ndocker run --name inside img\nEOF", ""),
        ("./setup.sh", "Switched to a new branch 'from-script'\n Container app-db-1  Created\n"),
    )
    assert events(parsed) == [
        ("worktree", "/w/a", "create"),
        ("branch", "agent/a", "create"),
        ("branch", "topic", "create"),
        ("container", "web", "create"),
        ("container", "alpine", "throwaway"),
        ("branch", "from-script", "create"),
        ("container", "app-db-1", "create"),
    ]


def test_removed_then_run_again_is_recreated() -> None:
    parsed = session(("docker rm -f web && docker run -d --name web nginx", "web\nabc\n"))
    assert events(parsed) == [("container", "web", "remove"), ("container", "web", "recreate")]
    defensive = session(("docker rm -f web 2>/dev/null; docker run -d --name web nginx", ""))
    assert events(defensive)[-1] == ("container", "web", "create")


TABLE = """## Session artifacts
from-session: sender

| kind | name | where | created by | state now | handover |
|---|---|---|---|---|---|
| worktree | /other/wt | /other/repo | author | not in main, uncommitted | yours |
| branch | keep-off | /other/repo | author | in main | do-not-touch |
"""


def test_handover_table_takes_only_what_is_yours() -> None:
    parsed = Parsed(source="claude", id="me", cwds={"/repo"})
    parsed.prompts.append("read /tasks/brief.md")
    numbered = "".join(f"{n}\t{line}\n" for n, line in enumerate(TABLE.splitlines(), 1))
    artifacts.record_read(parsed, "/tasks/brief.md", numbered, 2.0)
    artifacts.record_read(parsed, "/tasks/unrelated.md", TABLE, 3.0)
    assert len(parsed.handovers) == 1
    assert artifacts.handover_directories(parsed) == {"/other/repo"}
    found = artifacts.assemble(parsed, None, {}, 3600, sources={"author": "claude"})
    [item] = found["items"]
    assert (item["name"], item["repo"], item["origin"]) == ("/other/wt", "/other/repo", "inherited")
    assert item["from_session"] == {"source": "claude", "id": "author"}


def test_templates_and_requests_are_not_handovers() -> None:
    parsed = Parsed(source="claude", id="me")
    artifacts.record_prompt(parsed, "create a takeover message for another claude", 1.0)
    artifacts.record_prompt(parsed, "## Session artifacts\nfrom-session: <id of the session>\n", 2.0)
    assert parsed.handovers == []
    assert artifacts.session_artifacts("## Session artifacts\nfrom-session: x\n\nnone\n") == ("x", [])


def test_deleted_worktree_is_judged_by_its_branch() -> None:
    parsed = session(("git worktree add /repo-a -b agent/a", "[agent/a 1a2b3c4] Work\n"))
    data = {"branches": [], "worktrees": [], "checkouts": [], "merged": [], "tips": {"1a2b3c4": False}}
    seen = {"dirs": {"/repo": "/repo"}, "repos": {"/repo": data}, "containers": [], "history": []}
    found = artifacts.assemble(parsed, seen, artifacts.owners([parsed]), 3600)
    assert [(i["kind"], i["state"]["in_main"]) for i in found["items"]] == [("branch", False), ("worktree", False)]
    data["merged"] = ["agent/a"]
    found = artifacts.assemble(parsed, seen, artifacts.owners([parsed]), 3600)
    assert [i["state"]["in_main"] for i in found["items"]] == [True, True]


def test_helper_snapshot_and_status(tmp_path: Path) -> None:
    repo = tmp_path / "repo"

    def git(*args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)

    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("worktree", "add", "-q", str(tmp_path / "wt"), "-b", "topic")
    (tmp_path / "wt" / "new").write_text("x")

    seen = Repositories(tmp_path / "state.json").snapshot([str(repo)], [str(tmp_path / "wt")], [])
    data = seen["repos"][str(repo)]
    assert [(b["name"], b["in_main"]) for b in data["branches"]] == [("topic", True)]
    assert [(w["branch"], w["dirty"]) for w in data["worktrees"]] == [("topic", True)]

    parsed = Parsed(source="claude", id="me", cwds={str(repo)}, times=[data["branches"][0]["created"]])
    artifacts.record(parsed, "git branch topic && git branch gone", str(repo), parsed.times[0], None, "")
    seen["containers"] = []
    found = artifacts.assemble(parsed, seen, artifacts.owners([parsed]), 3600)
    states = {(i["kind"], i["name"]): i["state"]["exists"] for i in found["items"]}
    assert states[("branch", "topic")] is True
    assert states[("branch", "gone")] is False
    assert found["left_over"] == 2  # the branch and its worktree, which only timing shows
