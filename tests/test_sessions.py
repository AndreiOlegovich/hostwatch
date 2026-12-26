"""Session readers: what counts as a written prompt, and how a reply cut short is marked."""

from __future__ import annotations

import json
from pathlib import Path

from api.claude_sessions import parse as parse_claude
from api.common import resume_command
from api.kiro_sessions import KiroStore

KIRO_ID = "sess_00000000-0000-0000-0000-000000000001"


def write_lines(path: Path, entries: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return path


def test_claude_interrupt_is_not_a_prompt(tmp_path: Path) -> None:
    def user(text: str) -> dict:
        return {"type": "user", "message": {"content": [{"type": "text", "text": text}]}}

    path = write_lines(tmp_path / "p" / "s.jsonl", [user("fix the bug"), user("[Request interrupted by user]")])
    parsed = parse_claude(path, full=True)
    assert parsed.prompts == ["fix the bug"]
    assert [item.kind for item in parsed.items] == ["user", "interrupt"]


def test_kiro_session(tmp_path: Path) -> None:
    folder = tmp_path / "workspace" / KIRO_ID
    notice = {"notification": {"kind": "system-notification"}}
    payloads = [
        {"type": "user", "content": "write the page"},
        {"type": "assistant", "operationType": "Reasoning", "content": "..."},
        {"type": "assistant", "operationType": "Say", "content": "Writing it."},
        {"type": "tool_call", "toolCallId": "a", "toolName": "fs_write", "args": {"path": "page.php"}},
        {"type": "tool_call", "toolCallId": "b", "toolName": "execute_bash", "args": {"command": "git commit"}},
        {"type": "tool_result", "toolCallId": "b", "content": "[main 1a2b3c4] Add the page"},
        {"type": "tool_call", "toolName": "tool_call", "args": {"tool_id": "tool::search", "arguments": {}}},
        {"type": "user", "content": "[JOB NOTIFICATION]", "source": "steer", "_meta": {"kiro": notice}},
        {"type": "usage_summary", "promptTurnSummaries": [{"unit": "credit", "usage": 1.5}]},
        {"type": "turn_end", "stopReason": "error"},
    ]
    stamp = "2026-12-18T09:00:00.000Z"
    write_lines(folder / "messages.jsonl", [{"timestamp": stamp, "payload": payload} for payload in payloads])
    (folder / "session.json").write_text(json.dumps({"title": "Page", "rootPaths": ["/repo"]}))

    store = KiroStore(tmp_path)
    assert [parsed.id for parsed in store.summaries()] == [KIRO_ID]
    parsed = store.detail(KIRO_ID)
    assert parsed.prompts == ["write the page"]
    assert parsed.files == ["/repo/page.php"]
    assert parsed.tool_counts == {"fs_write": 1, "execute_bash": 1, "search": 1}
    assert [commit.subject for commit in parsed.transcript_commits] == ["Add the page"]
    assert parsed.credits == 1.5
    assert [item.kind for item in parsed.items] == ["user", "assistant", "tool", "tool", "tool", "event", "interrupt"]
    assert store.detail("sess_nope") is None
    assert resume_command("kiro", "/repo", KIRO_ID) == f"cd /repo && kiro-cli chat --resume-id {KIRO_ID}"
