#!/usr/bin/env python3
"""Preview and apply scoped cleanup of closed tickets or inactive sessions."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time


class CleanupError(Exception):
    pass


class UsageError(CleanupError):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv:
            raise UsageError(message)
        super().error(message)


def run(*args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, **kwargs)


def checked(*args):
    result = run(*args)
    if result.returncode:
        raise CleanupError(result.stderr.strip() or f"{args[0]} exited {result.returncode}")
    return result.stdout


def normalized(path):
    return Path(os.path.abspath(Path(path).expanduser()))


def contains(parent, path):
    return path.is_relative_to(parent)


def intersects(left, right):
    return contains(left, right) or contains(right, left)


def ancestors(path):
    return (path, *path.parents)


def symlinked(path):
    return any(part.is_symlink() for part in ancestors(path))


def items(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from items(item)
    elif isinstance(value, list):
        for item in value:
            yield from items(item)
    else:
        yield value


def objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_bytes(path, encoded.encode())


@contextmanager
def ledger_lock(directory, name, apply):
    if not apply:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f".{name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def retained(reason):
    return {"status": "retained", "reason": reason}


def repo_identity(args):
    root = args.repo_root
    if root is None:
        common = Path(checked("git", "rev-parse", "--git-common-dir").strip()).resolve()
        root = (common.parent if common.name == ".git" else
                checked("git", "rev-parse", "--show-toplevel").strip())
    root = Path(root).expanduser().resolve()
    top = Path(checked("git", "-C", root, "rev-parse", "--show-toplevel").strip()).resolve()
    repo = args.repo
    if repo is None:
        remote = checked("git", "-C", top, "remote", "get-url", "origin").strip()
        match = re.fullmatch(r"(?:https?://(?:[^/@]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)([^/]+/[^/]+)", remote)
        if not match:
            raise CleanupError("cannot infer GitHub repository from origin")
        repo = match[1].removesuffix(".git")
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or any(part in {".", ".."} for part in repo.split("/"))):
        raise CleanupError("repository must be owner/name")
    return top, repo


def state_home():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def ticket_numbers(name, *, shorthand=False):
    numbers = {int(match[1]) for match in re.finditer(
        r"(?:(?<![A-Za-z0-9])issue[-_]?|#)([1-9]\d*)(?!\d)", name, re.IGNORECASE,
    )}
    if shorthand:
        numbers.update(int(match[1]) for match in re.finditer(
            r"(?:^|/)[A-Za-z]+([1-9]\d*)(?=[-_./]|$)", name,
        ))
    return numbers


def walk(root, *, include_git=False):
    stack = [root]
    while stack:
        path = stack.pop()
        yield path
        if not path.is_symlink() and path.is_dir() and (include_git or path.name != ".git"):
            stack.extend(reversed(sorted(path.iterdir())))


def worktree_list(root):
    fields = checked("git", "-C", root, "worktree", "list", "--porcelain", "-z").split("\0")
    result = {}
    for field in fields:
        if field.startswith("worktree "):
            path = normalized(field.removeprefix("worktree "))
            result[path] = {}
        elif field:
            key, _, value = field.partition(" ")
            result[path][key] = value
    return result


def record_files(roots):
    for root in roots:
        for path in walk(root):
            if path.is_symlink() or not path.is_file():
                continue
            if path.name in {"STATE.json", "HANDOVER.md"} or (
                "handoffs" in path.parts and path.suffix == ".md"
            ):
                yield path


def recorded_paths(state):
    for record in objects(state):
        for key in ("registered_paths", "worktree", "worktree_path"):
            for value in items(record.get(key)):
                if isinstance(value, str) and Path(value).expanduser().is_absolute():
                    yield normalized(value)


def references(text):
    for match in re.finditer(r"""(?:file://)?(/[^\n\r`<>"]+?)(?=[`<>"\n\r]|$)""", text):
        value = match[1].strip()
        if value:
            yield normalized(value)
    for match in re.finditer(r"""(?<![\w/])(/[^\s`<>"'()\[\],]+)""", text):
        yield normalized(match[1].rstrip(".:"))


def launchd_paths(value):
    try:
        lexer = shlex.shlex(value, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = value.split()
    for token in [value, *tokens]:
        if Path(token).expanduser().is_absolute():
            yield normalized(token)
        for match in re.finditer(r"(?:^|[:=])(/[^:]+)", token):
            yield normalized(match[1])


def active_references(args):
    for directory in args.launchd_dir:
        for path in sorted(normalized(directory).glob("*.plist")):
            try:
                data = plistlib.loads(path.read_bytes())
            except (OSError, plistlib.InvalidFileException, ValueError) as error:
                raise CleanupError(f"unverifiable launchd references in {path}") from error
            for key in ("WorkingDirectory", "ProgramArguments", "Program",
                        "StandardOutPath", "StandardErrorPath", "EnvironmentVariables"):
                for value in items(data.get(key)):
                    if isinstance(value, str):
                        yield from launchd_paths(value)
    hc = shutil.which("hc")
    if hc:
        for record in objects(json.loads(checked(hc, "ls", "--json"))):
            cwd = record.get("cwd")
            if isinstance(cwd, str) and cwd.startswith("/") and record.get("state") not in {"done", "exited", "finished"}:
                yield normalized(cwd)


def in_use(path, recursive=True):
    if not path.exists():
        return False
    lsof = shutil.which("lsof")
    if not lsof:
        return True
    args = ["-t", "+D", path] if recursive and path.is_dir() else ["-t", "--", path]
    result = run(lsof, *args)
    return result.returncode != 1 or bool(result.stdout or result.stderr)


def issue_data(args, repo, issue):
    if args.issue_fixtures:
        data = read_json(Path(args.issue_fixtures) / f"{issue}.json")
    else:
        data = json.loads(checked(args.gh_bin, "issue", "view", str(issue), "--repo",
                                  repo, "--json", "number,state,title,body,comments,url"))
    if data.get("number") != issue:
        raise CleanupError("issue response identifies a different issue")
    return data


def issue_comments(data):
    for comment in data.get("comments") or []:
        body = comment.get("body") or ""
        if not body.lstrip().startswith("<!-- post-close-cleanup:host="):
            yield body


def issue_text(data):
    return "\n".join([data.get("body") or "", *issue_comments(data)])


def api_comments(output):
    decoder = json.JSONDecoder()
    while output.strip():
        page, end = decoder.raw_decode(output.lstrip())
        output = output.lstrip()[end:]
        if not isinstance(page, list):
            raise CleanupError("unexpected issue comments response")
        yield from page


def issue_writeback(args, report, old):
    issue, repo, host = report["issue"], report["repo"], report["host"]
    marker = f"<!-- post-close-cleanup:host={host}:issue={issue} -->"
    endpoint = f"repos/{repo}/issues/{issue}/comments"
    sections = [
        marker,
        f"Post-close cleanup for {repo} #{issue} on {host}",
        f"Reclaimed logical bytes: {report['total_reclaimed_logical_bytes']}",
        f"Deduplicated retained bytes: {report['total_deduped_logical_bytes']}",
        f"Measured container free-space delta: {report['total_container_free_delta_bytes']} bytes",
        "Cleaned paths",
    ]
    for path, result in sorted(report["paths"].items()):
        if result["status"] in {"freed", "already_freed"}:
            sections.append(f"- {path}")
    sections.append("Retained paths")
    for path, result in sorted(report["paths"].items()):
        if result["status"] in {"retained", "failed"}:
            sections.append(f"- {path} ({result['reason']})")
    if args.comment_footer:
        sections.extend(["", args.comment_footer])
    signature = hashlib.sha256("\n".join(sections).encode()).hexdigest()
    timestamp = (old.get("writeback_timestamp") if old.get("writeback_signature") == signature
                 else None) or report["timestamp"]
    sections.insert(2, f"Timestamp: {timestamp}")
    body = "\n".join(sections)
    report.update(writeback_signature=signature, writeback_timestamp=timestamp)

    comments = list(api_comments(checked(args.gh_bin, "api", endpoint, "--paginate")))
    existing = [comment for comment in comments if (comment.get("body") or "").splitlines()[:1] == [marker]]
    if len(existing) > 1:
        raise CleanupError("multiple issue comments use this cleanup marker")
    if existing:
        comment = existing[0]
        comment_endpoint = f"repos/{repo}/issues/comments/{int(comment['id'])}"
        if comment.get("body") != body:
            checked(args.gh_bin, "api", "--method", "PATCH", comment_endpoint, "-f", f"body={body}")
    else:
        posted = json.loads(checked(args.gh_bin, "api", "--method", "POST", endpoint, "-f", f"body={body}"))
        comment_endpoint = f"repos/{repo}/issues/comments/{int(posted['id'])}"
    readback = json.loads(checked(args.gh_bin, "api", comment_endpoint))
    if readback.get("body") != body or not readback.get("html_url"):
        raise CleanupError("issue comment readback does not match the cleanup report")
    return readback["html_url"]


ACCEPTANCE_PREFIX = r"(?:acceptance(?: criteria)?|criterion|验收|驗收)"
VERDICT = re.compile(
    r"^(?P<label>.*?)(?<!\w)(?P<outcome>PASS|FAIL|USER_ACCEPTED|N/A)(?=$|[\s.|,，。:：()（）`—–\-])",
    re.IGNORECASE,
)
VERDICT_TOKEN = re.compile(
    r"(?<!\w)(?P<outcome>PASS|FAIL|USER_ACCEPTED|N/A)(?=$|[\s.|,，。:：()（）`—–\-])",
    re.IGNORECASE,
)
WHOLE_ACCEPTANCE = re.compile(
    r"(?:验收(?:标准|條件|条件|项目|項目|项|項)?(?:已)?全部(?:通过|通過)"
    r"|驗收(?:標準|條件|項目|項)?(?:已)?全部(?:通过|通過)"
    r"|all acceptance(?: criteria)? (?:have )?passed"
    r"|acceptance(?: criteria)? (?:have )?all passed)",
    re.IGNORECASE,
)


def criterion_label(value):
    value = re.sub(r"^(?:[-+*] |[0-9]+[.)] )", "", value.strip())
    return " ".join(value.strip(" \t*_:：=`|.。").casefold().split())


POSITIVE_VERDICTS = {"PASS", "USER_ACCEPTED", "N/A"}


def disposition(verdict, item):
    outcome = verdict["outcome"].upper()
    if outcome == "N/A" and not re.search(r"\w", item[verdict.end():]):
        return "UNJUSTIFIED_N/A"
    return outcome


def positive_summary(line):
    line = line.strip().strip(" >*_`").rstrip(".。!！")
    prefix = re.match(rf"^{ACCEPTANCE_PREFIX}\s*[:：]\s*", line, flags=re.IGNORECASE)
    text = line[prefix.end():] if prefix else line
    return bool(WHOLE_ACCEPTANCE.fullmatch(text) or prefix and text.upper() in {"PASS", "USER_ACCEPTED"})


def table_cells(line):
    if "|" not in line:
        return []
    return [part.strip() for part in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


ACCEPTANCE_HEADING = re.compile(
    r"(?:post[- ]?delivery\s+)?(?:issue\s+)?"
    r"(?:acceptance(?:\s+(?:criteria|criterion|results?|records?|checklists?|summary|table))?"
    r"|criteria|criterion|ac-\d+"
    r"|验收(?:条件|标准|结果|记录|清单|汇总|结论|表|项)?"
    r"|驗收(?:條件|標準|結果|記錄|清單|匯總|結論|表|項)?)",
    re.IGNORECASE,
)
PRE_ACCEPTANCE_RE = re.compile(r"验收前|驗收前|\b(?:pre[- ]?acceptance|before\s+acceptance)\b", re.IGNORECASE)
ACCEPTANCE_ROW_LABEL = re.compile(rf"(?:{ACCEPTANCE_PREFIX}|ac-\d+)(?=$|[\s:：])", re.IGNORECASE)
CHECKBOX_VERDICT = re.compile(
    r"(?P<separator>^|->\s*|[—–:：|=→]\s*|\s+-\s+|\s+)"
    r"(?P<outcome>PASS|FAIL|USER_ACCEPTED|N/A)(?!\w)",
    re.IGNORECASE,
)
DELIMITED_VERDICT = re.compile(
    r"(?:->|[—–:：=→]|\s+-\s+)\s*"
    r"(?P<outcome>PASS|FAIL|USER_ACCEPTED|N/A)(?=$|[\s.|,，。:：()（）`—–\-])",
    re.IGNORECASE,
)
ENGLISH_EXPECTED = (
    r"(?:^|[,，;；:：()（）—–\-])\s*expected(?:\s+(?:result|status|outcome|output|value))?"
    r"|(?<!\bas)(?<!\bis)(?<!\bwas)(?<!\bare)(?<!\bwere)(?<!\bbe)(?<!\bbeen)"
    r"(?<!\bnot)(?<!\bthan)(?<!\blike)(?<!\bwhen)(?<!\bif)"
    r"\s+expected(?:\s+(?:result|status|outcome|output|value))?"
)
EXPECTED_TAG = re.compile(
    r"(?:(?:^|[\s,，;；:：()（）—–\-])+(?:期望|预期|預期)"
    rf"(?:\s*(?:结果|結果|状态|狀態|输出|輸出|值))?|{ENGLISH_EXPECTED})\s*$",
    re.IGNORECASE,
)
ACTUAL_SUFFIX = re.compile(
    r"(?:^|[\s,，;；:：—–\-])+(?:实际|實際|actual)"
    r"(?:\s*(?:结果|結果|状态|狀態|输出|輸出|值|result|status|outcome|output|value))?"
    r"\s*(?:->|[—–:：=|→]|-\s)?\s*$",
    re.IGNORECASE,
)
EXPECTED_SUFFIX = re.compile(
    r"(?:(?:^|[\s,，;；:：—–\-])+(?:期望|预期|預期)"
    rf"(?:\s*(?:结果|結果|状态|狀態|输出|輸出|值))?|{ENGLISH_EXPECTED})"
    r"\s*(?:->|[—–:：=|→]|-\s|\s)+\s*(?:PASS|FAIL|USER_ACCEPTED|N/A)\s*$",
    re.IGNORECASE,
)
FORMATTED_VERDICT = re.compile(
    r"^([`*_]+)\s*(PASS|FAIL|USER_ACCEPTED|N/A)\s*([`*_]+)", re.IGNORECASE,
)


def acceptance_heading(value):
    label = criterion_label(value.rstrip("# "))
    return bool(not PRE_ACCEPTANCE_RE.search(label) and ACCEPTANCE_HEADING.fullmatch(label))


def body_acceptance_heading(value):
    label = criterion_label(value.rstrip("# "))
    return not PRE_ACCEPTANCE_RE.search(label) and bool(
        ACCEPTANCE_HEADING.fullmatch(label) or re.search(r"验收|驗收|\bacceptance\b", label, re.IGNORECASE)
    )


def push_acceptance_heading(headings, level, title):
    while headings and headings[-1][0] >= level:
        headings.pop()
    headings.append((level, acceptance_heading(title), bool(PRE_ACCEPTANCE_RE.search(title))))


def parenthetical_positions(text):
    depths = []
    parenthetical_ends = {}
    depth = 0
    for index, char in enumerate(text):
        depths.append(depth)
        if char in "(（":
            if depth == 0:
                opening = index
            depth += 1
        elif char in ")）" and depth:
            depth -= 1
            if depth == 0:
                parenthetical_ends[opening] = index + 1
    return depths, parenthetical_ends


def clean_verdict_label(raw_label):
    while suffix := ACTUAL_SUFFIX.search(raw_label) or EXPECTED_SUFFIX.search(raw_label):
        raw_label = raw_label[:suffix.start()]
    return raw_label


def plain_verdict_label(raw_label):
    label = criterion_label(raw_label)
    prefix = re.match(rf"{ACCEPTANCE_PREFIX}(?=$|[\s:：])", label, re.IGNORECASE)
    if prefix:
        label = criterion_label(label[prefix.end():])
    return label, prefix


def filter_expected_verdicts(text, verdicts, depths, trailing, alias_index=None):
    classified = []
    has_explicit_actual = trailing is not None
    seen_non_expected = False
    for verdict in verdicts:
        start = verdict.start("outcome")
        if depths[start]:
            continue
        prefix = text[:start]
        has_explicit_actual = has_explicit_actual or ACTUAL_SUFFIX.search(prefix) is not None
        before = re.sub(r"(?:->|[—–:：=|→]|-\s|\s)+$", "", prefix)
        expected = EXPECTED_TAG.search(before)
        if expected and alias_index is not None:
            label, _ = plain_verdict_label(clean_verdict_label(before))
            if label in alias_index:
                expected = None
        if expected is None:
            seen_non_expected = True
            classified.append((verdict, False))
            continue
        if before[expected.start():].lstrip().startswith(tuple(",，;；:：()（）—–-")):
            continue
        name = before[:expected.start()]
        label = criterion_label(name) if alias_index is None else plain_verdict_label(name)[0]
        if label and not seen_non_expected:
            classified.append((verdict, True))
    return [verdict for verdict, soft_expected in classified if not soft_expected or not has_explicit_actual]


def trailing_parenthetical_verdict(text, parenthetical_ends):
    end = len(text.rstrip().rstrip(".。!！;；").rstrip())
    for opening, closing in parenthetical_ends.items():
        if closing == end:
            clause = text[opening + 1:closing - 1].strip()
            if verdict := re.match(
                r"(?:result|status|outcome|验收|驗收|结果|結果|状态|狀態|结论|結論)\s*[:：=]\s*"
                r"(?P<outcome>PASS|FAIL|USER_ACCEPTED|N/A)(?!\w)", clause, re.IGNORECASE,
            ):
                return opening, text[:opening].strip(), disposition(verdict, clause), verdict, clause
    return None


def checked_verdict(title):
    punctuation = ".。!！;；"
    note_delimiters = ("(", "（", ":", "：", "-", "—", "–", ",", "，", ";", "；")
    depths, parenthetical_ends = parenthetical_positions(title)
    trailing = trailing_parenthetical_verdict(title, parenthetical_ends)
    whitespace_pass = None
    verdicts = filter_expected_verdicts(title, CHECKBOX_VERDICT.finditer(title), depths, trailing)

    for verdict in reversed(verdicts):
        raw_label = title[:verdict.start()]
        if (trailing is not None and trailing[2] not in POSITIVE_VERDICTS
                and disposition(verdict, title) in POSITIVE_VERDICTS):
            continue
        remainder = title[verdict.end():]
        note = remainder.strip()
        note_start = len(title) - len(remainder.lstrip())
        trailing_note = trailing is not None and note_start == trailing[0]
        terminal = not note.rstrip(punctuation).strip()
        outcome = verdict["outcome"].upper()
        if verdict["separator"].isspace():
            closing = parenthetical_ends.get(note_start)
            parenthetical = (not trailing_note and closing is not None
                             and not title[closing:].strip().rstrip(punctuation).strip())
            punctuated = note.startswith((":", "：", "—", "–", ";", "；")) or remainder.startswith(" - ")
            if outcome == "PASS":
                if whitespace_pass is None and (parenthetical or punctuated):
                    whitespace_pass = (clean_verdict_label(raw_label).strip(), outcome)
                continue
            valid = outcome in {"FAIL", "N/A", "USER_ACCEPTED"} and (parenthetical or punctuated or terminal)
        else:
            valid = terminal or note.startswith(note_delimiters) or remainder[:1].isspace()
        if valid:
            return clean_verdict_label(raw_label).strip(), disposition(verdict, title)
    if whitespace_pass is not None:
        return whitespace_pass
    return trailing[1:3] if trailing is not None else (title, "PASS")


def table_disposition(cell, notes):
    while outer := re.fullmatch(r"([`*_]+)(.+?)\1", cell):
        cell = outer[2].strip()
    formatted = FORMATTED_VERDICT.match(cell)
    if formatted and formatted[1] == formatted[3][::-1]:
        cell = formatted[2] + cell[formatted.end():]
    verdict = VERDICT.match(cell)
    if verdict and not verdict["label"]:
        return disposition(verdict, " ".join([cell, *notes]))
    return None


def acceptance_items(section, *, tables_only=False):
    """Yield each criterion, its inline outcome and any explicit table scope."""
    headings = []
    lines = list(re.finditer(r"(?m)^.*$", section))
    index = 0
    while index < len(lines):
        line = lines[index]
        heading = re.match(r"^ {0,3}(#{1,6}) +(.+)$", line[0])
        if heading:
            push_acceptance_heading(headings, len(heading[1]), heading[2])
        pre_acceptance = any(pre for _, _, pre in headings)
        bullet = re.match(r" *(?:[-*+] |([0-9]+)[.)] )(.+)$", line[0])
        if bullet and not tables_only and not pre_acceptance:
            value = bullet[2].strip()
            checkbox = re.match(r"\[([ xX])\]\s*", value)
            title = value[checkbox.end():] if checkbox else value
            outcome = None
            if checkbox:
                if checkbox[1] == " ":
                    outcome = "UNCHECKED"
                else:
                    title, outcome = checked_verdict(title)
            aliases = {criterion_label(title)} - {""}
            if bullet[1]:
                aliases.add(bullet[1])
            yield line.start(), line.end(), None, aliases, outcome, False, False, False
        elif index + 1 < len(lines):
            headers = [criterion_label(cell) for cell in table_cells(line[0])]
            separator = table_cells(lines[index + 1][0])
            if headers and len(headers) == len(separator) and all(
                re.fullmatch(r":?-{3,}:?", cell) for cell in separator
            ):
                id_columns = [i for i, header in enumerate(headers) if header in {
                    "id", "#", "number", "编号", "編號", "序号", "序號",
                }]
                title_columns = [i for i, header in enumerate(headers) if header in {
                    "name", "title", "criterion", "criteria", "acceptance", "acceptance criterion",
                    "名称", "名稱", "验收", "驗收", "验收项", "驗收項", "验收标准", "驗收標準",
                }]
                if not id_columns and not title_columns:
                    title_columns = [0]
                result_columns = [i for i, header in enumerate(headers) if header in {
                    "result", "status", "outcome", "结果", "結果", "状态", "狀態", "结论", "結論",
                }]
                reason_columns = [i for i, header in enumerate(headers) if header in {
                    "reason", "basis", "justification", "note", "notes",
                    "理由", "原因", "备注", "備註", "说明", "說明",
                }]
                labeled_table = not pre_acceptance and (
                    any(labeled for _, labeled, _ in headings)
                    or any(acceptance_heading(header) for header in headers)
                )
                index += 2
                while index < len(lines) and (cells := table_cells(lines[index][0])):
                    row = lines[index]
                    explicit_id = next((label for i in id_columns if i < len(cells)
                                        and (label := criterion_label(cells[i]))), None)
                    aliases = {criterion_label(cells[i]) for i in title_columns if i < len(cells)} - {""}
                    outcome = None
                    notes = [cells[i] for i in reason_columns if i < len(cells)]
                    for column in result_columns:
                        if column < len(cells) and (outcome := table_disposition(cells[column], notes)):
                            break
                    labeled = not pre_acceptance and (
                        labeled_table or any(ACCEPTANCE_ROW_LABEL.match(alias)
                                             for alias in aliases | {explicit_id or ""})
                    )
                    yield row.start(), row.end(), explicit_id, aliases, outcome, labeled, bool(result_columns), pre_acceptance
                    index += 1
                continue
        index += 1


def acceptance_lines(documents):
    offset = 0
    for document in documents:
        headings = []
        for raw_line in document.splitlines(keepends=True):
            start = offset
            offset += len(raw_line)
            heading = re.match(r"^ {0,3}(#{1,6}) +(.+)$", raw_line.rstrip("\r\n"))
            if heading:
                push_acceptance_heading(headings, len(heading[1]), heading[2])
            if not any(pre for _, _, pre in headings):
                yield start, raw_line
        offset += 1


def accepted(data, states):
    if any(state.get("acceptance_status") in {"complete", "accepted", "user_accepted", "abandoned"}
           and any(state.get(key) for key in ("acceptance_reference", "acceptance_ref", "acceptance_owner", "owner"))
           for state in states):
        return True
    body = data.get("body") or ""
    headings = list(re.finditer(r"(?m)^ *(#{1,6}) +(.+)$", body))
    slot_verdict = {}
    slot_explicit_id = {}
    id_index = {}
    alias_index = {}
    ambiguous_slots = set()

    def register_slot(key, explicit_id, aliases):
        slot_verdict.setdefault(key, "PENDING")
        slot_explicit_id[key] = explicit_id
        if explicit_id is not None:
            id_index.setdefault(explicit_id, set()).add(key)
            alias_index.setdefault(explicit_id, set()).add(key)
        for alias in aliases:
            alias_index.setdefault(alias, set()).add(key)

    def record_outcome(key, outcome):
        if outcome is not None:
            slot_verdict[key] = outcome
            ambiguous_slots.discard(key)

    inline_by_start = {}
    last_criterion = 0
    unstructured = False
    body_scope = []
    for index, heading in enumerate(headings):
        push_acceptance_heading(body_scope, len(heading[1]), heading[2])
        if not body_acceptance_heading(heading[2]) or any(pre for _, _, pre in body_scope):
            continue
        end = next((other.start() for other in headings[index + 1:]
                    if len(other[1]) <= len(heading[1])), len(body))
        start = heading.end()
        section = body[start:end]
        entries = [item for item in acceptance_items(section) if not item[-1]]
        if not entries and section.strip():
            unstructured = True
            for line in re.finditer(r"(?m)^.+$", section):
                if line[0].strip() and not positive_summary(line[0]):
                    last_criterion = max(last_criterion, start + line.end())
        for item_start, item_end, explicit_id, aliases, outcome, _, _, _ in entries:
            if outcome == "UNCHECKED":
                return False
            key = start + item_start
            register_slot(key, explicit_id, aliases)
            inline_by_start[key] = outcome
            last_criterion = max(last_criterion, start + item_end)

    def record_table(rows):
        pre_existing = set(slot_verdict)
        labeled_ids = {explicit_id for _, explicit_id, _, _, labeled, _ in rows
                       if explicit_id is not None and labeled}
        seen_in_table = set()
        table_ambiguous = set()
        table_outcomes = {}

        def matching_aliases(aliases):
            return set().union(*(alias_index.get(alias, ()) for alias in aliases))

        def row_order(row):
            idless = row[1] is None
            return idless, idless and len(matching_aliases(row[2]) & pre_existing) > 1

        for start, explicit_id, aliases, outcome, labeled, has_results in sorted(rows, key=row_order):
            if explicit_id is not None:
                matches = id_index.get(explicit_id, set())
                if not matches:
                    matches = {slot for slot in alias_index.get(explicit_id, ())
                               if slot_explicit_id[slot] is None}
                new_key = f"id:{explicit_id}"
                can_create = labeled or explicit_id in labeled_ids
            else:
                raw_matches = matching_aliases(aliases)
                pre_matches = raw_matches & pre_existing
                matches = pre_matches if len(pre_matches) > 1 else raw_matches - seen_in_table
                new_key = f"row:{start}"
                can_create = (labeled or bool(raw_matches & seen_in_table)) and (bool(aliases) or outcome is not None)
            if has_results and outcome is None:
                outcome = "PENDING"
            if len(matches) == 1:
                key = next(iter(matches))
            elif matches:
                if outcome not in POSITIVE_VERDICTS and (outcome is not None or labeled):
                    table_ambiguous.update(matches)
                continue
            elif can_create:
                key = new_key
            else:
                continue
            if explicit_id is not None or key not in slot_verdict:
                register_slot(key, explicit_id, aliases)
            seen_in_table.add(key)
            if outcome is not None:
                table_outcomes.setdefault(key, []).append(outcome)
        for key, outcomes in table_outcomes.items():
            combined = next((result for result in ("FAIL", "UNJUSTIFIED_N/A", "PENDING") if result in outcomes),
                            outcomes[-1])
            record_outcome(key, combined)
        ambiguous_slots.update(table_ambiguous)

    summary = None

    def apply_positive_summary(outcome):
        nonlocal summary
        summary = outcome
        for key in inline_by_start:
            if slot_verdict[key] == "PENDING":
                slot_verdict[key] = outcome

    comments = list(issue_comments(data))
    comment_tables = {}
    continuation_rows = set()
    offset = len(body) + 1
    for comment in comments:
        next_row_start = None
        for start, end, explicit_id, aliases, outcome, labeled, has_results, pre in acceptance_items(
            comment, tables_only=True,
        ):
            if pre:
                next_row_start = None
                continue
            row_start = offset + start
            if start != next_row_start:
                rows = []
                comment_tables[row_start] = rows
            else:
                continuation_rows.add(row_start)
            rows.append((row_start, explicit_id, aliases, outcome, labeled, has_results))
            next_row_start = end + 1
        offset += len(comment) + 1

    for start, raw_line in acceptance_lines([body, *comments]):
        if start in continuation_rows:
            continue
        if start in comment_tables:
            record_table(comment_tables[start])
            continue
        if start in inline_by_start:
            record_outcome(start, inline_by_start[start])
            continue
        after_criteria = start >= last_criterion
        line = raw_line.strip().strip(" >*_`")
        if positive_summary(line):
            if after_criteria:
                apply_positive_summary("PASS")
            continue
        if re.search(r"(?:验收|驗收).*(?:尚未|没有|沒有|未|不)\s*全部(?:通过|通過)"
                     r"|(?:not all acceptance|acceptance(?: criteria)?[^.]*\bnot\b)[^.]*\bpassed\b",
                     line, re.IGNORECASE):
            summary = "FAIL"
            continue
        depths, parenthetical_ends = parenthetical_positions(line)
        trailing = trailing_parenthetical_verdict(line, parenthetical_ends)
        tokens = filter_expected_verdicts(line, VERDICT_TOKEN.finditer(line), depths, trailing, alias_index)
        if not tokens and trailing is None:
            continue
        first = tokens[0] if tokens else None
        first_prefix = line[:first.start()] if first is not None else ""
        candidates = []
        if first is not None:
            candidates.append((clean_verdict_label(first_prefix), first, disposition(first, line)))
            delimited = {match.start("outcome"): match for match in DELIMITED_VERDICT.finditer(line, first.end())}
            for token in tokens[1:]:
                later = delimited.get(token.start())
                if later is None and ACTUAL_SUFFIX.search(line[:token.start()]):
                    later = token
                if later is None:
                    continue
                note = line[later.end():].strip()
                if (not note.rstrip(".。!！;；")
                        or note.startswith(("(", "（", ":", "：", "-", "—", "–", ",", "，", ";", "；"))):
                    candidates.append((clean_verdict_label(line[:later.start()]), later, disposition(later, line)))
        if trailing is not None:
            candidates.append((clean_verdict_label(trailing[1]), trailing[3], trailing[2]))

        first_is_delimited = re.search(r"(?:->|[—–:：=|→]|-\s)\s*$", first_prefix)
        registered = None
        for raw_label, candidate, outcome in candidates:
            label, prefix = plain_verdict_label(raw_label)
            matches = alias_index.get(label, set())
            selection = (label, prefix, matches, outcome)
            is_trailing = trailing is not None and candidate is trailing[3]
            if matches:
                registered = selection
            if candidate is first or first is None:
                fallback = selection
            elif not first_is_delimited:
                candidate_start = trailing[0] if is_trailing else candidate.start()
                gap = line[first.end():candidate_start].strip()
                unpunctuated_prose = not gap.startswith(("(", "（", ":", "：", "-", "—", "–", ",", "，", ";", "；", ".", "。"))
                if unpunctuated_prose and (
                    not gap or outcome not in POSITIVE_VERDICTS
                    or re.fullmatch(r"(?:或|or|/)\s*(?:PASS|FAIL|USER_ACCEPTED|N/A)", gap, re.IGNORECASE)
                ):
                    fallback = selection
        selected = registered or fallback
        if (trailing is not None and trailing[2] not in POSITIVE_VERDICTS
                and selected[3] in POSITIVE_VERDICTS):
            selected = (*selected[:3], trailing[2])
        label, prefix, matches, outcome = selected
        if len(matches) == 1:
            record_outcome(next(iter(matches)), outcome)
        elif matches:
            if outcome not in POSITIVE_VERDICTS:
                ambiguous_slots.update(matches)
        elif prefix and label:
            key = f"label:{label}"
            register_slot(key, None, {label})
            record_outcome(key, outcome)
        elif prefix:
            if after_criteria and outcome in {"PASS", "USER_ACCEPTED"}:
                apply_positive_summary(outcome)
            elif after_criteria or outcome == "FAIL":
                summary = outcome
        elif outcome == "FAIL":
            return False

    invalid = {"FAIL", "UNJUSTIFIED_N/A", "PENDING"}
    if ambiguous_slots or summary in invalid or invalid.intersection(slot_verdict.values()):
        return False
    if summary in {"PASS", "USER_ACCEPTED"}:
        return True
    if unstructured:
        return False
    return bool(slot_verdict) and all(verdict in POSITIVE_VERDICTS for verdict in slot_verdict.values())


CACHE_NAMES = {".venv", ".pytest_cache", "__pycache__", ".ruff_cache", ".mypy_cache", "node_modules"}
BUILD_NAMES = CACHE_NAMES | {"build", "dist", "stage-home"}


def rebuildable(path):
    return path.name in BUILD_NAMES or bool(re.fullmatch(r"(?:accept-.+|rerun.*|test-run-.+)", path.name))


def protected_leaf(path):
    return (path.name in {"STATE.json", "HANDOVER.md", "handoffs"}
            or path.suffix.lower() in {".html", ".htm"}
            or database_or_archive(path)
            or bool(re.search(r"(?i)(?:^\.env(?:\.|$)|backup|rollback)", path.name)))


def database_or_archive(path):
    name = path.name.lower()
    return (bool(re.search(r"\.(?:sqlite3?|db)(?:$|[-.])", name))
            or name.endswith(("-wal", "-shm", ".tar", ".tgz", ".zip", ".zst", ".sha256",
                              ".tar.gz", ".tar.bz2", ".tar.xz", ".tbz", ".tbz2", ".txz", ".tzst"))
            or name in {"archive", "archives"})


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def archive_rules(related, manifest):
    rules = {}
    if manifest:
        data = read_json(manifest)
        rules.update(data.get("archives", data))
    for state, _ in related:
        required = state.get("requires_archive")
        if isinstance(required, dict):
            rules.update(required)
        elif isinstance(required, list):
            for path in required:
                rules.setdefault(path, None)
        elif required is True:
            for path in recorded_paths(state):
                rules.setdefault(str(path), state.get("archive") or state.get("archive_path"))
        for value in objects(state.get("registered_paths")):
            if value.get("requires_archive") and isinstance(value.get("path"), str):
                rules.setdefault(value["path"], value.get("archive") or value.get("archive_path"))
    return {normalized(path): value for path, value in rules.items()}


def archived_files(tar):
    files = {}
    for member in tar:
        path = PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts:
            raise tarfile.TarError("archive contains an unsafe member path")
        if path in files or not member.isfile():
            files[path] = None
            continue
        digest = hashlib.sha256()
        with tar.extractfile(member) as source:
            while block := source.read(1024 * 1024):
                digest.update(block)
        files[path] = (member.size, digest.hexdigest())
    return files


def archive_contents(archive, zstd, *, raw=False):
    if zstd is None:
        with tarfile.open(archive, "r:*") as tar:
            return archived_files(tar)
    with subprocess.Popen([zstd, "-dc", "--", archive], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as decoder:
        with decoder.stdout as stream:
            if raw:
                size = 0
                digest = hashlib.sha256()
                while block := stream.read(1024 * 1024):
                    size += len(block)
                    digest.update(block)
                contents = (size, digest.hexdigest())
            else:
                with tarfile.open(fileobj=stream, mode="r|") as tar:
                    contents = archived_files(tar)
                while stream.read(1024 * 1024):
                    pass
        if decoder.wait():
            raise tarfile.TarError("could not decompress the archive")
        return contents


def archive_stat_key(info):
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def archive_verified(candidate, rule, roots, cache):
    if isinstance(rule, dict):
        rule = rule.get("archive") or rule.get("archive_path")
    if not isinstance(rule, str) or not Path(rule).expanduser().is_absolute():
        return False
    archive = normalized(rule)
    if intersects(candidate, archive) or symlinked(archive) or symlinked(candidate):
        return False
    try:
        archive_stat = archive.lstat()
        checksum = Path(f"{archive}.sha256").read_text().split()
        if (not stat.S_ISREG(archive_stat.st_mode) or not archive_stat.st_size or not checksum
                or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum[0])):
            return False
        directory = candidate.is_dir()
        raw = archive.suffix == ".zst" and not archive.name.endswith((".tar.zst", ".tzst"))
        if raw and not candidate.is_file():
            return False

        key = (archive, *archive_stat_key(archive_stat))
        expected = checksum[0].lower()
        version = (archive_stat.st_ctime_ns, expected)
        cached = cache.get(key)
        if cached is None or cached[0] != version:
            if sha256(archive) != expected:
                return False
            zstd = None
            if archive.suffix in {".zst", ".tzst"}:
                zstd = shutil.which("zstd")
                if not zstd or run(zstd, "-t", "--", archive).returncode:
                    return False
            if not raw and subprocess.run(["tar", "-tf", archive], stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL).returncode:
                return False
            contents = archive_contents(archive, zstd, raw=raw)
            cache[key] = (version, contents)
        else:
            contents = cached[1]

        observed = {}
        for path in walk(candidate, include_git=True):
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                return False
            digest = sha256(path)
            current = path.lstat()
            if archive_stat_key(info) != archive_stat_key(current) or info.st_ctime_ns != current.st_ctime_ns:
                return False
            observed[path] = (info.st_size, digest)

        current_archive_stat = archive.lstat()
        if (archive_stat_key(current_archive_stat) != archive_stat_key(archive_stat)
                or current_archive_stat.st_ctime_ns != archive_stat.st_ctime_ns):
            return False
        if raw:
            return observed.get(candidate) == contents
        bases = {candidate.parent, *(root for root in roots if contains(root, candidate))}
        if directory:
            bases.add(candidate)
        return any(all(contents.get(PurePosixPath(path.relative_to(base).as_posix())) == identity
                       for path, identity in observed.items()) for base in bases)
    except (OSError, ValueError, EOFError, tarfile.TarError):
        return False


def is_apfs(path):
    if sys.platform != "darwin":
        return False
    result = run("df", "-P", path)
    if result.returncode or len(result.stdout.splitlines()) < 2:
        return False
    mount = result.stdout.splitlines()[-1].split(maxsplit=5)[-1]
    result = subprocess.run(["diskutil", "info", "-plist", mount], capture_output=True)
    return result.returncode == 0 and plistlib.loads(result.stdout).get("FilesystemType") == "apfs"


def file_identity(info):
    return {"inode": info.st_ino, "mtime_ns": info.st_mtime_ns, "size": info.st_size}


def unchanged_file(path, initial):
    current = path.lstat()
    return (not symlinked(path) and current.st_dev == initial.st_dev
            and file_identity(current) == file_identity(initial)
            and current.st_ctime_ns == initial.st_ctime_ns and current.st_nlink == 1)


def same_metadata(left, right):
    metadata = []
    for path in (left, right):
        info = path.lstat()
        attrs = run("xattr", "-lx", path)
        acl = run("ls", "-lde", path)
        if attrs.returncode or acl.returncode:
            return False
        metadata.append((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode),
                         attrs.stdout, acl.stdout.splitlines()[1:]))
    return metadata[0] == metadata[1]


def clone_duplicate(source, original, source_stat, original_stat, digest):
    if any(in_use(path, recursive=False) for path in (source, original)):
        return False
    if (source_stat.st_uid, source_stat.st_gid) != (original_stat.st_uid, original_stat.st_gid):
        return False
    with tempfile.TemporaryDirectory(dir=original.parent, prefix=f".{original.name}.dedupe-") as temp_dir:
        tmp = Path(temp_dir) / original.name
        if run("cp", "-c", source, tmp).returncode:
            return False
        os.chmod(tmp, stat.S_IMODE(original_stat.st_mode))
        os.utime(tmp, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        if (tmp.stat().st_size != original_stat.st_size or sha256(tmp) != digest
                or not unchanged_file(source, source_stat) or not unchanged_file(original, original_stat)
                or in_use(original, recursive=False)):
            return False
        # Hashing the cloned file can update its access time.
        os.utime(tmp, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        if not same_metadata(tmp, original):
            return False
        os.replace(tmp, original)
        return True


def logical_size(path):
    return sum(item.lstat().st_size for item in walk(path)
               if stat.S_ISREG(item.lstat().st_mode))


def filesystem_free(path):
    if sys.platform == "darwin":
        result = run("diskutil", "info", "-plist", "/System/Volumes/Data")
        if result.returncode == 0:
            value = plistlib.loads(result.stdout.encode()).get("APFSContainerFree")
            if isinstance(value, int):
                return value
    return shutil.disk_usage(path).free


class TicketPathRules:
    def __init__(self, cleanup, issue, related, protected_refs, candidates):
        self.cleanup = cleanup
        self.issue = issue
        self.protected_refs = protected_refs
        root_records = {root: cleanup.records[root / "STATE.json"] for root in cleanup.roots
                        if root / "STATE.json" in cleanup.records}
        self.archives = archive_rules(
            [(state, content) for _, state, content in root_records.values()] + related,
            cleanup.args.archive_manifest,
        )
        for root, (_, state, _) in root_records.items():
            if state.get("requires_archive") is True and not list(recorded_paths(state)):
                self.archives.setdefault(root, state.get("archive") or state.get("archive_path"))
        self.verified = {path for path, rule in self.archives.items() if cleanup.verify_archive(path, rule)}
        self.disposable = {
            normalized(value) for state, _ in related for entry in objects(state)
            for value in items(entry.get("disposable_paths"))
            if isinstance(value, str) and Path(value).expanduser().is_absolute()
        }
        self.foreign = cleanup.foreign_paths(issue)
        self.followups = {path.parent for path, (_, state, _) in cleanup.records.items()
                          if state.get("followup") or state.get("pending_followup")}
        for candidate in candidates:
            for directory in ancestors(candidate):
                if not any(contains(root, directory) for root in cleanup.roots):
                    continue
                state_file = directory / "STATE.json"
                if state_file not in cleanup.records and state_file.is_file():
                    if state_file.is_symlink():
                        self.followups.add(directory)
                        continue
                    try:
                        state = read_json(state_file)
                    except (OSError, ValueError):
                        self.followups.add(directory)
                    else:
                        if isinstance(state, dict) and (state.get("followup") or state.get("pending_followup")):
                            self.followups.add(directory)
        self.boundaries = self.foreign | self.followups | (self.archives.keys() - self.verified)
        self.candidates = candidates
        self._peers = None

    def reason(self, path, *, cache_link=False):
        for roots, reason in ((self.foreign, "different_issue"),
                              (self.followups, "pending_followup"),
                              (self.archives.keys() - self.verified, "archive_recovery_unverified")):
            if any(contains(root, path) for root in roots):
                return reason
        return self.cleanup.static_reason(path, self.protected_refs, self.issue, cache_link=cache_link)

    def contains_boundary(self, path):
        return any(root != path and contains(path, root) for root in self.boundaries)

    def archive_covers(self, path):
        required = {root for root in self.archives if contains(root, path)}
        return bool(required) and required <= self.verified

    def disposable_covers(self, path):
        return any(contains(root, path) for root in self.disposable)

    def retained_peers(self):
        if self._peers is None:
            self._peers = set(self.protected_refs)
            for root in self.candidates:
                if root in self.cleanup.worktrees or not root.is_dir() or symlinked(root):
                    continue
                for path in walk(root):
                    if path.is_symlink() or not path.is_file():
                        continue
                    if self.reason(path) or not any(
                        rebuildable(parent) or self.disposable_covers(parent)
                        or self.archive_covers(parent) or parent in self.cleanup.worktrees
                        for parent in path.parents
                        if any(contains(candidate, parent) for candidate in self.candidates)
                    ):
                        # No deletion depends on two candidates vouching for each other.
                        # A peer must be protected or outside every disposable subtree.
                        self._peers.add(path)
        return self._peers

    def ordinary_file_is_redundant(self, path, copy_root):
        if self.archive_covers(path) or self.disposable_covers(path):
            return True
        if copy_root is None:
            return False
        if self.cleanup.redundant_copy(copy_root, path):
            return True
        original_size = path.stat().st_size
        digest = None
        for peer in self.retained_peers():
            if contains(copy_root, peer) or symlinked(peer) or not peer.is_file():
                continue
            try:
                if peer.stat().st_size == original_size:
                    if digest is None:
                        digest = sha256(path)
                    if sha256(peer) == digest:
                        return True
            except OSError:
                continue
        return False


class TicketCleanup:
    def __init__(self, args):
        self.args = args
        self.root, self.repo = repo_identity(args)
        self.archive_cache = {}
        self.roots = [Path(path).expanduser().resolve() for path in args.worktree_root + args.evidence_root]
        self.ledger = Path(args.ledger_dir or state_home() / "post-close-cleanup" / "tickets"
                           / self.repo.replace("/", "__")).expanduser().resolve()
        if any(intersects(root, self.ledger) for root in self.roots + [self.root]):
            raise CleanupError("ledger directory must be outside the repository and candidate roots")
        self.worktrees = worktree_list(self.root)
        self.primary = next(iter(self.worktrees), self.root)
        if any(intersects(path, self.ledger) for path in self.worktrees):
            raise CleanupError("ledger directory intersects a registered worktree")
        self.records = dict()
        evidence_roots = [Path(path).expanduser().resolve() for path in args.evidence_root]
        root_records = {root / name for root in self.roots for name in ("STATE.json", "HANDOVER.md")}
        record_paths = set(record_files(evidence_roots))
        record_paths.update(path for path in root_records if not path.is_symlink() and path.is_file())
        for path in sorted(record_paths):
            content = path.read_text(encoding="utf-8")
            state = json.loads(content) if path.name == "STATE.json" else {}
            root = next(root for root in self.roots if contains(root, path))
            relative = path.relative_to(root)
            numbers = ticket_numbers(str(relative))
            if len(relative.parts) > 1:
                numbers.update(ticket_numbers(relative.parts[0], shorthand=True))
            elif path in root_records:
                numbers.update(ticket_numbers(path.parent.name, shorthand=True))
            for key in ("issue", "issue_number", "ticket_id", "task_id", "issue_url"):
                value = state.get(key)
                if isinstance(value, int):
                    numbers.add(value)
                elif isinstance(value, str):
                    numbers.update(ticket_numbers(value, shorthand=True))
                    if value.isdecimal():
                        numbers.add(int(value))
                    url = re.search(r"/issues/(\d+)$", value)
                    if url:
                        numbers.add(int(url[1]))
            self.records[path] = (numbers, state, content)
        for root in self.roots:
            handover = root / "HANDOVER.md"
            if handover in self.records and root / "STATE.json" in self.records:
                numbers, state, content = self.records[handover]
                if not numbers:
                    self.records[handover] = (self.records[root / "STATE.json"][0], state, content)
        self.active = set(active_references(args))
        self.protected = {normalized(path) for path in args.protected_path}
        if args.archive_manifest:
            self.protected.add(normalized(args.archive_manifest))
        self.protected.update(path.resolve() for path in list(self.protected))

    def verify_archive(self, candidate, rule):
        return archive_verified(candidate, rule, self.roots, self.archive_cache)

    def is_worktree(self, path):
        return path in self.worktrees or (not path.is_symlink() and (path / ".git").exists())

    def path_numbers(self, path):
        return ticket_numbers(path.name, shorthand=path.parent in self.roots or self.is_worktree(path))

    def worktree_numbers(self, path):
        branch = self.worktrees[path].get("branch", "")
        return self.path_numbers(path) | ticket_numbers(branch, shorthand=True)

    def foreign_paths(self, issue):
        paths = {path for path in self.worktrees if self.worktree_numbers(path) - {issue}}
        for numbers, state, content in self.records.values():
            if numbers != {issue}:
                paths.update(recorded_paths(state))
                paths.update(references(content))
        return paths

    def discover(self, issue):
        registered = set()
        related = []
        for numbers, state, content in self.records.values():
            if numbers == {issue}:
                related.append((state, content))
                registered.update(recorded_paths(state))
                registered.update(path for path in references(content)
                                  if any(contains(root, path) for root in self.roots) and path.exists())
        for path in self.worktrees:
            if path not in {self.root, self.primary} and self.worktree_numbers(path) == {issue}:
                registered.add(path)
        for root in self.roots:
            if root.is_dir():
                for path in walk(root):
                    if path != root and not path.is_symlink() and path.is_dir() and self.path_numbers(path) == {issue}:
                        registered.add(path)
        return registered, related

    def issues(self):
        numbers = set(self.args.issue)
        if self.args.reconcile:
            candidates = set()
            for values, _, _ in self.records.values():
                candidates.update(values)
            for path in self.worktrees:
                if path not in {self.root, self.primary}:
                    candidates.update(self.worktree_numbers(path))
            for root in self.roots:
                for path in walk(root):
                    if path != root and path.is_dir():
                        candidates.update(self.path_numbers(path))
            if self.ledger.is_dir():
                for path in self.ledger.glob("issue-*.json"):
                    match = re.fullmatch(r"issue-(\d+)\.json", path.name)
                    if match:
                        candidates.add(int(match[1]))
            for issue in candidates:
                path = self.ledger / f"issue-{issue}.json"
                if not path.exists() or read_json(path).get("status") != "completed":
                    numbers.add(issue)
        return sorted(numbers)

    def static_reason(self, path, protected_refs, issue, *, cache_link=False):
        if not cache_link and symlinked(path):
            return "symlink_path"
        if path in {self.root, self.primary} or any(
            contains(path, root) for root in [self.root, self.primary, *self.roots]
        ):
            return "protected_path"
        if intersects(path, self.ledger):
            return "protected_path"
        if any(intersects(path, active) for active in self.active):
            return "active_or_service_referenced"
        if any(intersects(path, protected) for protected in self.protected):
            return "protected_path"
        if any(fnmatch.fnmatch(str(part), pattern) or fnmatch.fnmatch(part.name, pattern)
               for part in ancestors(path) for pattern in self.args.protected_glob):
            return "protected_path"
        if any(self.path_numbers(part) - {issue} for part in ancestors(path)
               if any(contains(root, part) and root != part for root in self.roots)):
            return "different_issue"
        if any(contains(ref, path) for ref in protected_refs) or (not cache_link and protected_leaf(path)):
            return "sole_or_fixed_evidence"
        return None

    def ignored_entries(self, path):
        output = checked("git", "--no-optional-locks", "-C", path, "status", "--porcelain",
                         "--ignored=matching", "-z")
        return [line for line in output.split("\0") if line]

    def git_reason(self, path, abandoned=False):
        if "locked" in self.worktrees.get(path, {}):
            return "active_or_service_referenced"
        try:
            entries = self.ignored_entries(path)
        except CleanupError:
            return "unverifiable_worktree_status"
        if any(not entry.startswith("!! ") for entry in entries):
            return "dirty_or_untracked_worktree"
        if any(not self.allowed_ignored(entry[3:].rstrip("/")) for entry in entries):
            return "protected_or_unknown_ignored_files"
        if abandoned:
            return None
        try:
            head = checked("git", "-C", path, "rev-parse", "HEAD").strip()
            remotes = checked("git", "-C", self.root, "for-each-ref",
                              "--format=%(refname)", "refs/remotes/origin").splitlines()
        except CleanupError:
            return "unverifiable_worktree_status"
        refs = [ref for ref in remotes if ref != "refs/remotes/origin/HEAD"]
        if not any(run("git", "-C", self.root, "merge-base", "--is-ancestor", head, ref).returncode == 0
                   for ref in refs):
            return "unmerged_unique_commits"
        return None

    @staticmethod
    def allowed_ignored(name):
        path = Path(name)
        return path.name in CACHE_NAMES or path.name == ".coverage" or path.suffix == ".pyc"

    def cache_roots(self, path):
        return [path / entry[3:].rstrip("/") for entry in self.ignored_entries(path)
                if entry.startswith("!! ") and Path(entry[3:].rstrip("/")).name in CACHE_NAMES
                and not symlinked(path / entry[3:].rstrip("/"))]

    def owning_worktree(self, path):
        if self.is_worktree(path):
            return None
        return next((parent for parent in path.parents if self.is_worktree(parent)), None)

    def path_plan(self, paths, previous, related, rules):
        outcomes = {}
        copy_contexts = {}
        abandoned = any(state.get("acceptance_status") == "abandoned"
                        and any(state.get(key) for key in ("acceptance_reference", "acceptance_ref",
                                                           "acceptance_owner", "owner"))
                        for state, _ in related)

        def assess(path, cache=False, copy_root=None):
            if path in outcomes:
                return outcomes[path]["status"]
            prior = previous.get(str(path), {})
            if prior.get("status") in {"freed", "already_freed"} and not path.exists() and not symlinked(path):
                outcomes[path] = {**prior, "status": "already_freed"}
                return "already_freed"
            in_scope = path in self.worktrees or any(
                contains(root, path) and root != path for root in self.roots
            )
            owner = self.owning_worktree(path)
            if (owner is not None and (path.exists() or path.is_symlink())
                    and (in_scope or owner in self.worktrees or any(contains(root, owner) for root in self.roots))):
                if owner in outcomes or owner in paths:
                    assess(owner)
                else:
                    outcomes[owner] = retained(rules.reason(owner) or "owning_worktree_not_enrolled")
                owner_result = outcomes[owner]
                if owner_result["status"] == "eligible" and owner_result.get("kind") == "worktree":
                    outcomes[path] = {"status": "covered_by_worktree", "worktree": str(owner)}
                else:
                    outcomes[path] = retained(owner_result.get("reason", "owning_worktree_not_enrolled"))
                return outcomes[path]["status"]

            if not in_scope:
                outcomes[path] = retained("outside_candidate_roots")
                return "retained"

            reason = rules.reason(path)
            if not path.exists() and not reason:
                outcomes[path] = retained("unknown_missing_without_freed_record")
                return "retained"
            is_worktree = self.is_worktree(path)
            if reason:
                if reason in {"protected_path", "active_or_service_referenced"} and path.is_dir() and not is_worktree:
                    specific = self.protected | self.active | {self.ledger, self.root, *self.roots}
                    enclosed = {ref for ref in specific if contains(path, ref) and ref != path}
                    if enclosed and not any(contains(ref, path) for ref in self.protected | self.active) and not (
                        reason == "active_or_service_referenced"
                        and any(ref.parent == path and not ref.is_dir() for ref in self.active)
                    ):
                        for child in sorted(path.iterdir()):
                            if child.is_dir() or child in paths or protected_leaf(child) or child in rules.protected_refs:
                                assess(child)
                        reason = "contains_retained_children"
                outcomes[path] = retained(reason)
                return "retained"

            if is_worktree:
                reason = self.git_reason(path, abandoned)
                if reason is None:
                    caches = self.cache_roots(path)
                    if rules.contains_boundary(path) or any(
                        descendant != path and (
                            rules.reason(descendant, cache_link=self.ignored_cache_link(descendant, caches))
                            or self.is_worktree(descendant)
                        )
                        for descendant in walk(path)
                    ):
                        reason = "contains_retained_children"
                if reason is None and in_use(path):
                    reason = "active_or_service_referenced"
                if reason is None and path not in self.worktrees:
                    reason = "unregistered_worktree"
                outcomes[path] = retained(reason) if reason else {
                    "status": "eligible", "kind": "worktree", "abandoned": abandoned,
                }
            elif path.is_dir():
                cache = cache or path.name in CACHE_NAMES
                if copy_root is None and (rebuildable(path) or rules.disposable_covers(path)
                                          or rules.archive_covers(path)):
                    copy_root = path
                blocking = rules.contains_boundary(path)
                for child in sorted(path.iterdir()):
                    if child.is_symlink() or child.is_dir() or child in rules.verified:
                        blocking |= assess(child, cache, copy_root) == "retained"
                    elif why := rules.reason(child):
                        outcomes[child] = retained(why)
                        blocking = True
                    elif not cache and not rules.ordinary_file_is_redundant(child, copy_root):
                        outcomes[child] = retained("sole_or_unverified_evidence")
                        blocking = True
                if blocking:
                    outcomes[path] = retained("contains_retained_children")
                elif not cache and copy_root is None:
                    outcomes[path] = retained("unclassified_directory")
                elif in_use(path):
                    outcomes[path] = retained("active_or_service_referenced")
                else:
                    outcomes[path] = {"status": "eligible", "kind": "copy"}
                    copy_contexts[path] = (copy_root, cache)
            elif path.is_file() and path in rules.verified:
                outcomes[path] = retained("active_or_service_referenced") if in_use(path) else {
                    "status": "eligible", "kind": "archive_file",
                }
            else:
                outcomes[path] = retained("sole_or_unverified_evidence")
            return outcomes[path]["status"]

        for path in sorted(paths, key=lambda p: (len(p.parts), str(p))):
            assess(path)
        return outcomes, copy_contexts

    @staticmethod
    def ignored_cache_link(path, roots):
        return path.is_symlink() and any(path != root and contains(root, path) for root in roots)

    def redundant_copy(self, directory, path):
        result = subprocess.run(["git", "-C", self.root, "show", f"HEAD:{path.relative_to(directory)}"],
                                capture_output=True)
        return result.returncode == 0 and path.read_bytes() == result.stdout

    def remove(self, path, kind, rules, *, abandoned=False, copy_context=(None, False)):
        if self.owning_worktree(path) is not None:
            raise CleanupError("covered_by_worktree")
        if kind != "worktree" and self.is_worktree(path):
            raise CleanupError("candidate_became_worktree")
        if in_use(path):
            raise CleanupError("candidate became active")
        caches = []
        if kind == "worktree":
            if reason := self.git_reason(path, abandoned):
                raise CleanupError(reason)
            caches = self.cache_roots(path)
        copy_root, cache = copy_context
        if rules.contains_boundary(path):
            raise CleanupError("candidate contains a protected subtree")
        if any(intersects(path, root) and root.exists() and not self.verify_archive(root, rule)
               for root, rule in rules.archives.items()):
            raise CleanupError("archive_recovery_unverified")
        for item in walk(path):
            cache_link = self.ignored_cache_link(item, caches)
            if reason := rules.reason(item, cache_link=cache_link):
                raise CleanupError(f"candidate changed: {reason} at {item}")
            if kind == "copy" and item.is_file() and not cache and not rules.ordinary_file_is_redundant(
                item, copy_root
            ):
                raise CleanupError(f"candidate changed: sole_or_unverified_evidence at {item}")
        if kind == "worktree":
            for entry in self.ignored_entries(path):
                if not entry.startswith("!! ") or not self.allowed_ignored(entry[3:].rstrip("/")):
                    raise CleanupError("worktree status changed during cleanup")
                cache_path = path / entry[3:].rstrip("/")
                if symlinked(cache_path) or any(
                    not item.is_symlink() and protected_leaf(item) for item in walk(cache_path)
                ):
                    raise CleanupError("protected cache content")
                if cache_path.is_dir():
                    shutil.rmtree(cache_path)
                else:
                    cache_path.unlink()
            checked("git", "-C", self.root, "worktree", "remove", path)
        elif kind == "archive_file":
            path.unlink()
        else:
            shutil.rmtree(path)

    def dedupe(self, plan, rules, history):
        groups = {}
        visited = set()
        filesystems = {}
        minimum = self.args.dedupe_min_bytes
        if not minimum or sys.platform != "darwin":
            return
        for root, result in sorted(plan.items()):
            if result["status"] != "retained" or not root.is_dir() or symlinked(root):
                continue
            if result["reason"] not in {"contains_retained_children", "unclassified_directory"}:
                continue
            for path in walk(root):
                if path in visited:
                    continue
                visited.add(path)
                try:
                    if any(contains(boundary, path) for boundary in rules.boundaries):
                        continue
                    if symlinked(path) or any(
                        contains(ancestor, path) and outcome.get("reason") in {
                            "different_issue", "protected_path", "active_or_service_referenced",
                            "dirty_or_untracked_worktree", "archive_recovery_unverified",
                            "pending_followup", "unmerged_unique_commits",
                            "protected_or_unknown_ignored_files", "owning_worktree_not_enrolled",
                        }
                        for ancestor, outcome in plan.items()
                    ):
                        continue
                    if any(intersects(path, ref) for ref in self.protected | self.active):
                        continue
                    if any(fnmatch.fnmatch(str(part), pattern) or fnmatch.fnmatch(part.name, pattern)
                           for part in ancestors(path) for pattern in self.args.protected_glob):
                        continue
                    if any(protected_leaf(part) for part in ancestors(path) if part != path):
                        continue
                    if any(self.path_numbers(part) - {rules.issue} for part in ancestors(path)
                           if contains(root, part)):
                        continue
                    info = path.lstat()
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or info.st_size < minimum or database_or_archive(path)
                            or path.name.endswith(".lock") or path.name in {"STATE.json", "HANDOVER.md"}):
                        continue
                    if info.st_dev not in filesystems:
                        filesystems[info.st_dev] = is_apfs(path)
                    if not filesystems[info.st_dev] or in_use(path, recursive=False):
                        continue
                    digest = sha256(path)
                    key = (info.st_dev, info.st_size, digest)
                    if key not in groups:
                        groups[key] = path, info
                        continue
                    if history.get(str(path)) == file_identity(info):
                        continue
                    canonical, canonical_stat = groups[key]
                    if clone_duplicate(canonical, path, canonical_stat, info, digest):
                        yield path, file_identity(path.stat())
                except (OSError, ValueError):
                    continue

    def process(self, issue):
        target = self.ledger / f"issue-{issue}.json"
        with ledger_lock(self.ledger, f"issue-{issue}", self.args.apply):
            return self.process_locked(issue, target)

    def process_locked(self, issue, target):
        old = read_json(target) if target.exists() else {}
        paths, related = self.discover(issue)
        paths.update(normalized(path) for path in old.get("paths", {})
                     if old["paths"][path]["status"] in {"freed", "already_freed", "failed", "eligible"})
        data = issue_data(self.args, self.repo, issue)
        report = {"issue": issue, "repo": self.repo, "host": self.args.host_label,
                  "timestamp": iso_now(), "paths": {}, "reclaimed_logical_bytes": 0,
                  "deduped_logical_bytes": 0, "container_free_delta_bytes": 0,
                  "status": "preview" if not self.args.apply else "completed",
                  "total_reclaimed_logical_bytes": old.get("total_reclaimed_logical_bytes", 0),
                  "total_deduped_logical_bytes": old.get("total_deduped_logical_bytes", 0),
                  "total_container_free_delta_bytes": old.get("total_container_free_delta_bytes", 0),
                  "writeback_pending": old.get("writeback_pending", False)}
        for key in ("writeback_signature", "writeback_timestamp", "writeback_comment_url",
                    "dedupe_history"):
            if key in old:
                report[key] = old[key]
        reason = None
        if data.get("state") != "CLOSED":
            reason = "issue_not_closed"
        elif not accepted(data, [state for state, _ in related]):
            reason = "acceptance_incomplete_or_premature_close"
        if reason:
            prior = old.get("paths", {})
            report.update(status="retained", reason=reason, paths={
                str(path): ({**prior[str(path)], "status": "already_freed"}
                            if prior.get(str(path), {}).get("status") in {"freed", "already_freed"}
                            and not path.exists() else retained(reason))
                for path in sorted(paths)
            })
        else:
            protected_refs = set(references(issue_text(data)))
            for state, content in related:
                if state:
                    for record in objects(state):
                        for key in ("evidence", "evidence_paths", "acceptance_html", "fixed_paths"):
                            for value in items(record.get(key)):
                                if isinstance(value, str) and Path(value).is_absolute():
                                    protected_refs.add(normalized(value))
                else:
                    protected_refs.update(path for path in references(content) if path.is_file())
            rules = TicketPathRules(self, issue, related, protected_refs, paths)
            plan, copy_contexts = self.path_plan(paths, old.get("paths", {}), related, rules)
            report["paths"] = {str(path): result for path, result in plan.items()}
            if self.args.apply:
                before = filesystem_free(self.root)
                # Persist the plan before side effects and checkpoint completed paths.
                report["status"] = "partial"
                atomic_json(target, report)
                failed = set()
                covered = {}
                for result in plan.values():
                    if result["status"] == "covered_by_worktree":
                        covered.setdefault(result["worktree"], []).append(result)

                for path, result in sorted(plan.items(), key=lambda pair: -len(pair[0].parts)):
                    if result["status"] != "eligible":
                        continue
                    try:
                        if any(contains(path, child) for child in failed):
                            raise CleanupError("contains_failed_children")
                        size = logical_size(path)
                        self.remove(path, result["kind"], rules,
                                    abandoned=result.get("abandoned", False),
                                    copy_context=copy_contexts.get(path, (None, False)))
                        result.update(status="freed", logical_bytes=size)
                        for child in covered.get(str(path), []):
                            child.clear()
                            child.update(status="freed", covered_by=str(path), logical_bytes=0)
                        report["reclaimed_logical_bytes"] += size
                        report["total_reclaimed_logical_bytes"] += size
                        atomic_json(target, report)
                    except (OSError, CleanupError) as error:
                        result.update(status="failed", reason=str(error))
                        for child in covered.get(str(path), []):
                            child.update(status="retained", reason=str(error))
                        failed.add(path)
                        atomic_json(target, report)
                history = dict(old.get("dedupe_history", {}))
                report.update(deduped_files={}, dedupe_history=history)
                for path, info in self.dedupe(plan, rules, history):
                    report["deduped_files"][str(path)] = info
                    history[str(path)] = info
                    report["deduped_logical_bytes"] += info["size"]
                    report["total_deduped_logical_bytes"] += info["size"]
                    atomic_json(target, report)
                if report["reclaimed_logical_bytes"] or report["deduped_logical_bytes"]:
                    report["container_free_delta_bytes"] = filesystem_free(self.root) - before
                    report["total_container_free_delta_bytes"] += report["container_free_delta_bytes"]
                if not failed:
                    report["status"] = "completed"
                if not self.args.no_writeback:
                    report.update(writeback_pending=True)
                    atomic_json(target, report)
                    try:
                        report["writeback_comment_url"] = issue_writeback(self.args, report, old)
                        report["writeback_pending"] = False
                    except (CleanupError, OSError, ValueError, KeyError, TypeError) as error:
                        report.update(writeback_error=str(error), status="partial")
                if report["writeback_pending"]:
                    report["status"] = "partial"
        if self.args.apply:
            atomic_json(target, report)
        return report


UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_TOKEN = re.compile(rf"(?<![0-9a-f])({UUID})(?![0-9a-f])", re.IGNORECASE)
ROLLOUT_NAME = re.compile(rf".+-(?P<uuid>{UUID})\.jsonl(?:\.zst)?")
ACTIVITY_COLUMNS = ("created_at", "updated_at", "recency_at", "created_at_ms",
                    "updated_at_ms", "recency_at_ms")
ACTIVITY_KEY = "thread-user-activity-times-v1"


def uuids(value):
    if isinstance(value, str):
        return {match[1].lower() for match in UUID_TOKEN.finditer(value)}
    if isinstance(value, dict):
        return set().union(*(uuids(key) | uuids(item) for key, item in value.items()))
    if isinstance(value, list):
        return set().union(*(uuids(item) for item in value))
    return set()


def epoch(value):
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        raise ValueError("boolean activity timestamp")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid activity timestamp")
    return number / 1000 if number > 10_000_000_000 else number


@contextmanager
def read_database(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        yield db
    finally:
        db.close()


def columns(db, table):
    return {row["name"] for row in db.execute(f'PRAGMA table_info("{table}")')}


def load_globals(home):
    paths = [home / ".codex-global-state.json", home / ".codex-global-state.sqlite"]
    data = []
    if paths[0].exists():
        state = read_json(paths[0])
        if not isinstance(state, dict):
            raise CleanupError("desktop state is not an object")
        data.append(state)
    if paths[1].exists():
        with read_database(paths[1]) as db:
            names = columns(db, "settings")
            key = next((name for name in ("key", "name", "setting_key") if name in names), None)
            value = next((name for name in ("value", "value_json", "json_value") if name in names), None)
            if not key or not value:
                raise CleanupError("unrecognized desktop settings schema")
            store = {}
            for record in db.execute(f'SELECT "{key}", "{value}" FROM settings'):
                setting = record[key]
                if isinstance(setting, str) and (
                    setting == ACTIVITY_KEY or relevant_setting(setting)
                ):
                    raw = record[value]
                    store[setting] = json.loads(raw) if raw is not None else None
            data.append(store)
    return data


def relevant_setting(key):
    return key in {"pinned-thread-ids", "app-server-pinned-thread-order-v1",
                   "unified-sidebar-pinned-order-v1", "queued-follow-ups"} or key.startswith(
                       "electron-owner-value:app-server-migrated-pinned-thread-ids-by-host:"
                   )


def rollout_files(home):
    for folder in (home / "sessions", home / "archived_sessions"):
        if symlinked(folder):
            continue
        for path in walk(folder):
            if path.is_symlink() or not path.is_file():
                continue
            if match := ROLLOUT_NAME.fullmatch(path.name):
                yield match["uuid"], path


def registered_rollouts(home, raw_path):
    if not isinstance(raw_path, str) or not raw_path:
        return []
    path = Path(raw_path).expanduser()
    path = normalized(path if path.is_absolute() else home / path)
    files = (path, Path(f"{path}.zst")) if path.suffix != ".zst" else (path,)
    return [file for file in files if contains(home, file) and not symlinked(file)]


def live_session_references(home):
    running = set()
    commands = checked("ps", "-axo", "comm=,args=")
    for line in commands.splitlines():
        command = line.strip().split(maxsplit=1)
        if command and Path(command[0]).name in {"codex", "codex-cli", "codex-app-server"}:
            running.update(uuids(line))
    hc = shutil.which("hc")
    if hc:
        metadata = json.loads(checked(hc, "ls", "--json"))
        terminals = metadata.get("terminals") if isinstance(metadata, dict) else metadata
        if not isinstance(terminals, list):
            raise CleanupError("unexpected terminal metadata")
        for terminal in terminals:
            if terminal.get("state") in {"live", "running", None} and not terminal.get("finished_ms"):
                running.update(uuids(terminal))
    lsof = shutil.which("lsof")
    if not lsof:
        raise CleanupError("lsof is required to check open session files")
    open_files = run(lsof, "-nP", "-Fn")
    if open_files.returncode not in {0, 1} or (open_files.returncode == 1 and open_files.stderr):
        raise CleanupError("cannot inspect open session files")
    paths = set()
    for line in open_files.stdout.splitlines():
        if line.startswith("n/"):
            path = normalized(line[1:])
            if contains(home, path):
                paths.add(path)
                running.update(uuids(path.name))
    return running, paths


def closed_handoff(state):
    closed = state.get("closed") is True or str(state.get("issue_state", state.get("status", ""))).lower() == "closed"
    cleaned = state.get("cleanup_completed") is True or str(state.get("cleanup_status", "")).lower() in {
        "complete", "completed",
    }
    return closed and cleaned and not any(state.get(key) for key in (
        "pending_recovery", "needs_recovery", "recovery_pending", "pending_followup",
    ))


def handoff_references(roots):
    found = set()
    ignored = {".git", ".claude", ".agents", ".venv", "node_modules", "__pycache__"}
    worktree_metadata = {"STATE.json", "HANDOVER.md", "handoffs"}
    for supplied in roots:
        supplied_path = Path(supplied).expanduser()
        if supplied_path.is_symlink():
            raise OSError(f"unverifiable symlink to handoff root: {supplied_path}")
        root = supplied_path.resolve(strict=True)
        if not root.is_dir():
            raise OSError(f"handoff root is not a directory: {root}")
        stack = [root]
        while stack:
            path = stack.pop()
            if path.is_symlink():
                if path.is_dir() or path.suffix.lower() in {".md", ".json"} or path.name in worktree_metadata:
                    raise OSError(f"unverifiable symlink in handoff root: {path}")
                continue
            if path.is_dir():
                state_file = path / "STATE.json"
                if state_file.is_symlink():
                    raise OSError(f"unverifiable symlink in handoff root: {state_file}")
                if state_file.is_file():
                    state = read_json(state_file)
                    if not isinstance(state, dict):
                        raise CleanupError("handoff state is not an object")
                    if closed_handoff(state):
                        continue
                worktree = path != root and (path / ".git").exists()
                for child in path.iterdir():
                    if child.name in ignored:
                        continue
                    if worktree and child.name not in worktree_metadata and not fnmatch.fnmatchcase(
                        child.name, "BRIEF*.md",
                    ):
                        continue
                    stack.append(child)
            elif path.suffix.lower() in {".md", ".json"}:
                found.update(uuids(path.read_text(encoding="utf-8")))
    return found


class SessionInventory:
    def __init__(self, home, now, inactive_days, handoff_roots):
        self.home = home
        self.now = now
        self.inactive_seconds = inactive_days * 86400
        self.reasons = {}
        self.activity = {}
        self.rollouts = {}
        self.original_paths = {}
        self.rows = {}
        try:
            with read_database(home / "state_5.sqlite") as db:
                self.rows = {
                    row["id"]: dict(row) for row in db.execute("SELECT * FROM threads")
                    if isinstance(row["id"], str) and re.fullmatch(UUID, row["id"])
                }
        except (OSError, sqlite3.Error, IndexError) as error:
            raise CleanupError(f"unverifiable_last_activity: {error}") from error
        for uuid, row in self.rows.items():
            self.reasons[uuid] = []
            self.activity[uuid] = 0.0
            self.add_activity(uuid, (row[name] for name in ACTIVITY_COLUMNS if name in row))
            self.original_paths[uuid] = row.get("rollout_path")
            self.rollouts[uuid] = set(registered_rollouts(home, row.get("rollout_path")))
        try:
            self.read_history()
        except (OSError, sqlite3.Error, CleanupError):
            self.protect_all("unverifiable_last_activity")
        try:
            self.globals = load_globals(home)
            for record in objects(self.globals):
                values = record.get(ACTIVITY_KEY)
                if values is None:
                    continue
                if not isinstance(values, dict):
                    raise CleanupError("unrecognized desktop activity data")
                for key, value in values.items():
                    for uuid in uuids(key) & self.rows.keys():
                        timestamps = items(value) if isinstance(value, dict) else (value,)
                        self.add_activity(uuid, timestamps)
        except (OSError, sqlite3.Error, ValueError, TypeError, CleanupError):
            self.globals = []
            self.protect_all("unverifiable_pin_state")
        try:
            for uuid, path in rollout_files(home):
                if uuid in self.rows:
                    self.rollouts[uuid].add(path)
            for uuid, paths in self.rollouts.items():
                for path in paths:
                    if path.is_file():
                        self.add_activity(uuid, (path.stat().st_mtime,))
        except OSError:
            self.protect_all("unverifiable_last_activity")
        for uuid, activity in self.activity.items():
            if activity <= 0:
                self.protect(uuid, "unverifiable_last_activity")
            elif now - activity <= self.inactive_seconds:
                self.protect(uuid, "within_retention_window")
        self.apply_protections(handoff_roots)

    def add_activity(self, uuid, values):
        for value in values:
            try:
                timestamp = epoch(value)
            except (TypeError, ValueError, OverflowError):
                self.protect(uuid, "unverifiable_last_activity")
            else:
                self.activity[uuid] = max(self.activity[uuid], timestamp)

    def apply_protections(self, handoff_roots):
        try:
            running, open_paths = live_session_references(self.home)
            for uuid, paths in self.rollouts.items():
                if uuid in running or open_paths & paths or (
                    self.home / "thread-writer-locks" / f"{uuid}.lock"
                ).exists():
                    self.protect(uuid, "running")
        except (OSError, ValueError, TypeError, CleanupError):
            self.protect_all("unverifiable_running_state")
        for uuid, row in self.rows.items():
            if row.get("is_pinned") not in {None, False, "", "0"}:
                self.protect(uuid, "pinned")
        for record in objects(self.globals):
            for key, value in record.items():
                if key == "queued-follow-ups":
                    if isinstance(value, dict):
                        for owner, entries in value.items():
                            if entries:
                                for uuid in uuids(owner) | uuids(entries):
                                    self.protect(uuid, "queued_operation")
                    elif value:
                        for uuid in uuids(value):
                            self.protect(uuid, "queued_operation")
                elif relevant_setting(key):
                    for uuid in uuids(value):
                        self.protect(uuid, "pinned")
        for name, query, reason, unknown in (
            ("queue_1.sqlite", "SELECT DISTINCT thread_id FROM queued_items",
             "queued_operation", "unverifiable_queue_state"),
            ("goals_1.sqlite", "SELECT DISTINCT thread_id FROM thread_goals WHERE "
             "LOWER(COALESCE(status, '')) NOT IN ('complete','completed','done','cancelled','canceled')",
             "incomplete_goal", "unverifiable_goal_state"),
        ):
            path = self.home / name
            if path.exists():
                try:
                    with read_database(path) as db:
                        for row in db.execute(query):
                            self.protect(row["thread_id"], reason)
                except (OSError, sqlite3.Error):
                    self.protect_all(unknown)
        try:
            for uuid in handoff_references(handoff_roots):
                self.protect(uuid, "handoff_referenced")
        except (OSError, ValueError, CleanupError):
            self.protect_all("unverifiable_handoff_reference")
        self.protect_ancestors()

    def protect_ancestors(self):
        parents = {uuid: uuids(row.get("attached_thread_parent_id")) for uuid, row in self.rows.items()}
        for uuid, row in self.rows.items():
            for field in ("source", "thread_source"):
                value = row.get(field)
                if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        self.protect(uuid, "unverifiable_parent_reference")
                parents[uuid].update(uuids(value))
        try:
            with read_database(self.home / "state_5.sqlite") as db:
                if columns(db, "thread_spawn_edges"):
                    for edge in db.execute("SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges"):
                        if edge["child_thread_id"] in parents:
                            parents[edge["child_thread_id"]].update(uuids(edge["parent_thread_id"]))
        except (OSError, sqlite3.Error):
            self.protect_all("unverifiable_parent_reference")
        for descendant in [uuid for uuid, reasons in self.reasons.items() if reasons]:
            visited = {descendant}
            pending = list(parents[descendant])
            while pending:
                ancestor = pending.pop()
                if ancestor in visited or ancestor not in parents:
                    continue
                visited.add(ancestor)
                self.protect(ancestor, f"ancestor_of_retained:{descendant}")
                pending.extend(parents[ancestor])

    def protect(self, uuid, reason):
        reasons = self.reasons.get(uuid)
        if reasons is not None and reason not in reasons:
            reasons.append(reason)

    def protect_all(self, reason):
        for uuid in self.rows:
            self.protect(uuid, reason)

    def read_history(self):
        path = self.home / "thread_history_1.sqlite"
        if not path.exists():
            return
        read_any = False
        with read_database(path) as db:
            for table, keys in (
                ("thread_turns", ("started_at", "completed_at", "started_at_ms", "completed_at_ms")),
                ("thread_items", ("created_at_ms", "started_at_ms", "completed_at_ms")),
            ):
                names = columns(db, table)
                if not names:
                    continue
                timestamps = [key for key in keys if key in names]
                if not timestamps or "thread_id" not in names:
                    raise CleanupError("unrecognized thread history schema")
                read_any = True
                selected = ", ".join(timestamps)
                for record in db.execute(f'SELECT thread_id, {selected} FROM "{table}"'):
                    uuid = record["thread_id"]
                    if uuid in self.activity:
                        self.add_activity(uuid, (record[name] for name in timestamps))
        if not read_any:
            raise CleanupError("unrecognized thread history schema")

    def report(self):
        return {
            "codex_home": str(self.home), "now_epoch": self.now,
            "inactive_seconds": self.inactive_seconds,
            "candidates": {
                uuid: {"preview_last_activity_at": self.activity[uuid],
                       "rollout_path": self.original_paths[uuid]}
                for uuid, reasons in self.reasons.items() if not reasons
            },
            "retained": {
                uuid: {"last_activity_at": self.activity[uuid], "reasons": reasons}
                for uuid, reasons in self.reasons.items() if reasons
            },
        }


def authorization(args):
    if not args.auth_record:
        return None
    try:
        record = read_json(args.auth_record)
        if not isinstance(record, dict) or record.get("authorized") is not True:
            return None
        keys = ("authorization_id", "authorized_by", "authorized_at")
        if not all(isinstance(record.get(key), str) and record[key].strip() for key in keys):
            return None
        return {key: record[key] for key in keys}
    except (OSError, ValueError):
        return None


def preview_candidates(path, home):
    preview = read_json(path)
    if not isinstance(preview, dict) or preview.get("codex_home") != str(home) or not isinstance(
        preview.get("candidates"), dict
    ):
        raise CleanupError("preview does not identify this Codex home")
    for uuid, entry in preview["candidates"].items():
        if (not re.fullmatch(UUID, uuid) or not isinstance(entry, dict)
                or not isinstance(entry.get("preview_last_activity_at"), (int, float))
                or not math.isfinite(entry["preview_last_activity_at"])
                or entry["preview_last_activity_at"] <= 0):
            raise CleanupError("preview contains an invalid session UUID or activity timestamp")
    return preview["candidates"]


def verify_absent(home, uuid):
    with read_database(home / "state_5.sqlite") as db:
        return db.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (uuid,)).fetchone()[0] == 0


def native_rollout_is_scoped(home, uuid, raw_path):
    if not raw_path:
        return True
    paths = registered_rollouts(home, raw_path)
    return bool(paths and all(
        UUID_TOKEN.search(path.name) and uuids(path.name) == {uuid}
        and path.name.endswith((".jsonl", ".jsonl.zst")) for path in paths
    ))


def residue_paths(home, uuid, raw_path):
    found = {path for owner, path in rollout_files(home) if owner == uuid and path.name.startswith("rollout-")}
    found.update(registered_rollouts(home, raw_path))
    snapshots = home / "shell_snapshots"
    if not symlinked(snapshots):
        found.update(path for path in snapshots.glob(f"{uuid}.*.sh") if uuids(path.name) == {uuid})
    found.add(home / "tui-thread-reference-capabilities" / uuid)
    found.add(home / "thread-writer-locks" / f"{uuid}.lock")
    return sorted(path for path in found if path.is_file() and not symlinked(path))


def residue_identity(info):
    return {**file_identity(info), "dev": info.st_dev, "ctime_ns": info.st_ctime_ns}


def retained_residue_record(path, previous, info, reason):
    if previous is not None:
        return {**previous, "reason": reason}
    record = {"path": str(path), "reason": reason}
    if info is not None:
        identity = residue_identity(info)
        try:
            digest = sha256(path)
            if residue_identity(path.lstat()) == identity:
                identity["sha256"] = digest
        except OSError:
            pass
        record["identity"] = identity
    return record


def residue_retry_reason(path, previous, info):
    current = residue_identity(info)
    recorded = previous.get("identity")
    if not isinstance(recorded, dict) or not current.keys() <= recorded.keys():
        return "unverified_residue_identity"
    if any(recorded[key] != value for key, value in current.items()):
        return "replaced_or_modified_after_delete"
    if "sha256" in recorded:
        try:
            if sha256(path) != recorded["sha256"]:
                return "replaced_or_modified_after_delete"
        except OSError:
            return "unverified_residue_identity"
    return None


def remove_residue(home, uuid, original_path, *, pending_paths=None):
    removed = []
    skipped = []
    for path in residue_paths(home, uuid, original_path):
        previous = pending_paths.get(path) if pending_paths is not None else None
        if pending_paths is not None and previous is None:
            continue
        info = None
        try:
            info = path.lstat()
            if previous is not None and (reason := residue_retry_reason(path, previous, info)):
                skipped.append(retained_residue_record(path, previous, info, reason))
                continue
            own_lock = home / "thread-writer-locks" / f"{uuid}.lock"
            if ((path != own_lock and own_lock.exists())
                    or not verify_absent(home, uuid)
                    or in_use(path, recursive=False)
                    or not unchanged_file(path, info)):
                skipped.append(retained_residue_record(path, previous, info, "active_or_changed_residue"))
                continue
            path.unlink()
            removed.append(str(path))
        except FileNotFoundError:
            continue
        except (OSError, sqlite3.Error) as error:
            skipped.append(retained_residue_record(path, previous, info, str(error)))
    return removed, skipped


def delete_session(args, home, uuid, preview):
    now = args.now_epoch if args.now_epoch is not None else time.time()
    inventory = SessionInventory(home, now, args.inactive_days, args.handoff_root)
    if uuid not in inventory.rows:
        return {"status": "already_absent"}
    current = inventory.activity[uuid]
    if inventory.reasons[uuid] or current > preview["preview_last_activity_at"]:
        return {**retained("new_activity_or_protection_after_preview"), "last_activity_at": current,
                "reasons": inventory.reasons[uuid]}
    original = inventory.original_paths[uuid]
    if not native_rollout_is_scoped(home, uuid, original):
        return retained("unverifiable_rollout_path")
    env = {**os.environ, "CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(home)}
    executable = shutil.which(args.codex_bin)
    if not executable:
        return {**retained("native_delete_failed"), "error": "Codex executable not found"}
    result = run(str(normalized(executable)), "--no-daemon", "delete", "--force", uuid,
                 env=env, cwd=home)
    if result.returncode:
        return {**retained("native_delete_failed"), "exit_code": result.returncode,
                "stderr": result.stderr.strip()}
    try:
        if not verify_absent(home, uuid):
            return retained("native_delete_incomplete")
    except (OSError, sqlite3.Error) as error:
        return {**retained("native_delete_incomplete"), "error": str(error)}
    removed, skipped = remove_residue(home, uuid, original)
    return {"status": "deleted", "original_rollout_path": original,
            "removed_residue": removed, "retained_residue": skipped}


def is_pending_residue(uuid, result):
    if (not re.fullmatch(UUID, uuid) or not isinstance(result, dict)
            or result.get("status") not in {"deleted", "residue_pending"}):
        return False
    entries = result.get("retained_residue")
    return isinstance(entries, list) and bool(entries) and all(
        isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in entries
    )


def pending_residue(previous, home):
    if previous.get("codex_home") != str(home):
        return {}
    pending = {}
    for uuid, result in previous.get("results", {}).items():
        if is_pending_residue(uuid, result):
            old_candidate = previous.get("candidates", {}).get(uuid, {})
            pending[uuid] = {**result, "original_rollout_path": result.get(
                "original_rollout_path", old_candidate.get("rollout_path"),
            )}
    return pending


def retry_residue(home, uuid, previous):
    pending_paths = {normalized(entry["path"]): entry for entry in previous["retained_residue"]}
    original = previous.get("original_rollout_path")
    if not native_rollout_is_scoped(home, uuid, original):
        original = None
    try:
        if not verify_absent(home, uuid):
            return {**previous, "status": "residue_pending", "residue_retry_error": "thread_reappeared"}
        removed, skipped = remove_residue(home, uuid, original, pending_paths=pending_paths)
        # An existing protected or unrecognized path is deliberately left pending.
        observed = set(removed) | {item["path"] for item in skipped}
        skipped.extend({**pending_paths[path], "reason": "unverified_residue_path"}
                       for path in sorted(pending_paths)
                       if str(path) not in observed and (path.exists() or path.is_symlink()))
    except (OSError, sqlite3.Error) as error:
        return {**previous, "status": "residue_pending", "residue_retry_error": str(error)}
    return {"status": "deleted", "original_rollout_path": original,
            "removed_residue": previous.get("removed_residue", []) + removed,
            "retained_residue": skipped}


def load_pending_homes(pending_file, latest):
    if pending_file.exists():
        homes = read_json(pending_file)
        if not isinstance(homes, dict) or any(
            not isinstance(entries, dict) or not all(
                is_pending_residue(uuid, result) for uuid, result in entries.items()
            ) for entries in homes.values()
        ):
            raise CleanupError("invalid pending-residue ledger")
        return homes
    if not latest.exists():
        return {}
    previous = read_json(latest)
    home = previous.get("codex_home")
    if not isinstance(home, str) or not Path(home).is_absolute():
        return {}
    # Legacy reports may lack an identity. Preserve the records for inspection
    # without attributing the old native deletion to whatever is on disk today.
    return {str(normalized(home)): pending_residue(previous, Path(home))}


def apply_sessions(args, home, now, auth, ledger):
    target = ledger / f"run-{time.time_ns()}.json"
    latest = ledger / "latest.json"
    pending_file = ledger / "pending-residues.json"
    with ledger_lock(ledger, "sessions", apply=True):
        inventory = SessionInventory(home, now, args.inactive_days, args.handoff_root)
        homes = load_pending_homes(pending_file, latest)
        pending = homes.setdefault(str(home), {})
        report = inventory.report()
        candidates = preview_candidates(args.from_preview, home) if args.from_preview else report["candidates"]
        selected = candidates.keys() if args.from_preview else candidates.keys() | pending.keys()
        report.update(status="partial", timestamp=iso_now(), requirement_id=args.requirement_id,
                      authorization_id=None, results={}, container_free_delta_bytes=0)
        if auth:
            report.update(auth)
        before = filesystem_free(home)
        atomic_json(pending_file, homes)
        atomic_json(target, report)
        partial = False
        for uuid in sorted(selected):
            try:
                if uuid in pending:
                    result = retry_residue(home, uuid, pending[uuid])
                else:
                    result = delete_session(args, home, uuid, candidates[uuid])
            except (OSError, sqlite3.Error, CleanupError) as error:
                result = {**retained("session_cleanup_failed"), "error": str(error)}
            if result["status"] in {"deleted", "residue_pending"}:
                if result["retained_residue"]:
                    pending[uuid] = result
                else:
                    pending.pop(uuid, None)
                atomic_json(pending_file, homes)
            report["results"][uuid] = result
            partial |= result.get("reason") in {
                "native_delete_failed", "native_delete_incomplete", "session_cleanup_failed",
            } or bool(result.get("retained_residue"))
            atomic_json(target, report)
            atomic_json(latest, report)
        report["status"] = "partial" if partial else "completed"
        report["container_free_delta_bytes"] = filesystem_free(home) - before
        atomic_json(target, report)
        atomic_json(latest, report)
        return report, int(partial)


def session_plist(args, home, ledger):
    script = Path(__file__).resolve()
    codex = Path(shutil.which(args.codex_bin) or args.codex_bin).expanduser().absolute()
    if not codex.is_file():
        raise CleanupError("cannot resolve the Codex executable for launchd")
    if not args.auth_record:
        raise CleanupError("launchd requires an explicit authorization record path")
    command = [sys.executable, str(script), "codex-sessions", "--apply", "--require-auth", "--json",
               "--codex-home", str(home), "--codex-bin", str(codex), "--ledger-dir", str(ledger),
               "--inactive-days", str(args.inactive_days), "--auth-record",
               str(normalized(args.auth_record))]
    if args.requirement_id:
        command.extend(["--requirement-id", args.requirement_id])
    for root in args.handoff_root:
        command.extend(["--handoff-root", str(normalized(root))])
    path = os.environ.get("PATH", os.defpath) + ":/usr/sbin:/sbin"
    label = args.label
    return {"Label": label, "ProgramArguments": command, "WorkingDirectory": str(script.parent),
            "StartCalendarInterval": {"Hour": args.hour, "Minute": args.minute},
            "EnvironmentVariables": {"PATH": path},
            "StandardOutPath": str(ledger / "launchd.stdout.log"),
            "StandardErrorPath": str(ledger / "launchd.stderr.log")}


def launchd(args, home, ledger):
    label = args.label
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", label):
        raise CleanupError("invalid launchd label")
    if not 0 <= args.hour <= 23 or not 0 <= args.minute <= 59:
        raise CleanupError("invalid launchd calendar time")
    path = normalized(args.plist_dir) / f"{label}.plist"
    payload = session_plist(args, home, ledger) if args.install_launchd else None
    report = {"label": label, "plist_path": str(path), "dry_run": args.dry_run}
    if args.dry_run:
        if payload:
            report["plist"] = payload
        return report, 0
    if sys.platform != "darwin":
        raise CleanupError("launchd management requires macOS")
    if symlinked(path):
        raise CleanupError("launchd plist path must not traverse symlinks")
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{label}"
    state = run("launchctl", "print", service)
    loaded = state.returncode == 0
    existing = path.read_bytes() if path.is_file() else None
    if args.launchd_status:
        report.update(installed=existing is not None, loaded=loaded,
                      launchctl_output=state.stdout if loaded else state.stderr)
        return report, 0
    if existing:
        configured = plistlib.loads(existing)
        program = configured.get("ProgramArguments", [])
        if configured.get("Label") != label or len(program) < 3 or (
            Path(program[1]).name != Path(__file__).name or program[2] != "codex-sessions"
        ):
            raise CleanupError("the plist is not owned by this cleanup skill")
    elif loaded:
        raise CleanupError("the launchd label is in use without a managed plist")
    if args.uninstall_launchd:
        if loaded:
            checked("launchctl", "bootout", service)
        path.unlink(missing_ok=True)
        return {**report, "installed": False, "loaded": False}, 0

    new = plistlib.dumps(payload)
    if existing == new and loaded:
        return {**report, "installed": True, "loaded": True}, 0
    if loaded:
        checked("launchctl", "bootout", service)
    ledger.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        atomic_bytes(path, new)
        checked("launchctl", "bootstrap", domain, path)
    except (OSError, CleanupError):
        if existing:
            atomic_bytes(path, existing)
            if loaded:
                checked("launchctl", "bootstrap", domain, path)
        else:
            path.unlink(missing_ok=True)
        raise
    return {**report, "installed": True, "loaded": True}, 0


def atomic_bytes(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def run_sessions(args):
    home = Path(args.codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    ledger = Path(args.ledger_dir or state_home() / "post-close-cleanup/codex-sessions").expanduser().resolve()
    if args.inactive_days < 1:
        raise CleanupError("inactive days must be positive")
    if intersects(home, ledger):
        raise CleanupError("session ledger must be outside the Codex home")
    if args.install_launchd or args.uninstall_launchd or args.launchd_status:
        return launchd(args, home, ledger)
    if args.dry_run:
        raise CleanupError("--dry-run is for launchd management")
    now = args.now_epoch if args.now_epoch is not None else time.time()
    if not math.isfinite(now) or now <= 0:
        raise CleanupError("current time must be a positive finite epoch")
    if args.apply:
        if args.preview_out:
            raise CleanupError("--preview-out requires preview mode")
        auth = authorization(args)
        if args.require_auth and not auth:
            return {"status": "retained", "reason": "authorization_required",
                    "requirement_id": args.requirement_id, "authorization_id": None}, 1
        return apply_sessions(args, home, now, auth, ledger)
    inventory = SessionInventory(home, now, args.inactive_days, args.handoff_root)
    report = inventory.report()
    if args.preview_out:
        output = normalized(args.preview_out)
        if intersects(home, output) or output.exists() or symlinked(output):
            raise CleanupError("preview output must be a new file outside the Codex home")
        atomic_json(output, report)
    return report, 0


def arg_parser():
    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    ticket = commands.add_parser("ticket", help="clean verified closed tickets", allow_abbrev=False)
    ticket.add_argument("--config", type=Path)
    ticket.add_argument("--json", action="store_true")
    mode = ticket.add_mutually_exclusive_group()
    mode.add_argument("--apply", dest="apply", action="store_true")
    mode.add_argument("--preview", dest="apply", action="store_false")
    ticket.add_argument("--issue", type=int, action="append", default=[])
    ticket.add_argument("--reconcile", action="store_true")
    ticket.add_argument("--repo")
    ticket.add_argument("--repo-root")
    ticket.add_argument("--worktree-root", action="append", default=[])
    ticket.add_argument("--evidence-root", action="append", default=[])
    ticket.add_argument("--ledger-dir")
    ticket.add_argument("--protected-path", action="append", default=[])
    ticket.add_argument("--protected-glob", action="append", default=[])
    ticket.add_argument("--launchd-dir", action="append")
    ticket.add_argument("--archive-manifest")
    ticket.add_argument("--dedupe-min-bytes", type=int, default=65536)
    ticket.add_argument("--issue-fixtures")
    ticket.add_argument("--gh-bin", default=os.environ.get("POST_CLOSE_CLEANUP_GH_BIN", "gh"))
    ticket.add_argument("--host-label", default=socket.gethostname().split(".")[0])
    ticket.add_argument("--comment-footer")
    ticket.add_argument("--no-writeback", action="store_true")
    ticket.set_defaults(apply=False)
    sessions = commands.add_parser("codex-sessions", help="inspect inactive local Codex sessions", allow_abbrev=False)
    sessions.add_argument("--config", type=Path)
    sessions.add_argument("--json", action="store_true")
    sessions.add_argument("--codex-home")
    sessions.add_argument("--handoff-root", action="append", default=[])
    sessions.add_argument("--inactive-days", type=int, default=15)
    sessions.add_argument("--now-epoch", type=float)
    sessions.add_argument("--codex-bin", default="codex")
    sessions.add_argument("--ledger-dir")
    sessions.add_argument("--requirement-id")
    sessions.add_argument("--auth-record")
    sessions.add_argument("--require-auth", action="store_true")
    sessions.add_argument("--from-preview")
    sessions.add_argument("--preview-out")
    session_mode = sessions.add_mutually_exclusive_group()
    session_mode.add_argument("--apply", dest="apply", action="store_true")
    session_mode.add_argument("--preview", dest="apply", action="store_false")
    session_mode.add_argument("--install-launchd", action="store_true")
    session_mode.add_argument("--uninstall-launchd", action="store_true")
    session_mode.add_argument("--launchd-status", action="store_true")
    sessions.set_defaults(apply=False)
    sessions.add_argument("--plist-dir", default=str(Path.home() / "Library/LaunchAgents"))
    sessions.add_argument("--label", default="io.agent-harness.post-close-cleanup.codex-sessions")
    sessions.add_argument("--hour", type=int, default=4)
    sessions.add_argument("--minute", type=int, default=15)
    sessions.add_argument("--dry-run", action="store_true")
    return parser, {"ticket": ticket, "codex-sessions": sessions}


def parse_args(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser, commands = arg_parser()
    args = parser.parse_args(argv)
    if not args.config:
        return args
    config = read_json(args.config)
    if not isinstance(config, dict):
        raise CleanupError("config must be a JSON object")
    cli_only = {"help", "config", "apply", "install_launchd", "uninstall_launchd",
                "launchd_status", "dry_run"}
    actions = {action.dest: action for action in commands[args.command]._actions
               if action.dest not in cli_only}
    opts = {arg.partition("=")[0] for arg in argv if arg.startswith("--")}
    for key, value in config.items():
        action = actions.get(key)
        if action is None:
            raise CleanupError(f"unsupported config key: {key}")
        if opts.intersection(action.option_strings):
            continue
        if action.nargs == 0:
            valid = isinstance(value, bool)
        elif isinstance(action, argparse._AppendAction):
            expected = action.type or str
            valid = isinstance(value, list) and all(type(item) is expected for item in value)
        elif action.type is float:
            valid = type(value) in {int, float}
        else:
            valid = type(value) is (action.type or str)
        if not valid:
            raise CleanupError(f"invalid config value for {key}")
        setattr(args, key, value)
    return args


def run_tickets(args):
    if not args.issue and not args.reconcile:
        raise CleanupError("ticket requires --issue or --reconcile")
    if args.dedupe_min_bytes < 0:
        raise CleanupError("dedupe threshold must be nonnegative")
    if any(number < 1 for number in args.issue):
        raise CleanupError("issue numbers must be positive")
    if args.launchd_dir is None:
        args.launchd_dir = [Path.home() / "Library/LaunchAgents"] if sys.platform == "darwin" else []
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.host_label):
        raise CleanupError("host label must contain letters, digits, dots, underscores, or hyphens")
    worker = TicketCleanup(args)
    reports = []
    for issue in worker.issues():
        try:
            reports.append(worker.process(issue))
        except (CleanupError, OSError, ValueError) as error:
            reports.append({"issue": issue, "status": "partial", "error": str(error)})
    return {"tickets": reports}, int(any(report["status"] == "partial" for report in reports))


def main():
    try:
        args = parse_args()
        report, code = run_tickets(args) if args.command == "ticket" else run_sessions(args)
    except UsageError as error:
        report, code = {"error": str(error)}, 2
    except (CleanupError, OSError, ValueError) as error:
        report, code = {"error": str(error)}, 1
    if "--json" in sys.argv or "args" in locals() and args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    elif "plist" in report:
        sys.stdout.buffer.write(plistlib.dumps(report["plist"]))
    elif "error" in report:
        print(report["error"], file=sys.stderr)
    elif "tickets" in report:
        for ticket in report["tickets"]:
            print(f"Issue #{ticket['issue']} — {ticket['status']} "
                  f"({len(ticket.get('paths', {}))} paths)")
            for path, state in ticket.get("paths", {}).items():
                print(f"  {state['status']}  {path}  {state.get('reason', '')}")
    elif "candidates" in report:
        print(f"Sessions — {len(report['candidates'])} candidates, {len(report['retained'])} retained")
        for uuid, result in report.get("results", {}).items():
            print(f"  {uuid}  {result['status']}  {result.get('reason', '')}")
    else:
        for key, value in report.items():
            print(f"{key.replace('_', ' ')}  {value}")
    return code


if __name__ == "__main__":
    sys.exit(main())
