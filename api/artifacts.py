"""Branches, worktrees and containers per session.

Readers feed every shell command and its output to `record`. `assemble` joins that evidence
with the host helper's snapshot: what exists now and what it has recorded earlier.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass

from .common import Parsed, iso, segments

HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2[ \t]*(?=\n|$)", re.DOTALL)
SEPARATORS = "();<>|&\n"
READERS = {"cat", "grep", "rg", "sed", "awk", "head", "tail", "less", "echo", "printf", "ls", "find", "jq", "wc"}
RUNS = re.compile(r"\b(docker|make|git)\b|\./|\.sh\b|\.py\b|\bnpm\b|\bbash\b")
ASSIGN = re.compile(r"^([A-Za-z_]\w*)=(.*)$")
VARIABLE = re.compile(r"\$\{?([A-Za-z_]\w*)\}?")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]*$")
# docker run options that take their value as the next word.
VALUE_OPTIONS = {
    "-a",
    "-c",
    "-e",
    "-h",
    "-l",
    "-m",
    "-p",
    "-u",
    "-v",
    "-w",
    "--add-host",
    "--cap-add",
    "--cap-drop",
    "--cpus",
    "--device",
    "--dns",
    "--entrypoint",
    "--env",
    "--env-file",
    "--expose",
    "--gpus",
    "--group-add",
    "--health-cmd",
    "--hostname",
    "--ip",
    "--label",
    "--log-driver",
    "--log-opt",
    "--memory",
    "--mount",
    "--name",
    "--network",
    "--pid",
    "--platform",
    "--publish",
    "--pull",
    "--restart",
    "--security-opt",
    "--shm-size",
    "--stop-signal",
    "--stop-timeout",
    "--tmpfs",
    "--ulimit",
    "--user",
    "--userns",
    "--volume",
    "--volumes-from",
    "--workdir",
}
COMMITTED = re.compile(r"^\[([^\]\s]+)(?: \(root-commit\))? ([0-9a-f]{7,40})\] ", re.MULTILINE)
SWITCHED = re.compile(r"^Switched to a new branch '([^']+)'", re.MULTILINE)
PREPARING = re.compile(r"^Preparing worktree \(new branch '([^']+)'\)", re.MULTILINE)
DELETED = re.compile(r"^Deleted branch (\S+) \(was ([0-9a-f]{7,40})\)", re.MULTILINE)
COMPOSE = re.compile(r"^\s*(?:✔\s*)?Container (\S+)\s+(Created|Recreated)\b", re.MULTILINE)
TAKEOVER = re.compile(r"take[- ]?over|hand[- ]?(?:over|off)", re.IGNORECASE)
# A request to write such a message is not one received.
ASKS_FOR_ONE = re.compile(
    r"\b(create|prepare|write|print|make|improv\w*)\b[^.\n]{0,40}(take[- ]?over|hand[- ]?(over|off))", re.IGNORECASE
)
# The section's format is defined in ~/.claude/skills/takeover/SKILL.md. A real one names its
# session; a template or a mention of the heading does not.
SECTION = re.compile(r"^## Session artifacts[ \t]*\n\s*from-session:[ \t]*(?!<)`?([\w-]+)", re.MULTILINE)
# File reading tools number their lines.
LINE_NUMBER = re.compile(r"^[ \t]*\d+(?:\t|→|\| )", re.MULTILINE)
ANOTHER = "Created at the same time, probably by another session"


@dataclass
class Event:
    kind: str  # branch, worktree or container
    name: str
    action: str  # create, recreate, remove or throwaway
    time: float
    directory: str = ""
    tip: str = ""
    branch: str = ""  # the branch a new worktree was made on


def commands(text: str, cwd: str, home: str) -> list[tuple[list[str], str]]:
    """The simple commands in a shell line, each with the directory it runs in."""
    text = HEREDOC.sub("\n", text.replace("\\\n", " "))
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=SEPARATORS)
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return []
    variables = {"HOME": home}

    def expand(word: str) -> str:
        word = VARIABLE.sub(lambda m: variables.get(m.group(1), m.group(0)), word)
        return home + word[1:] if home and (word == "~" or word.startswith("~/")) else word

    found, words = [], []
    for token in [*tokens, "\n"]:
        if token and all(char in SEPARATORS for char in token):
            while words and (match := ASSIGN.match(words[0])):
                variables[match.group(1)] = expand(match.group(2))
                words.pop(0)
            while words and words[0] in ("then", "do", "else", "sudo", "nohup", "time", "exec", "{", "!"):
                words.pop(0)
            if words and words[0].startswith("#"):
                words = []
            if len(words) > 1 and words[0] == "cd":
                cwd = os.path.normpath(os.path.join(cwd, expand(words[1])))
            elif words:
                found.append(([expand(word) for word in words], cwd))
            words = []
        else:
            words.append(token)
    return found


def _git(words: list[str], cwd: str) -> list[tuple[str, str, str, str]]:
    """(kind, name, action, directory) for one git command."""
    args = words[1:]
    while args and args[0].startswith("-"):
        if args[0] == "-C" and len(args) > 1:
            cwd = os.path.normpath(os.path.join(cwd, args[1]))
        args = args[2:] if args[0] in ("-C", "-c") else args[1:]
    if not args:
        return []
    command, rest = args[0], args[1:]
    found = []
    if command in ("switch", "checkout"):
        flags = ("-c", "-C", "--create") if command == "switch" else ("-b", "-B")
        for flag, value in zip(rest, rest[1:], strict=False):
            if flag in flags:
                found.append(("branch", value, "create", cwd))
    elif command == "branch":
        plain = [word for word in rest if not word.startswith("-")]
        flags = {word for word in rest if word.startswith("-")}
        if flags & {"-d", "-D", "--delete"}:
            found += [("branch", name, "remove", cwd) for name in plain]
        elif plain and flags <= {"-f", "--force", "--track", "--no-track", "-q"}:
            found.append(("branch", plain[0], "create", cwd))
    elif command == "worktree" and rest[:1] == ["remove"]:
        for path in [word for word in rest[1:] if not word.startswith("-")][:1]:
            found.append(("worktree", os.path.normpath(os.path.join(cwd, path)), "remove", cwd))
    elif command == "worktree" and rest[:1] == ["add"]:
        plain, branch, detached = [], "", False
        options = iter(rest[1:])
        for word in options:
            if word in ("-b", "-B"):
                branch = next(options, "")
            elif word == "--reason":
                next(options, "")
            elif word in ("-d", "--detach"):
                detached = True
            elif not word.startswith("-"):
                plain.append(word)
        if plain:
            path = os.path.normpath(os.path.join(cwd, plain[0]))
            found.append(("worktree", path, "create", cwd))
            # With no commit named, git makes a branch after the folder.
            if not branch and not detached and len(plain) == 1:
                branch = os.path.basename(path)
            if branch:
                found.append(("branch", branch, "create", cwd))
    return found


def _docker(words: list[str], cwd: str, output: str) -> list[tuple[str, str, str, str]]:
    args = words[1:]
    if args[:1] == ["container"]:
        args = args[1:]
    if not args:
        return []
    if args[0] == "compose" or words[0] == "docker-compose":
        if "run" in args and "--rm" in args:
            return [("container", "compose run", "throwaway", cwd)]
        return []
    command, rest = args[0], args[1:]
    if command == "rm":
        # docker rm prints each name it removed, which shows the container was there.
        printed = set(output.split())
        return [
            ("container", name, "remove" if name in printed else "remove?", cwd)
            for name in rest
            if not name.startswith("-") and NAME.match(name)
        ]
    if command not in ("run", "create"):
        return []
    name, throwaway, image = "", False, ""
    options = iter(rest)
    for word in options:
        if word == "--rm":
            throwaway = True
        elif word == "--name":
            name = next(options, "")
        elif word.startswith("--name="):
            name = word.split("=", 1)[1]
        elif word in VALUE_OPTIONS or re.fullmatch(r"-[a-zA-Z]*[epvuw]", word):
            next(options, "")
        elif not word.startswith("-"):
            image = word
            break
    if throwaway:
        return [("container", name or image, "throwaway", cwd)]
    if not name:
        ids = re.findall(r"^[0-9a-f]{64}$", output, re.MULTILINE)
        name = ids[0][:12] if ids else ""
    return [("container", name, "create", cwd)] if name else []


def _failed(name: str, output: str) -> bool:
    return any(
        name in line and re.search(r"fatal:|error|already exists|already in use|Conflict", line, re.IGNORECASE)
        for line in output.splitlines()
    )


def record(parsed: Parsed, command: object, cwd: str, start: float | None, end: float | None, output: str) -> None:
    """Keep what one shell command tells about branches, worktrees and containers."""
    if not isinstance(command, str) or not start:
        return
    if RUNS.search(command):
        parsed.spans.append((start, end or start, cwd, "docker" in command))
    for name, commit in COMMITTED.findall(output):
        if name not in parsed.tips or start >= parsed.tips[name][0]:
            parsed.tips[name] = (start, commit)
    # Tokenizing is slow, and a session has thousands of commands: skip those that cannot matter.
    printed = any(pattern.search(output) for pattern in (SWITCHED, PREPARING, COMPOSE))
    if not (
        printed
        or "docker" in command
        or re.search(r"\bgit\b.*\b(worktree|switch|checkout|branch)\b", command, re.DOTALL)
    ):
        return
    simple = commands(command, cwd, os.environ.get("HOST_HOME") or os.path.expanduser("~"))
    found: list[tuple[str, str, str, str]] = []
    for words, directory in simple:
        program = os.path.basename(words[0])
        if program == "git":
            found += _git(words, directory)
        elif program in ("docker", "docker-compose"):
            found += _docker(words, directory, output)
    tips = dict(DELETED.findall(output))
    # A script's own git and compose calls show only in what it printed.
    if any(os.path.basename(words[0]) not in READERS for words, _ in simple):
        seen = {(kind, name) for kind, name, _, _ in found}
        for pattern in (SWITCHED, PREPARING):
            found += [
                ("branch", name, "create", cwd) for name in pattern.findall(output) if ("branch", name) not in seen
            ]
        for name, status in COMPOSE.findall(output):
            found.append(("container", name, "recreate" if status == "Recreated" else "create", cwd))
    removed: set[tuple[str, str]] = set()
    worktree: Event | None = None
    for kind, name, action, directory in found:
        if not name or "$" in name or (kind != "worktree" and action != "throwaway" and not NAME.match(name)):
            continue
        if action == "remove?":
            continue
        if action == "remove":
            removed.add((kind, name))
        elif action == "create":
            if _failed(name, output):
                continue
            if (kind, name) in removed:
                action = "recreate"
        event = Event(kind, name, action, start, directory, tips.get(name, ""))
        # `worktree add -b` yields the folder, then its branch.
        if kind == "branch" and action == "create" and worktree:
            worktree.branch = name
        worktree = event if kind == "worktree" and action == "create" else None
        parsed.events.append(event)


def session_artifacts(text: str) -> tuple[str, list[dict[str, str]]] | None:
    """(writing session, table rows) of a `## Session artifacts` section; None without one."""
    text = LINE_NUMBER.sub("", text)
    heading = SECTION.search(text)
    if not heading:
        return None
    rows = []
    for line in text[heading.end() :].splitlines():
        if line.startswith("## "):
            break
        cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
        if line.lstrip().startswith("|") and len(cells) >= 6 and cells[0] in ("branch", "worktree", "container"):
            row = dict(zip(("kind", "name", "where", "created_by", "state", "handover"), cells, strict=False))
            rows.append({**row, "line": line.strip()})
    return heading.group(1), rows


def record_prompt(parsed: Parsed, text: str, when: float | None) -> None:
    """Keep a message that hands work over from another session."""
    if when and (session_artifacts(text) or (TAKEOVER.search(text) and not ASKS_FOR_ONE.search(text))):
        parsed.handovers.append((when, text))


def record_read(parsed: Parsed, path: object, text: str, when: float | None) -> None:
    """A file the session was pointed to, and that holds a handover, is part of the message."""
    if not when or not isinstance(path, str) or not path:
        return
    name = os.path.basename(path)
    pointed = session_artifacts(text) and any(name in prompt for prompt in parsed.prompts)
    if pointed or (parsed.handovers and TAKEOVER.search(name)):
        parsed.handovers.append((when, text))


def handover_directories(parsed: Parsed) -> set[str]:
    """Repositories that tables name, so that the helper looks at them too."""
    found = set()
    for _, text in parsed.handovers:
        section = session_artifacts(text)
        for row in section[1] if section else []:
            if row["kind"] != "container" and row["where"].startswith("/"):
                found.add(row["where"])
    return found


def mentioned(name: str, text: str) -> str:
    """The line of a message that names something, or nothing."""
    if len(name) < 4:
        return ""
    pattern = re.compile(rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)")
    for line in text.splitlines():
        if pattern.search(line):
            return line.strip()[:200]
    return ""


def owners(sessions: list[Parsed]) -> dict[tuple[str, str], tuple[float, str, str]]:
    """Which session's commands first created each thing."""
    found: dict[tuple[str, str], tuple[float, str, str]] = {}
    for parsed in sessions:
        for event in parsed.events:
            key = (event.kind, event.name)
            if event.action == "create" and (key not in found or event.time < found[key][0]):
                found[key] = (event.time, parsed.source, parsed.id)
    return found


