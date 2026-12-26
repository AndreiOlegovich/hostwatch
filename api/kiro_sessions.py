"""Kiro CLI sessions: ~/.kiro/sessions/<workspace>/sess_<uuid>/ with session.json and messages.jsonl.

messages.jsonl holds one {id, timestamp, payload} record per line. Kiro counts usage in credits,
not tokens.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

from . import artifacts
from .common import TEXT_CHARS, Item, Parsed, parse_iso, shorten, tool_summary

SESSION_ID = re.compile(r"^sess_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EDIT_TOOLS = {"fs_write", "fs_append", "str_replace"}
SHELL_TOOLS = {"execute_bash"}
# Records that mark when the session was being worked in.
ACTIVITY = {"user", "assistant", "tool_call", "tool_result", "turn_end"}
NOTIFICATION = "Background job notification"


def session_folders(root: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    if not root.is_dir():
        return found
    for path in root.glob("*/sess_*/messages.jsonl"):
        if SESSION_ID.match(path.parent.name):
            found[path.parent.name] = path.parent
    return found


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _meta(folder: Path) -> dict:
    try:
        return _dict(json.loads((folder / "session.json").read_text(encoding="utf-8", errors="replace")))
    except (OSError, ValueError):
        return {}


def _typed(payload: dict) -> bool:
    """Whether a person wrote this user record; Kiro also sends its own as the user."""
    kiro = _dict(_dict(payload.get("_meta")).get("kiro"))
    return not kiro.get("notification") and not kiro.get("syntheticUserMessageReason")


def _user(parsed: Parsed, payload: dict, when: float | None, full: bool) -> None:
    text = payload.get("content")
    if not _typed(payload):
        # One finished job is recorded twice, as a steer and as a prompt.
        if full and not (parsed.items and parsed.items[-1].text == NOTIFICATION):
            parsed.items.append(Item("event", when, NOTIFICATION))
    elif isinstance(text, str) and text.strip():
        parsed.prompts.append(shorten(text.strip(), TEXT_CHARS))
        artifacts.record_prompt(parsed, text.strip(), when)
        if full:
            parsed.items.append(Item("user", when, parsed.prompts[-1]))


def _tool(parsed: Parsed, payload: dict, when: float | None, shell: dict, full: bool) -> None:
    name = str(payload.get("toolName") or "tool")
    data = _dict(payload.get("args"))
    # Tools loaded on demand are called through a wrapper named tool_call.
    if name == "tool_call" and isinstance(data.get("tool_id"), str):
        name = data["tool_id"].removeprefix("tool::")
        data = _dict(data.get("arguments"))
    parsed.tool_counts[name] += 1
    if name in EDIT_TOOLS:
        path = data.get("path")
        if isinstance(path, str) and path:
            parsed.add_file(os.path.normpath(os.path.join(parsed.directory, path)))
    if name in SHELL_TOOLS:
        cwd = parsed.directory
        if isinstance(data.get("cwd"), str) and data["cwd"]:
            cwd = os.path.join(parsed.directory, data["cwd"])
            parsed.cwds.add(cwd)
        shell[payload.get("toolCallId")] = (data.get("command"), cwd, when)
    if name == "read_file":
        shell[payload.get("toolCallId")] = ("", str(data.get("path") or ""), None)
    if full:
        parsed.items.append(Item("tool", when, tool_summary(name, data), name))


def _credits(parsed: Parsed, payload: dict) -> None:
    for turn in payload.get("promptTurnSummaries") or []:
        turn = _dict(turn)
        if turn.get("unit") == "credit" and isinstance(turn.get("usage"), int | float):
            parsed.credits = (parsed.credits or 0.0) + turn["usage"]


def parse(folder: Path, full: bool = False) -> Parsed:
    meta = _meta(folder)
    parsed = Parsed(source="kiro", id=folder.name)
    title = meta.get("title")
    parsed.title = title if isinstance(title, str) else ""
    roots = [root for root in meta.get("rootPaths") or [] if isinstance(root, str) and root]
    parsed.directory = roots[0] if roots else ""
    parsed.cwds.update(roots)
    parsed.add_model(meta.get("modelId"))
    shell: dict = {}
    with (folder / "messages.jsonl").open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = _dict(json.loads(line))
            except ValueError:
                continue
            payload = _dict(record.get("payload"))
            kind = payload.get("type")
            when = parse_iso(record.get("timestamp"))
            if kind in ACTIVITY:
                parsed.touch(when)
            if kind == "user":
                _user(parsed, payload, when, full)
            elif kind == "assistant":
                text = payload.get("content")
                if payload.get("operationType") != "Reasoning" and isinstance(text, str) and text.strip():
                    parsed.assistant_messages += 1
                    if full:
                        parsed.items.append(Item("assistant", when, shorten(text, TEXT_CHARS)))
            elif kind == "tool_call":
                _tool(parsed, payload, when, shell, full)
            elif kind == "tool_result":
                if payload.get("toolCallId") in shell:
                    content = payload.get("content")
                    output = content if isinstance(content, str) else json.dumps(content)
                    parsed.add_commits(output, when)
                    command, cwd, start = shell[payload["toolCallId"]]
                    if start:
                        artifacts.record(parsed, command, cwd, start, when, output)
                    else:
                        text = content if isinstance(content, str) else output
                        artifacts.record_read(parsed, cwd, text, when)
            elif kind == "session_metadata" and payload.get("key") == "job":
                # A command moved to the background reports its output when the job ends.
                parsed.add_commits(_dict(payload.get("value")).get("result"), when)
            elif kind == "usage_summary":
                _credits(parsed, payload)
            elif kind == "turn_end" and full and payload.get("stopReason") not in (None, "end_turn"):
                parsed.items.append(Item("interrupt", when, f"Reply stopped: {payload['stopReason']}"))
    return parsed


class KiroStore:
    """Parses each session once and again only when one of its two files changes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[str, tuple[tuple[int, ...], Parsed]] = {}
        self._lock = threading.Lock()

    def available(self) -> bool:
        return self.root.is_dir()

    def summaries(self) -> list[Parsed]:
        folders = session_folders(self.root)
        result = []
        for session_id, folder in folders.items():
            try:
                stats = [(folder / name).stat() for name in ("messages.jsonl", "session.json")]
            except OSError:
                continue
            key = tuple(value for stat in stats for value in (stat.st_mtime_ns, stat.st_size))
            with self._lock:
                cached = self._cache.get(session_id)
            if cached and cached[0] == key:
                parsed = cached[1]
            else:
                parsed = parse(folder)
                with self._lock:
                    self._cache[session_id] = (key, parsed)
            if parsed.prompts or parsed.assistant_messages:
                result.append(parsed)
        with self._lock:
            for gone in set(self._cache) - set(folders):
                del self._cache[gone]
        return result

    def detail(self, session_id: str) -> Parsed | None:
        if not SESSION_ID.match(session_id):
            return None
        folder = session_folders(self.root).get(session_id)
        return parse(folder, full=True) if folder else None
