"""The host helper's view of git branches, worktrees and Docker containers, and its record of them.

Reads only. git runs with hooks and the file system monitor switched off, so a repository's
configuration cannot make a status check run a program of its own. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
MAIN_REFS = ("refs/heads/main", "refs/remotes/origin/main", "refs/heads/master", "refs/remotes/origin/master")
CHECKOUT = re.compile(r"\t(?:checkout): moving from \S+ to (\S+)$")
REFLOG_TIME = re.compile(r"> (\d+) [+-]\d{4}(?:\t|$)")
MERGE_SUBJECT = re.compile(
    r"^Merge (?:branch '([^']+)'(?: into (?:main|master))?$|pull request #\d+ from [^/\s]+/(\S+))", re.MULTILINE
)
MERGE_LOG = re.compile(r"^\S+ (\S+) .*\tmerge (\S+): ")
HEX = re.compile(r"^[0-9a-f]{7,40}$")
RECORD_SECONDS = 15.0


def git(cwd: str, *args: str) -> str | None:
    try:
        done = subprocess.run(
            [*GIT, "-C", cwd, *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def repository(directory: str) -> tuple[str, Path] | None:
    """The main checkout and the shared .git folder behind a directory, worktrees included."""
    if not os.path.isdir(directory):
        return None
    out = git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not out or not out.strip():
        return None
    common = Path(out.strip())
    root = common.parent if common.name == ".git" else common
    return str(root), common


def reflog_lines(path: Path) -> list[str]:
    try:
        return path.read_text(errors="replace").splitlines()
    except OSError:
        return []


def line_time(line: str) -> float | None:
    match = REFLOG_TIME.search(line)
    return float(match.group(1)) if match else None


def created_time(log: Path) -> float | None:
    """When a ref came into being; None once git has expired the line that says so."""
    lines = reflog_lines(log)
    return line_time(lines[0]) if lines and lines[0].startswith("0" * 40) else None


class MainCheck:
    """Whether a commit's work is in main, remembered per commit and state of main."""

    def __init__(self) -> None:
        self._known: dict[tuple, bool | None] = {}

    def refs(self, root: str) -> list[tuple[str, str]]:
        out = git(root, "for-each-ref", "--format=%(refname) %(objectname)", *MAIN_REFS) or ""
        return [tuple(line.split(" ", 1)) for line in out.splitlines()]

    def __call__(self, root: str, commit: str, refs: list[tuple[str, str]]) -> bool | None:
        key = (root, commit, tuple(refs))
        if key not in self._known:
            self._known[key] = self._check(root, commit, refs)
        return self._known[key]

    def _check(self, root: str, commit: str, refs: list[tuple[str, str]]) -> bool | None:
        if not refs or git(root, "cat-file", "-e", f"{commit}^{{commit}}") is None:
            return None
        for ref, _ in refs:
            if git(root, "merge-base", "--is-ancestor", commit, ref) is not None:
                return True
            # Rebased or cherry-picked: every commit has an equal patch on main.
            picked = git(root, "cherry", ref, commit)
            if picked and all(line.startswith("-") for line in picked.splitlines()):
                return True
        return False