def branch_tips(sessions: list[Parsed]) -> dict[str, str]:
    """The last commit known for every branch the sessions made or removed."""
    last: dict[str, tuple[float, str]] = {}
    removed: dict[str, str] = {}
    names = {e.name for parsed in sessions for e in parsed.events if e.kind == "branch"}
    for parsed in sessions:
        for name, (when, commit) in parsed.tips.items():
            if name in names and (name not in last or when > last[name][0]):
                last[name] = (when, commit)
        removed.update({e.name: e.tip for e in parsed.events if e.kind == "branch" and e.tip})
    # "Deleted branch x (was …)" is the tip itself; a printed commit only the last one seen.
    return {**{name: commit for name, (_, commit) in last.items()}, **removed}


def cleanup(kind: str, name: str, repo: str, state: dict) -> dict[str, str]:
    """Commands to copy; Hostwatch never runs them."""
    if not state.get("exists"):
        return {}
    quoted = shlex.quote(name)
    if kind == "container":
        if state.get("running"):
            return {"stop": f"docker stop {quoted}", "delete": f"docker rm -f {quoted}"}
        return {"delete": f"docker rm {quoted}"}
    git = f"git -C {shlex.quote(repo)}"
    if kind == "worktree":
        return {"delete": f"{git} worktree remove {quoted}"}
    return {"delete": f"{git} branch {'-d' if state.get('in_main') else '-D'} {quoted}"}


