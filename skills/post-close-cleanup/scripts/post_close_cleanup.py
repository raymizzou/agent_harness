#!/usr/bin/env python3
"""Preview and apply local cleanup for a GitHub issue."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import subprocess
import sys
from urllib.parse import unquote

CACHE_NAMES = {".venv", ".pytest_cache", "__pycache__", ".ruff_cache", ".mypy_cache", "node_modules",
               ".code-review-graph", ".cache"}
COPY_NAME = re.compile(r"(?:accept.*|rerun.*|test-run-.+|build|dist)")
STATE_IDS = ("issue_number", "issue", "ticket_id", "task_id", "issue_url")
PATH_LISTS = ("worktree_root", "evidence_root", "protected_path", "launchd_dir")
STRING_KEYS = ("repo", "repo_root", "gh_bin", "host_label", "comment_footer")
ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError)
SEP = "，、；。！？"
CLOSE = ")]）》】」』〕］｝"
PROSE_TAIL = ".,;:!?：…" + SEP

def command(*argv, input=None):
    return subprocess.check_output(argv, text=True, input=input)

def filesystem_free(repo):
    if sys.platform == "darwin":
        try:
            return int(plistlib.loads(subprocess.check_output(
                ["diskutil", "info", "-plist", "/System/Volumes/Data"]))["APFSContainerFree"])
        except ERRORS:
            pass
    return shutil.disk_usage(repo).free

def writeback(args, result, marker):
    api = (args.gh_bin, "api")
    endpoint = f"repos/{args.repo}/issues/{result['issue']}/comments"
    pages = json.loads(command(*api, endpoint, "--paginate", "--slurp"))
    existing = next((c for page in pages for c in page if (c.get("body") or "").startswith(marker)), None)
    method = "POST"
    if existing:
        method, endpoint = "PATCH", f"repos/{args.repo}/issues/comments/{existing['id']}"
    lines = [marker, f"Local cleanup on {args.host_label} at {datetime.now(timezone.utc).isoformat()}",
             f"Reclaimed logical bytes: {result['reclaimed_logical_bytes']}",
             f"Container free delta: {result['container_free_delta']}"]
    items = [f"- Removed `{path}`" for path in result["freed"]]
    items.extend(f"- Retained `{item['path']}` ({item['reason']})" for item in result["retained"])
    footer = [args.comment_footer] if args.comment_footer else []
    budget = 60_000 - len("\n".join(lines + footer))
    if sum(len(item) + 1 for item in items) > budget:
        if (budget := budget - len(f"\n- ... ({len(items)} more items)")) < 0:
            raise ValueError("comment header and footer leave no room for the truncation notice")
        for count, item in enumerate(items):
            if (budget := budget - len(item) - 1) < 0:
                items = items[:count] + [f"- ... ({len(items) - count} more items)"]
                break
    body = "\n".join(lines + items + footer)
    return json.loads(command(*api, endpoint, "-X", method, "--input", "-", input=json.dumps({"body": body})))["html_url"]

def parse_args():
    parser = argparse.ArgumentParser()
    ticket = parser.add_subparsers(required=True).add_parser("ticket", allow_abbrev=False)
    ticket.add_argument("--issue", type=int, action="append", required=True)
    for name in (*PATH_LISTS, *STRING_KEYS):
        ticket.add_argument("--" + name.replace("_", "-"), action="append" if name in PATH_LISTS else "store")
    ticket.add_argument("--config", type=Path)
    for flag in ("--no-writeback", "--json"):
        ticket.add_argument(flag, action="store_true", default=None)
    mode = ticket.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    types = dict.fromkeys(PATH_LISTS, list) | dict.fromkeys(STRING_KEYS, str) | {"no_writeback": bool}
    try:
        config = json.loads(args.config.read_text()) if args.config else {}
        if not isinstance(config, dict):
            raise ValueError("config must be a JSON object")
        for key, value in config.items():
            if type(value) is not types.get(key) or (key in PATH_LISTS and any(type(p) is not str for p in value)):
                raise ValueError(f"unknown or mistyped config option: {key}")
            if getattr(args, key) is None:
                setattr(args, key, value)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    for key in PATH_LISTS:
        if (values := getattr(args, key)) is not None:
            setattr(args, key, [Path(os.path.abspath(p)) for p in values])
    args.gh_bin = args.gh_bin or "gh"
    args.host_label = socket.gethostname().split(".")[0] if args.host_label is None else args.host_label
    if min(args.issue) < 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+", args.host_label):
        parser.error("require positive issue numbers and a host label using letters, digits, _, . or -")
    if not args.repo or not args.repo_root:
        parser.error("--repo and --repo-root are required (or set them in --config)")
    return args

def ticket_numbers(name, shorthand=False):
    refs = re.findall(r"(?i)(?:issue|ticket|tk|gh|#)[-_]?([1-9]\d*)(?=$|[^0-9A-Za-z])", name)
    if shorthand:
        name = re.sub(r"(?i)(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])|(?<!\d)20\d{6}(?!\d)|(?<=.)\.[A-Za-z0-9_-]{6,10}$", "", name)
        refs += re.findall(r"(?:^|[-_./])(?:[A-Za-z]+[-_]?)?([1-9]\d*)(?=$|[-_./])", name)
    return set(map(int, refs))

def unquoted_paths(path):
    return (p for p in (path, path.rstrip(PROSE_TAIL), path.rstrip(PROSE_TAIL + CLOSE))
            if p.startswith("/") and not p.startswith("//") and p != "/")

def paths(value, embedded=True):
    value = [*value, *value.values()] if isinstance(value, dict) else value
    if isinstance(value, (list, tuple)):
        return {path for item in value for path in paths(item, embedded)}
    if not isinstance(value, str):
        return set()
    tokens = [value] if value.startswith("/") and not value.startswith("//") else []
    if embedded:
        scheme = r"[A-Za-z][A-Za-z0-9+.-]*://"
        boundary = rf"(?!(?<![\w+./?&=:-]){scheme})"
        url = rf"""{scheme}(?:(?![,;](?=\s|{scheme})){boundary}[^\s"'<>\x60{SEP}])+"""
        bare = rf"""(?<![\w/])/(?!/)(?:{boundary}[^\s"'<>|&\x60])*"""
        markdown = rf"""\]\(\s*((?:{scheme}|/(?!/))(?:\([^()\s"'\x60]*\)|[^()\s"'\x60])+?)\s*\)"""
        lexer = rf"""(["'\x60])((?:{scheme}|/(?!/))[^"'\x60\n]*)\1|{markdown}|({url})|({bare})"""
        for match in re.finditer(lexer, value):
            literal, uri, path = match[2] or match[3], match[4], match[5]
            if path:
                segments = (path, *re.split(f"[,;:：{SEP}]", path))
                tokens.extend(p for segment in segments for p in unquoted_paths(segment.lstrip("([（【《「『〔［｛")))
            elif literal and literal.startswith("/"):
                tokens.append(literal)
                if match[2] and value[:match.start()].endswith("PATH="):
                    tokens.extend(p for p in literal.split(":") if p.startswith("/"))
            elif local := re.match(r"(?i)file://(?:localhost)?(/(?!/)[^?#]*)", literal or uri):
                tokens.extend(map(unquote, (local[1],) if literal else unquoted_paths(local[1])))
    return {Path(os.path.normpath(token)) for token in tokens}

def children(path):
    return sorted(path.iterdir()) if not path.is_symlink() and path.is_dir() else []

def is_copy(path):
    return (path.is_symlink() or path.is_dir()) and (path.name in CACHE_NAMES or COPY_NAME.fullmatch(path.name))

def state_at(path):
    file = path / "STATE.json"
    if path.is_symlink() or file.is_symlink() or not file.is_file():
        return {}
    state = json.loads(file.read_text())
    if isinstance(state, dict):
        return state
    raise ValueError(f"invalid state in {file}")

def state_owners(state):
    refs = set()
    for key in STATE_IDS:
        value = str(state.get(key, ""))
        url_numbers = re.findall(r"/issues/([1-9]\d*)(?!\d)", value)
        refs.update(set(map(int, url_numbers)) if url_numbers else ticket_numbers(value, shorthand=True))
    return refs

def fail_walk(error):
    raise error

def evidence_reason(path, worktree, issue):
    for directory, dirs, files in os.walk(path, onerror=fail_walk):
        if ".git" in dirs + files and not (worktree and Path(directory) == path):
            return "contains_retained_children"
        if not worktree and (any(ticket_numbers(name) - {issue} for name in dirs + files)
                             or any(re.match(r"accept[1-9]\d*(?=$|[-_.])", name)
                                    and ticket_numbers(name, shorthand=True) - {issue} for name in dirs)):
            return "different_issue"
        if not worktree and any(name in {"STATE.json", "HANDOVER.md", "handoffs", "publication"}
                                or re.search(r"(?i)(?:\.(?:html?|sqlite.*|db|tar.*|zst|zip|sha256)|-wal|-shm)$", name)
                                for name in dirs + files):
            return "sole_or_fixed_evidence"

def logical_bytes(path):
    return sum((Path(folder) / name).lstat().st_size
               for folder, dirs, files in os.walk(path, onerror=fail_walk)
               for name in files + [name for name in dirs if (Path(folder) / name).is_symlink()])

def state_paths(state):
    return set().union(*(paths(state.get(key), False) for key in ("registered_paths", "worktree", "worktree_path")))

class Cleanup:
    def __init__(self, args):
        self.args = args
        self.repo = Path(args.repo_root).resolve()
        records = self.git(self.repo, "worktree", "list", "--porcelain", "-z").split("\0\0")
        self.worktrees = {Path(fields[0].removeprefix("worktree ")): fields[1:]
                          for item in records if (fields := item.strip("\0").split("\0")) and fields[0]}
        roots = set(args.worktree_root or []) | set(args.evidence_root or [])
        all_roots = roots | {root.resolve() for root in roots}
        self.top_anchors = {self.repo, next(iter(self.worktrees))} | {r for r in all_roots if all_roots.isdisjoint(r.parents)}
        self.anchors = all_roots | self.top_anchors
        launchd = [Path.home() / "Library/LaunchAgents"] if args.launchd_dir is None else args.launchd_dir
        self.active = self.references({path for directory in launchd for file in directory.glob("*.plist")
                                       for path in paths(plistlib.loads(file.read_bytes()))})
        self.scan_roots = {root for root in roots if not root.is_symlink() and root == root.resolve()}
        self.entries = {entry: [] if self.is_worktree(entry) else children(entry)
                        for root in self.scan_roots for entry in children(root)}
        self.worktree_parts = {path: [part for part in (path, *path.parents) if self.scan_roots.intersection(part.parents)]
                               for path in self.worktrees.keys() - self.anchors if path == path.resolve()}
        state_dirs = self.scan_roots | {p for entry, nested in self.entries.items() for p in (entry, *nested)}
        self.states = {p: state_at(p) for p in state_dirs.union(*self.worktree_parts.values())}
        self.pending = set()
        for entry, state in self.states.items():
            for key in ("pending_followup", "followup"):
                if followup := state.get(key):
                    self.pending.update(target for path in paths(followup) or {entry} | state_paths(state)
                                        for target in (path, path.resolve()))
        self.protected = {target for path in args.protected_path or [] for target in (path, path.resolve())}

    @staticmethod
    def git(path, *args):
        return command("git", "--no-optional-locks", "-C", path, *args)

    def references(self, raw):
        return {target for path in raw for target in (path, path.resolve())
                if target != Path("/") and not any(anchor.is_relative_to(target) for anchor in self.top_anchors)}

    def is_worktree(self, path):
        dotgit = path / ".git"
        return path in self.worktrees or (not path.is_symlink() and (dotgit.exists() or dotgit.is_symlink()))

    def guard(self, path, cited, foreign):
        if path.is_symlink() or path != path.resolve():
            return "symlink_path"
        if any(anchor.is_relative_to(path) for anchor in self.anchors):
            return "protected_path"
        for reason, references in (("active_or_service_referenced", self.active), ("protected_path", self.protected),
                                   ("pending_followup", self.pending), ("issue_referenced_evidence", cited),
                                   ("different_issue", foreign)):
            if any(path.is_relative_to(ref) or ref.is_relative_to(path) for ref in references):
                return reason

    def ignored(self, path):
        if path not in self.worktrees or not path.is_dir() or any(f.startswith("prunable") for f in self.worktrees[path]):
            return "unregistered_worktree", []
        if any(field.startswith("locked") for field in self.worktrees[path]):
            return "active_or_service_referenced", []
        if any(path in other.parents for other in self.worktrees):
            return "contains_retained_children", []
        changes = self.git(path, "status", "--porcelain", "--ignored=matching", "-z").strip("\0").split("\0")
        if any(change and not change.startswith("!! ") for change in changes):
            return "dirty_or_untracked_worktree", []
        ignored = [Path(change[3:]) for change in changes if change]
        if any(not CACHE_NAMES.intersection(item.parts) and item.name != ".coverage"
               and item.suffix != ".pyc" for item in ignored):
            return "protected_or_unknown_ignored_files", []
        refs = self.git(path, "for-each-ref", "--contains=HEAD", "--format=%(refname)", "refs/remotes/origin")
        if not set(refs.splitlines()) - {"refs/remotes/origin/HEAD"}:
            return "unmerged_unique_commits", []
        return None, ignored

    def check(self, path, cited, issue, foreign):
        if reason := self.guard(path, cited, foreign):
            return reason, []
        worktree = self.is_worktree(path)
        if not worktree and any(self.git(parent, "ls-files", "-z", "--", f":(literal){path.relative_to(parent)}")
                                for parent in path.parents if parent in self.worktrees and parent.is_dir()):
            return "protected_path", []
        reason, ignored = self.ignored(path) if worktree else (None, [])
        return reason or evidence_reason(path, worktree, issue), ignored

    def run(self, issue):
        args = self.args
        data = json.loads(command(args.gh_bin, "issue", "view", str(issue), "--repo", args.repo,
                                  "--json", "number,state,title,body,comments,url"))
        if type(data["number"]) is not int or data["number"] != issue:
            raise ValueError("issue number mismatch")
        marker = f"<!-- post-close-cleanup:host={args.host_label}:issue={issue} -->"
        bodies = (comment.get("body") or "" for comment in data["comments"])
        cited = self.references(paths([data.get("body") or "", *(body for body in bodies if not body.startswith(marker))]))
        kept, grouped, candidates = {}, {}, set()
        owners = {path: state_owners(state) for path, state in self.states.items()}
        registered_owners = {}
        for state_path, registered in ((p, state_paths(s)) for p, s in self.states.items() if s):
            nums = owners[state_path]
            for root in (p for p in (state_path, *state_path.parents) if p in self.scan_roots):
                if nums:
                    break
                nums = {num for part in state_path.relative_to(root).parts
                        for num in ticket_numbers(part, shorthand=True)} or ticket_numbers(root.name)
            for target in {p for path in registered for p in (path, path.resolve())}:
                registered_owners.setdefault(target, set()).update(nums)
        foreign = self.references({target for target, nums in registered_owners.items() if nums - {issue}})
        wrappers = {part for parts in self.worktree_parts.values() for part in parts[1:] if not self.is_worktree(part)}
        for path, parts in self.worktree_parts.items():
            branch = next((f[7:] for f in self.worktrees[path] if f.startswith("branch ")), "")
            nums = ticket_numbers(branch, shorthand=True).union(
                *(ticket_numbers(part.name, shorthand=True) | owners.get(part, set()) | registered_owners.get(part, set())
                  for part in parts or (path,)))
            if nums == {issue}:
                candidates.add(path)
            elif issue in nums:
                kept[path] = "different_issue"
        for entry in sorted(self.entries.keys() | wrappers, key=lambda p: (len(p.parts), p)):
            if entry in self.entries:
                nums = owners[entry] or ticket_numbers(entry.name, shorthand=True)
                if (nums | registered_owners.get(entry, set())) != {issue}:
                    continue
            elif entry.parent not in grouped or entry in kept:
                continue
            if entry.is_symlink() or self.is_worktree(entry):
                candidates.add(entry)
                continue
            nested = self.entries[entry] if entry in self.entries else children(entry)
            child_owners = {c: ticket_numbers(c.name, shorthand=(c.is_dir() or c.is_symlink())
                                              and not re.fullmatch(r"test-run-\d+", c.name))
                            | owners.get(c, set()) | registered_owners.get(c, set()) for c in nested}
            must_group = any(nums - {issue} or child in wrappers or child in self.worktrees
                             for child, nums in child_owners.items())
            if entry in candidates and not must_group and (not all(is_copy(c) and not c.is_symlink() for c in nested)
                                                            or self.check(entry, cited, issue, foreign)[0]):
                continue
            if entry in candidates and must_group and (reason := self.guard(entry, cited, foreign)):
                kept[entry] = reason
            grouped[entry] = nested
            for child, nums in child_owners.items():
                if nums - {issue}:
                    kept[child] = "different_issue"
                elif child not in wrappers and child not in self.worktrees:
                    if is_copy(child) or self.is_worktree(child):
                        candidates.add(child)
                    else:
                        kept[child] = ("sole_or_fixed_evidence" if child.name in {"publication", "handoffs"}
                                       else "contains_retained_children")
        candidates -= grouped.keys()
        checks = ((path, self.check(path, cited, issue, foreign)[0]) for path in sorted(candidates - kept.keys()))
        kept.update((path, reason) for path, reason in checks if reason)
        eligible = candidates - kept.keys()
        eligible = {path for path in eligible if eligible.isdisjoint(path.parents)}
        containers = set()
        for path in sorted(grouped, key=lambda p: (-len(p.parts), p)):
            if path not in kept and all(c in eligible or c in containers for c in grouped[path]) and path.is_dir() and not self.guard(path, cited, foreign):
                containers.add(path)
        kept.update(dict.fromkeys(grouped.keys() - containers - kept.keys(), "contains_retained_children"))
        freed, errors = [], []
        apply = args.apply and data["state"] == "CLOSED"
        if args.apply and not apply:
            kept = dict.fromkeys(kept.keys() | eligible | containers, "issue_not_closed")
            eligible, containers = set(), set()
        sizes = {path: logical_bytes(path) for path in eligible}
        planned = [str(path) for path in sorted(eligible | containers) if containers.isdisjoint(path.parents)]
        delta = None
        if apply:
            before = filesystem_free(self.repo)
            for path in sorted(eligible) + sorted(containers, key=lambda p: (-len(p.parts), p)):
                try:
                    reason, ignored = (self.guard(path, cited, foreign), []) if path in containers else self.check(path, cited, issue, foreign)
                    if reason:
                        raise ValueError(reason)
                    if path in containers:
                        path.rmdir()
                    elif path in self.worktrees:
                        for item in ignored:
                            target = path / item
                            if target.parent.resolve() != target.parent:
                                raise ValueError("ignored path traverses a symlink")
                            if target.is_symlink() or not target.is_dir():
                                target.unlink()
                            else:
                                shutil.rmtree(target)
                        self.git(self.repo, "worktree", "remove", path)
                    else:
                        shutil.rmtree(path)
                    freed.append(str(path))
                except ERRORS as exc:
                    errors.append({"path": str(path), "error": str(exc)})
            delta = filesystem_free(self.repo) - before
        result = {"issue": issue, "eligible": planned, "freed": freed,
                  "eligible_logical_bytes": sum(sizes.values()), "container_free_delta": delta,
                  "reclaimed_logical_bytes": sum(sizes.get(Path(path), 0) for path in freed),
                  "retained": [{"path": str(path), "reason": reason} for path, reason in sorted(kept.items())],
                  "errors": errors}
        if apply and not args.no_writeback:
            try:
                result["comment_url"] = writeback(args, result, marker)
            except ERRORS as exc:
                errors.append({"error": f"comment writeback: {exc}"})
        result["status"] = "partial" if errors else "ok"
        return result

def main():
    args = parse_args()
    try:
        cleanup = Cleanup(args)
        results = [cleanup.run(issue) for issue in dict.fromkeys(args.issue)]
    except ERRORS as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1
    print(json.dumps(results[0] if len(results) == 1 else results, indent=None if args.json else 2))
    return int(any(result["status"] == "partial" for result in results))

if __name__ == "__main__":
    raise SystemExit(main())