def branches(root: str, common: Path) -> list[dict]:
    out = git(root, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads") or ""
    found = []
    for line in out.splitlines():
        name, tip = line.rsplit(" ", 1)
        if name not in ("main", "master"):
            found.append({"name": name, "tip": tip, "created": created_time(common / "logs/refs/heads" / name)})
    return found


def worktrees(root: str, common: Path) -> list[dict]:
    out = git(root, "worktree", "list", "--porcelain") or ""
    admin = {}
    for folder in (common / "worktrees").glob("*"):
        try:
            admin[str(Path((folder / "gitdir").read_text().strip()).parent)] = folder
        except OSError:
            continue
    found = []
    # The first block is the main checkout itself.
    for block in out.strip().split("\n\n")[1:]:
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        path = fields.get("worktree", "")
        if not path or not os.path.isdir(path):
            continue
        folder = admin.get(path)
        lines = reflog_lines(folder / "logs/HEAD") if folder else []
        found.append(
            {
                "path": path,
                "branch": fields.get("branch", "").removeprefix("refs/heads/"),
                "tip": fields.get("HEAD", ""),
                "created": line_time(lines[0]) if lines else None,
            }
        )
    return found


def checkouts(common: Path) -> list[dict]:
    """Branch switches in the HEAD reflogs: the only trace of some branches that are gone."""
    found = []
    for log in [common / "logs/HEAD", *common.glob("worktrees/*/logs/HEAD")]:
        for line in reflog_lines(log):
            match = CHECKOUT.search(line)
            if match and not HEX.match(match.group(1)) and match.group(1) not in ("main", "master"):
                found.append({"name": match.group(1), "time": line_time(line)})
    return found


def merged_names(root: str, common: Path, refs: list[tuple[str, str]]) -> list[str]:
    """Branches that main's history or the HEAD reflog show were merged into it."""
    if not refs:
        return []
    subjects = git(root, "log", "--merges", "--format=%s", *[ref for ref, _ in refs]) or ""
    names = {first or second for first, second in MERGE_SUBJECT.findall(subjects)}
    on_main = set((git(root, "rev-list", *[ref for ref, _ in refs]) or "").split())
    for line in reflog_lines(common / "logs/HEAD"):
        match = MERGE_LOG.match(line)
        if match and match.group(1) in on_main:
            names.add(match.group(2))
    return sorted(names - {"main", "master"})


def docker(*args: str) -> str | None:
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def parse_container(data: dict) -> dict:
    labels = (data.get("Config") or {}).get("Labels") or {}
    created = data.get("Created") or ""
    try:
        # Docker writes nanoseconds, one digit group more than Python reads.
        when = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", created).replace("Z", "+00:00")).timestamp()
    except ValueError:
        when = None
    return {
        "name": str(data.get("Name", "")).lstrip("/"),
        "id": data.get("Id", ""),
        "state": (data.get("State") or {}).get("Status", ""),
        "created": when,
        "image": (data.get("Config") or {}).get("Image", ""),
        "project": labels.get("com.docker.compose.project", ""),
        "workdir": labels.get("com.docker.compose.project.working_dir", ""),
        "mounts": [m.get("Source", "") for m in data.get("Mounts") or [] if m.get("Type") == "bind"],
        "autoremove": bool((data.get("HostConfig") or {}).get("AutoRemove")),
    }


def containers() -> list[dict] | None:
    """Every container, or None when Docker does not answer."""
    ids = docker("ps", "-aq", "--no-trunc")
    if ids is None:
        return None
    if not ids.split():
        return []
    # A container removed between the two calls makes inspect fail: ask once more.
    out = docker("inspect", *ids.split()) or docker("inspect", *(docker("ps", "-aq", "--no-trunc") or "").split())
    return [parse_container(item) for item in json.loads(out)] if out else None


class Repositories:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.in_main = MainCheck()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        self.repos: list[str] = data.get("repos", [])
        self.history: dict[str, dict] = data.get("history", {})
        self.saved_repos = list(self.repos)

    def snapshot(self, directories: list[str], dirty: list[str], tips: list[str]) -> dict:
        """What exists now behind these directories, plus everything recorded earlier."""
        dirs, repos = {}, {}
        for directory in directories:
            found = repository(directory)
            if not found:
                continue
            root, common = found
            dirs[directory] = root
            if root in repos:
                continue
            refs = self.in_main.refs(root)
            repos[root] = {
                "branches": branches(root, common),
                "worktrees": worktrees(root, common),
                "checkouts": checkouts(common),
                "merged": merged_names(root, common, refs),
                "tips": {tip: self.in_main(root, tip, refs) for tip in tips},
            }
            for item in [*repos[root]["branches"], *repos[root]["worktrees"]]:
                item["in_main"] = self.in_main(root, item["tip"], refs)
                if "path" in item and item["path"] in dirty:
                    status = git(item["path"], "status", "--porcelain")
                    item["dirty"] = None if status is None else bool(status.strip())
        found = containers()
        with self.lock:
            fresh = [root for root in repos if root not in self.repos]
            self.repos += fresh
        if fresh:
            self.record()
        with self.lock:
            history = [dict(entry) for entry in self.history.values()]
        for entry in history:
            if entry["kind"] != "container" and entry.get("repo") in repos and entry.get("tip"):
                entry["in_main"] = self.in_main(entry["repo"], entry["tip"], self.in_main.refs(entry["repo"]))
        return {"dirs": dirs, "repos": repos, "containers": found, "history": history}

    def record(self) -> None:
        """Note what exists now, so that it is still known after it is deleted."""
        now: dict[str, dict] = {}
        with self.lock:
            roots = list(self.repos)
        for root in roots:
            found = repository(root)
            if not found:
                continue
            for item in branches(*found):
                now[f"branch|{root}|{item['name']}"] = {"kind": "branch", "repo": root, **item}
            for item in worktrees(*found):
                now[f"worktree|{root}|{item['path']}"] = {"kind": "worktree", "repo": root, **item}
        for item in containers() or []:
            now[f"container||{item['name']}|{item['id'][:12]}"] = {"kind": "container", **item}
        with self.lock:
            changed = False
            for key, entry in now.items():
                old = self.history.get(key, {})
                entry.pop("state", None)
                merged = {**entry, "created": entry.get("created") or old.get("created") or None}
                if not old:
                    merged["first_seen"] = time.time()
                else:
                    merged["first_seen"] = old.get("first_seen")
                if merged != old:
                    self.history[key] = merged
                    changed = True
            if changed or self.repos != self.saved_repos:
                self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"repos": self.repos, "history": self.history}, ensure_ascii=False))
        os.replace(temporary, self.path)
        self.saved_repos = list(self.repos)

    def watch(self, log) -> None:
        while True:
            try:
                self.record()
            except Exception as exc:  # keep recording whatever one round runs into
                log(f"cannot record branches and containers: {exc}")
            time.sleep(RECORD_SECONDS)