def _under(path: str, roots: set[str]) -> bool:
    return any(path == root or path.startswith(root + "/") for root in roots if root)


def assemble(
    parsed: Parsed,
    snapshot: dict | None,
    owned: dict,
    gap: float,
    ends: dict | None = None,
    sources: dict[str, str] | None = None,
) -> dict:
    """Everything the session created, recreated or was handed, with its state now."""
    throwaway = [
        {"name": event.name, "time": iso(event.time)} for event in parsed.events if event.action == "throwaway"
    ]
    known = snapshot is not None
    snapshot = snapshot or {"dirs": {}, "repos": {}, "containers": None, "history": []}
    ends = ends if ends is not None else branch_tips([parsed])
    start = min(parsed.times, default=0)
    branch_of = {e.name: e.branch for e in parsed.events if e.kind == "worktree" and e.branch}
    runs = segments(parsed.times, gap)
    home_repos = {snapshot["dirs"][cwd] for cwd in parsed.cwds if cwd in snapshot["dirs"]}
    live: dict[tuple[str, str], dict] = {}
    for repo, data in snapshot["repos"].items():
        for item in data["branches"]:
            live.setdefault(("branch", f"{repo}\0{item['name']}"), {**item, "repo": repo})
        for item in data["worktrees"]:
            live[("worktree", item["path"])] = {**item, "repo": repo}
    for item in snapshot["containers"] or []:
        live[("container", item["name"])] = item
    recorded: dict[tuple[str, str], dict] = {}
    for item in snapshot["history"]:
        name = item.get("path") or item.get("name", "")
        key = f"{item.get('repo')}\0{name}" if item["kind"] == "branch" else name
        recorded[(item["kind"], key)] = item

    def find(kind: str, name: str, directory: str = "") -> tuple[str, dict | None, dict | None]:
        """(repo, what exists now, what was recorded) for a name."""
        if kind == "container":
            now = live.get((kind, name)) or next(
                (v for (k, _), v in live.items() if k == kind and v["id"].startswith(name)), None
            )
            return "", now, recorded.get((kind, name))
        if kind == "worktree":
            now, old = live.get((kind, name)), recorded.get((kind, name))
            return (now or old or {}).get("repo", snapshot["dirs"].get(directory, "")), now, old
        repo = snapshot["dirs"].get(directory, "")
        if not repo and directory.startswith("/tmp/"):
            return directory, None, None  # a temporary repository, gone since
        candidates = [repo] if repo else sorted(home_repos) or list(snapshot["repos"])
        for candidate in candidates:
            key = (kind, f"{candidate}\0{name}")
            if key in live or key in recorded:
                return candidate, live.get(key), recorded.get(key)
        return repo or next(iter(sorted(home_repos)), ""), None, None

    entries: dict[tuple[str, str, str], dict] = {}

    def add(kind: str, name: str, repo: str, origin: str, now: dict | None, old: dict | None, **extra: object) -> None:
        key = (kind, name, repo)
        if key in entries:
            return
        seen = known and (kind != "container" or snapshot["containers"] is not None)
        state: dict[str, object] = {"exists": bool(now) if seen else None}
        if kind == "container":
            state["running"] = bool(now) and now["state"] in ("running", "restarting", "paused") if seen else None
        else:
            branch = name if kind == "branch" else (now or old or {}).get("branch") or branch_of.get(name, "")
            data = snapshot["repos"].get(repo, {})
            in_main = (now or old or {}).get("in_main")
            if in_main is None and not now and branch in data.get("merged", []):
                in_main = True
            if in_main is None:
                tip = (now or old or {}).get("tip") or ends.get(branch, "")
                in_main = data.get("tips", {}).get(tip)
            state["in_main"] = in_main
            if kind == "worktree":
                state["dirty"] = (now or {}).get("dirty")
        owner = owned.get((kind, name))
        # A table states who created the item; that holds along a chain of takeovers.
        if extra.get("creator") in (sources or {}):
            owner = (0.0, sources[extra["creator"]], extra["creator"])
        entries[key] = {
            "kind": kind,
            "name": name,
            "repo": repo,
            "origin": origin,
            "time": iso(extra.get("time") or (now or old or {}).get("created")),
            "line": extra.get("line", ""),
            "from_session": {"source": owner[1], "id": owner[2]} if owner and owner[2] != parsed.id else None,
            "state": state,
            "commands": cleanup(kind, name, repo, state),
        }

    # 1. What the session's own commands and their output say it created.
    first: dict[tuple[str, str], Event] = {}
    for event in parsed.events:
        if event.action in ("create", "recreate"):
            first.setdefault((event.kind, event.name), event)
    for (kind, name), event in first.items():
        repo, now, old = find(kind, name, event.directory)
        made = (now or {}).get("created")
        if kind != "container" and event.action == "create" and made and made < start - 60:
            continue  # it was there before the session, as with checkout -B
        origin = "recreated" if event.action == "recreate" else "created"
        add(kind, name, repo, origin, now, old, time=event.time)

    # 2. What a message handed over.
    for when, text in parsed.handovers:
        section = session_artifacts(text)
        if section:
            sender, rows = section
            for row in rows if sender != parsed.id else []:
                if row["handover"] != "yours":
                    continue
                kind, name = row["kind"], row["name"]
                where = row["where"] if kind != "container" else ""
                repo, now, old = find(kind, name, where)
                creator = row["created_by"]
                add(kind, name, repo or where, "inherited", now, old, line=row["line"], creator=creator)
            continue
        named: dict[tuple[str, str], str] = {key: "" for key in owned if owned[key][2] != parsed.id}
        for kind, key in [*live, *recorded]:
            named.setdefault((kind, key.split("\0")[-1]), "")
        for kind, name in named:
            line = mentioned(name, text)
            if not line:
                continue
            repo, now, old = find(kind, name)
            made = (now or old or {}).get("created") or owned.get((kind, name), (None,))[0]
            if not made or made < when:
                add(kind, name, repo, "inherited", now, old, line=line)

    # 3. What appeared while the session was active, without a command that names it.
    def active(when: float) -> bool:
        return any(begin <= when <= end for begin, end in runs)

    def span(when: float, containers: bool = False) -> bool:
        return any(a - 2 <= when <= b + 2 and (docker or not containers) for a, b, _, docker in parsed.spans)

    for (kind, key), item in [*live.items(), *((k, v) for k, v in recorded.items() if k not in live)]:
        made = item.get("created")
        name = key.split("\0")[-1]
        if not made or item.get("autoremove") or not (active(made) or span(made)):
            continue
        if kind == "container":
            paths = [item.get("workdir", ""), *item.get("mounts", [])]
            related = any(path and _under(path, parsed.cwds) for path in paths)
            if not related and not span(made, containers=True):
                continue
        elif item["repo"] not in home_repos:
            continue
        owner = owned.get((kind, name))
        origin = "created" if span(made, kind == "container") and not (owner and owner[2] != parsed.id) else "other"
        now = live.get((kind, key))
        add(kind, name, item.get("repo", ""), origin, now, recorded.get((kind, key)))

    # 4. Branches that are gone, known only from the switch to them.
    for repo in home_repos:
        for switch in snapshot["repos"][repo]["checkouts"]:
            name, when = switch["name"], switch["time"]
            if when and span(when) and ("branch", f"{repo}\0{name}") not in live and ("branch", name) not in owned:
                add("branch", name, repo, "created", None, recorded.get(("branch", f"{repo}\0{name}")), time=when)

    listed = sorted(entries.values(), key=lambda e: (e["kind"], e["name"]))

    def left(entry: dict) -> bool:
        return bool(entry["state"].get("running" if entry["kind"] == "container" else "exists"))

    return {
        "items": listed,
        "throwaway": throwaway,
        "checked": known,
        "docker": snapshot["containers"] is not None,
        "left_over": sum(1 for e in listed if e["origin"] == "created" and left(e)),
        "inherited_left": sum(1 for e in listed if e["origin"] == "inherited" and left(e)),
    }
