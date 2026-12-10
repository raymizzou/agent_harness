import hashlib
import json
import os
from pathlib import Path
import plistlib
import select
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "skills/post-close-cleanup/scripts/post_close_cleanup.py"


def cli(*args, env=None, code=0):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True,
        text=True, env=env,
    )
    assert result.returncode == code, result.stderr or result.stdout
    return result.stdout


def git(directory, *args):
    result = subprocess.run(
        ["git", "-C", str(directory), *map(str, args)],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def write_json(path, data):
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def tickets(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "example@example.invalid")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "source.txt").write_text("tracked source")
    (repo / ".gitignore").write_text("*.sqlite3\n.venv/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    roots = {}
    for name in ("worktree", "evidence", "ledger", "launchd", "fixtures"):
        roots[name] = tmp_path / name
        roots[name].mkdir()
    args = ["ticket", "--repo", "acme/widget", "--repo-root", repo,
            "--worktree-root", roots["worktree"], "--evidence-root", roots["evidence"],
            "--ledger-dir", roots["ledger"], "--launchd-dir", roots["launchd"],
            "--issue-fixtures", roots["fixtures"], "--json"]
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "title": "Sample",
        "body": "## Acceptance\n- [x] Verified behavior\n", "comments": [],
    })
    return repo, roots, args


def ticket_ledger(roots, number=42):
    return json.loads((roots["ledger"] / f"issue-{number}.json").read_text())


def add_worktree(repo, directory, branch):
    git(repo, "worktree", "add", "-b", branch, directory)
    return directory


def test_ticket_locates_and_cleans_idle_worktrees_and_copies_preserving_shared_parent(tickets):
    repo, roots, args = tickets
    wt = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    shared = roots["evidence"] / "task42-report"
    names = ["accept-01", "accept-02", "deploy-live", "issue99-work"]
    for name in names:
        (shared / name).mkdir(parents=True)
        (shared / name / "source.txt").write_text("tracked source")
    (roots["launchd"] / "service.plist").write_bytes(
        plistlib.dumps({"WorkingDirectory": str(shared / "deploy-live")}),
    )

    cli(*args, "--issue", 42)
    assert wt.is_dir() and all((shared / name).is_dir() for name in names)
    assert not list(roots["ledger"].iterdir())

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not wt.exists() and str(wt) not in git(repo, "worktree", "list", "--porcelain")
    assert git(repo, "branch", "--list", "issue42-source")
    assert sorted(p.name for p in shared.iterdir()) == ["deploy-live", "issue99-work"]
    paths = ticket_ledger(roots)["paths"]
    assert paths[str(wt)]["status"] == "freed"
    assert paths[str(shared)]["reason"] == "contains_retained_children"
    assert paths[str(shared / "deploy-live")]["reason"] == "active_or_service_referenced"
    assert paths[str(shared / "issue99-work")]["reason"] == "different_issue"


def test_ticket_retains_dirty_unmerged_ignored_protected_and_premature_close(tickets):
    repo, roots, args = tickets
    base = roots["worktree"]
    dirty = add_worktree(repo, base / "issue42-dirty", "issue42-dirty")
    (dirty / "source.txt").write_text("uncommitted")
    (dirty / "untracked.txt").write_text("untracked")
    unmerged = add_worktree(repo, base / "issue42-unmerged", "issue42-unmerged")
    git(unmerged, "commit", "--allow-empty", "-m", "unpublished work")
    ignored = add_worktree(repo, base / "issue42-ignored", "issue42-ignored")
    (ignored / "private.sqlite3").write_bytes(b"data")
    release = base / "issue42-release"
    (release / "build").mkdir(parents=True)
    premature = add_worktree(repo, base / "issue43-source", "issue43-source")
    write_json(roots["fixtures"] / "43.json", {
        "number": 43, "state": "CLOSED",
        "body": "## Acceptance\n- [x] One\n- [ ] Two",
        "comments": [{"body": "Acceptance one: PASS"}],
    })

    cli(*args, "--issue", 42, "--issue", 43, "--protected-path", release,
        "--apply", "--no-writeback")
    paths = ticket_ledger(roots)["paths"]
    assert {str(p): paths[str(p)]["reason"] for p in (dirty, unmerged, ignored, release)} == {
        str(dirty): "dirty_or_untracked_worktree",
        str(unmerged): "unmerged_unique_commits",
        str(ignored): "protected_or_unknown_ignored_files",
        str(release): "protected_path",
    }
    assert all(p.is_dir() for p in (dirty, unmerged, ignored, release, premature))
    assert ticket_ledger(roots)["reclaimed_logical_bytes"] == 0
    assert ticket_ledger(roots, 43)["paths"][str(premature)]["reason"] == (
        "acceptance_incomplete_or_premature_close"
    )


def test_ticket_preserves_fixed_path_html_sole_evidence_databases_and_apfs_dedupes(tickets):
    _, roots, args = tickets
    evidence = roots["evidence"] / "issue42-evidence"
    evidence.mkdir()
    snapshot = evidence / "acceptance.html"
    snapshot.write_text("<h1>Acceptance</h1>")
    sole = evidence / "result.txt"
    sole.write_text("the only readable result")
    database = evidence / "ledger.sqlite3"
    database.write_bytes(b"database fixture")
    waiting = evidence / "stage-home"
    waiting.mkdir()
    (waiting / "staged.txt").write_text("awaiting archive")
    write_json(evidence / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(waiting)],
        "requires_archive": {str(waiting): str(evidence / "missing.tar")},
    })
    (evidence / "HANDOVER.md").write_text(f"Evidence: `{snapshot}`\n")
    content = b"x" * (128 * 1024)
    first, second = (evidence / name for name in ("copy-a.bin", "copy-b.bin"))
    small = evidence / "small.bin"
    small.write_bytes(b"small")
    for path in (first, second):
        path.write_bytes(content)
        os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    before = {p: p.stat() for p in (first, second, small, snapshot, sole, database)}

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    report = ticket_ledger(roots)
    assert snapshot.read_text() == "<h1>Acceptance</h1>"
    assert sole.read_text() == "the only readable result"
    assert database.read_bytes() == b"database fixture"
    assert waiting.is_dir()
    assert report["paths"][str(waiting)]["reason"] == "archive_recovery_unverified"
    assert small.stat().st_ino == before[small].st_ino
    assert all(p.stat().st_ino == before[p].st_ino for p in (snapshot, sole, database))
    for path in (first, second):
        assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(content).digest()
        assert path.stat().st_mtime_ns == before[path].st_mtime_ns
    if sys.platform == "darwin":
        mount = subprocess.check_output(["df", "-P", evidence], text=True).splitlines()[-1].split(maxsplit=5)[-1]
        info = plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", mount]))
        if info.get("FilesystemType") == "apfs":
            assert report["deduped_logical_bytes"] == len(content)
            assert list(report["deduped_files"]) == [str(second)]
            assert second.stat().st_ino != before[second].st_ino
            cli(*args, "--issue", 42, "--apply", "--no-writeback")
            assert ticket_ledger(roots)["deduped_logical_bytes"] == 0


def executable(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + source)
    path.chmod(0o755)
    return path


def test_ticket_writeback_replay_idempotency_partial_failure_and_reconcile(tickets, tmp_path):
    repo, roots, args = tickets
    wt = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    blocked = add_worktree(repo, roots["worktree"] / "issue42-blocked", "issue42-blocked")
    marker = tmp_path / "removal-blocked"
    marker.touch()
    git_stub = executable(tmp_path / "bin/git", f"""
from pathlib import Path
import os
import sys

args = sys.argv[1:]
if args[-3:] == ["worktree", "remove", {str(blocked)!r}] and Path({str(marker)!r}).exists():
    sys.exit("temporary fixture failure")
os.execv({shutil.which('git')!r}, ["git", *args])
""")
    env = {**os.environ, "PATH": str(git_stub.parent) + os.pathsep + os.environ["PATH"]}
    fixture = roots["fixtures"] / "42.json"
    index = args.index("--issue-fixtures")
    del args[index:index + 2]
    parent = roots["evidence"] / "issue42-record"
    parent.mkdir()
    missing = parent / "stage-home"
    write_json(parent / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(wt), str(missing)],
    })
    store = write_json(tmp_path / "comments.json", [])
    offline = tmp_path / "offline"
    offline.touch()
    gh = executable(tmp_path / "bin/gh", f"""
import json
from pathlib import Path
import sys

args = sys.argv[1:]
store = Path({str(store)!r})
comments = json.loads(store.read_text())
with Path({str(tmp_path / 'calls')!r}).open("a") as log:
    log.write(json.dumps(args[:4]) + "\\n")
if args[:2] == ["issue", "view"]:
    issue = json.loads(Path({str(fixture)!r}).read_text())
    issue["comments"] = comments
    print(json.dumps(issue))
elif "--paginate" in args:
    print(json.dumps(comments[:1]))
    print(json.dumps(comments[1:]))
elif "--method" not in args:
    print(json.dumps(comments[0]))
else:
    if Path({str(offline)!r}).exists():
        sys.exit("offline")
    body = args[-1].removeprefix("body=")
    comment = {{"id": 104, "body": body, "html_url": "https://example.invalid/issues/42#issuecomment-104"}}
    if "POST" in args:
        comments.append(comment)
    else:
        comments[0] = comment
    store.write_text(json.dumps(comments))
    print(json.dumps(comment))
""")
    apply_args = ["--apply", "--gh-bin", gh, "--host-label", "test-host"]
    cli(*args, *apply_args, "--issue", 42, "--comment-footer", "Example attribution", env=env, code=1)
    prior = ticket_ledger(roots)
    assert not wt.exists()
    assert prior["paths"][str(wt)]["status"] == "freed"
    assert prior["writeback_pending"] is True
    assert blocked.is_dir() and prior["paths"][str(blocked)]["status"] == "failed"
    assert prior["paths"][str(missing)]["reason"] == "unknown_missing_without_freed_record"
    offline.unlink()

    cli(*args, *apply_args, "--reconcile", "--comment-footer", "Example attribution", env=env, code=1)
    failed_comment, = json.loads(store.read_text())
    assert str(blocked) in failed_comment["body"] and "temporary fixture failure" in failed_comment["body"]
    marker.unlink()
    cli(*args, *apply_args, "--reconcile", "--comment-footer", "Example attribution", env=env)
    report = ticket_ledger(roots)
    assert report["status"] == "completed"
    assert report["paths"][str(wt)]["status"] == "already_freed"
    assert not blocked.exists() and report["paths"][str(blocked)]["status"] == "freed"
    assert report["writeback_comment_url"].endswith("#issuecomment-104")
    assert report["paths"][str(missing)]["status"] == "retained"
    comment, = json.loads(store.read_text())
    assert comment["body"].startswith("<!-- post-close-cleanup:host=test-host:issue=42 -->")
    for text in ("acme/widget", "#42", "test-host", "Reclaimed logical bytes",
                 "unknown_missing_without_freed_record", str(wt)):
        assert text in comment["body"]
    assert comment["body"].endswith("Example attribution")

    cli(*args, "--issue", 42, "--apply", "--gh-bin", gh, "--host-label", "test-host",
        "--comment-footer", "Updated attribution")
    updated, = json.loads(store.read_text())
    assert updated["id"] == comment["id"]
    assert updated["body"].endswith("Updated attribution")
    cli(*args, "--issue", 42, "--apply", "--gh-bin", gh, "--host-label", "test-host",
        "--comment-footer", "Updated attribution")
    assert json.loads(store.read_text()) == [updated]
    mutations = [call[2] for call in map(json.loads, (tmp_path / "calls").read_text().splitlines())
                 if "--method" in call]
    assert mutations == ["POST", "POST", "PATCH", "PATCH"]


NOW = 1_800_000_000
DAY = 86400


def uid(number):
    return f"12345678-1234-1234-1234-{number:012d}"


def sql(database, schema, rows=()):
    with sqlite3.connect(database) as db:
        db.execute(schema)
        for statement, values in rows:
            db.execute(statement, values)


def threads(home, rows):
    sql(home / "state_5.sqlite", """
        CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER,
        updated_at INTEGER, recency_at INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER,
        recency_at_ms INTEGER, is_pinned INTEGER, source TEXT, thread_source TEXT,
        attached_thread_parent_id TEXT)
        """, [("INSERT INTO threads (id, created_at, rollout_path, is_pinned, source, "
              "attached_thread_parent_id) VALUES (?, ?, ?, ?, ?, ?)", row) for row in rows])


def thread(number, created=NOW - 25 * DAY, rollout=None, pinned=0, source=None, parent=None):
    return uid(number), created, str(rollout) if rollout else None, pinned, source, parent


def session_cli(home, *args, code=0):
    return json.loads(cli("codex-sessions", "--codex-home", home, "--now-epoch", NOW,
                          "--json", *args, code=code))


def test_codex_sessions_15_full_days_activity_boundary(tmp_path):
    home = tmp_path / "codex"
    rollouts = home / "sessions/2000/01/01"
    rollouts.mkdir(parents=True)
    old = NOW - 60 * DAY
    compressed = rollouts / f"rollout-t-{uid(4)}.jsonl.zst"
    compressed.touch()
    os.utime(compressed, (NOW - DAY, NOW - DAY))
    threads(home, [
        thread(1, NOW - 15 * DAY), thread(2, NOW - 15 * DAY - 1),
        thread(3, old), thread(4, old, Path(str(compressed).removesuffix(".zst"))),
        thread(5, old), thread(6, None), thread(7, "corrupt"), thread(8, old),
    ])
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("UPDATE threads SET recency_at_ms = ? WHERE id = ?", ((NOW - DAY) * 1000, uid(8)))
    sql(home / "thread_history_1.sqlite",
        "CREATE TABLE thread_turns(thread_id TEXT, started_at INTEGER, completed_at INTEGER)",
        [("INSERT INTO thread_turns VALUES (?, ?, ?)", (uid(3), old, NOW - DAY))])
    write_json(home / ".codex-global-state.json", {
        "thread-user-activity-times-v1": {uid(5): (NOW - DAY) * 1000},
    })
    before = {path: path.read_bytes() for path in home.iterdir() if path.is_file()}
    result = session_cli(home)
    assert set(result["candidates"]) == {uid(2)}
    assert result["candidates"][uid(2)]["preview_last_activity_at"] == NOW - 15 * DAY - 1
    assert result["retained"][uid(1)]["last_activity_at"] == NOW - 15 * DAY
    for number in (3, 4, 5, 8):
        assert result["retained"][uid(number)]["last_activity_at"] == NOW - DAY
        assert "within_retention_window" in result["retained"][uid(number)]["reasons"]
    for number in (6, 7):
        assert "unverifiable_last_activity" in result["retained"][uid(number)]["reasons"]
    assert {path: path.read_bytes() for path in home.iterdir() if path.is_file()} == before


def test_codex_sessions_retains_running_pinned_queued_goals_handoffs_and_ancestors(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    threads(home, [thread(i, parent=uid(10) if i == 9 else None,
                          pinned=1 if i == 11 else 0) for i in range(1, 13)])
    sql(home / "state_5.sqlite",
        "CREATE TABLE thread_spawn_edges (child_thread_id TEXT, parent_thread_id TEXT)",
        [("INSERT INTO thread_spawn_edges VALUES (?, ?)", (uid(1), uid(9)))])
    locks = home / "thread-writer-locks"
    locks.mkdir()
    (locks / f"{uid(1)}.lock").touch()
    sql(home / ".codex-global-state.sqlite", "CREATE TABLE settings (key TEXT, value TEXT)", [
        ("INSERT INTO settings VALUES (?, ?)", ("pinned-thread-ids", json.dumps([uid(2)]))),
        ("INSERT INTO settings VALUES (?, ?)",
         ("unified-sidebar-pinned-order-v1", json.dumps([f"codex:thread:local:{uid(3)}"]))),
    ])
    sql(home / "queue_1.sqlite", "CREATE TABLE queued_items (thread_id TEXT)", [
        ("INSERT INTO queued_items VALUES (?)", (uid(4),)),
    ])
    sql(home / "goals_1.sqlite", "CREATE TABLE thread_goals (thread_id TEXT, status TEXT)", [
        ("INSERT INTO thread_goals VALUES (?, ?)", (uid(5), "active")),
        ("INSERT INTO thread_goals VALUES (?, ?)", (uid(6), "blocked")),
        ("INSERT INTO thread_goals VALUES (?, ?)", (uid(12), "complete")),
    ])
    handoffs = tmp_path / "handoffs"
    handoffs.mkdir()
    (handoffs / "HANDOVER.md").write_text(f"Resume {uid(7)}")
    write_json(home / ".codex-global-state.json", {"queued-follow-ups": {uid(8): ["follow up"]}})

    result = session_cli(home, "--handoff-root", handoffs)
    assert set(result["candidates"]) == {uid(12)}
    expected = {
        1: "running", 2: "pinned", 3: "pinned", 4: "queued_operation",
        5: "incomplete_goal", 6: "incomplete_goal", 7: "handoff_referenced",
        8: "queued_operation", 9: f"ancestor_of_retained:{uid(1)}",
        10: f"ancestor_of_retained:{uid(1)}", 11: "pinned",
    }
    for number, reason in expected.items():
        assert reason in result["retained"][uid(number)]["reasons"]
    result = session_cli(home, "--handoff-root", handoffs / "unreadable")
    assert not result["candidates"]
    assert "unverifiable_handoff_reference" in result["retained"][uid(12)]["reasons"]

    (home / ".codex-global-state.json").write_text("{")
    corrupt = session_cli(home, "--handoff-root", handoffs)
    assert not corrupt["candidates"]
    assert "unverifiable_pin_state" in corrupt["retained"][uid(12)]["reasons"]


def native_codex_smoke(tmp_path):
    codex = shutil.which("codex")
    if codex is None:
        return False
    zstd = shutil.which("zstd")
    assert zstd, "native integration requires zstd to build the compressed fixture"
    native_home = tmp_path / "native-codex"
    native_home.mkdir()
    workspace = tmp_path / "native-workspace"
    workspace.mkdir()
    fixture_bin = tmp_path / "native-bin"
    fixture_bin.mkdir()
    if node := shutil.which("node"):
        (fixture_bin / "node").symlink_to(node)
    env = {**os.environ, "CODEX_HOME": str(native_home), "HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path / "config"),
           "XDG_STATE_HOME": str(tmp_path / "state"),
           "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "PATH": os.pathsep.join((str(fixture_bin), "/usr/bin", "/bin", "/usr/sbin", "/sbin"))}
    for key in ("CODEX_SQLITE_HOME", "CODEX_API_KEY", "OPENAI_API_KEY"):
        env.pop(key, None)
    pending = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"clientInfo": {"name": "fixture", "version": "1.0.0"}}},
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "thread/list", "params": {}},
    ]
    responses = []
    with subprocess.Popen(
        [codex, "--no-daemon", "app-server"], cwd=workspace, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as server:
        try:
            assert server.stdin is not None and server.stdout is not None
            server.stdin.write(b"".join((json.dumps(message) + "\n").encode() for message in pending))
            server.stdin.flush()
            pending_bytes = b""
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not any(r.get("id") == 2 for r in responses):
                if not select.select([server.stdout], [], [], 0.1)[0]:
                    continue
                chunk = os.read(server.stdout.fileno(), 65536)
                if not chunk:
                    break
                pending_bytes += chunk
                while b"\n" in pending_bytes:
                    line, pending_bytes = pending_bytes.split(b"\n", 1)
                    responses.append(json.loads(line))
        finally:
            try:
                _, stderr = server.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                _, stderr = server.communicate(timeout=10)
    assert any(r.get("id") == 2 and "result" in r for r in responses), (responses, stderr)
    assert (native_home / "state_5.sqlite").is_file(), stderr
    uuid = uid(50)
    base = native_home / "sessions/2020/01/01"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"rollout-2020-01-01T00-00-00-{uuid}.jsonl"
    compressed = Path(f"{path}.zst")
    metadata = {"timestamp": "2020-01-01T00:00:00.000Z", "type": "session_meta",
                "payload": {"id": uuid, "timestamp": "2020-01-01T00:00:00.000Z",
                            "cwd": str(workspace), "originator": "codex_cli_rs",
                            "cli_version": "0.174.0", "source": "cli", "model_provider": "openai"}}
    subprocess.run([zstd, "-q", "-o", compressed], input=(json.dumps(metadata) + "\n").encode(),
                   check=True, cwd=workspace, env=env)
    os.utime(compressed, (NOW - 60 * DAY, NOW - 60 * DAY))
    with sqlite3.connect(native_home / "state_5.sqlite") as db:
        values = {
            "id": uuid, "rollout_path": str(path), "created_at": NOW - 60 * DAY,
            "updated_at": NOW - 60 * DAY, "source": "cli", "model_provider": "openai",
            "cwd": str(workspace), "title": "Synthetic session", "sandbox_policy": '{"type":"read-only"}',
            "approval_mode": "never", "cli_version": "0.174.0",
            "first_user_message": "A test fixture",
        }
        for _, name, sqltype, required, default, _ in db.execute("PRAGMA table_info(threads)"):
            if name not in values and required and default is None:
                values[name] = 0 if "INT" in sqltype.upper() else ""
        cols = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        db.execute(f"INSERT INTO threads ({cols}) VALUES ({placeholders})", tuple(values.values()))
    result = json.loads(cli("codex-sessions", "--codex-home", native_home, "--apply",
                            "--codex-bin", codex, "--now-epoch", NOW, "--ledger-dir",
                            tmp_path / "native-ledger", "--json", env=env))
    assert result["results"].get(uuid, {}).get("status") == "deleted", result
    assert not compressed.exists()
    with sqlite3.connect(native_home / "state_5.sqlite") as db:
        assert not db.execute("SELECT 1 FROM threads WHERE id = ?", (uuid,)).fetchone()
    return True


def test_codex_sessions_apply_rechecks_activity_native_delete_failure_residue_cleanup_and_launchd(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    old = NOW - 25 * DAY
    residue = {}
    for number in range(1, 6):
        uuid = uid(number)
        paths = [
            home / f"sessions/2000/01/01/rollout-t-{uuid}.jsonl.zst",
            home / f"archived_sessions/rollout-t-{uuid}.jsonl.zst",
            home / f"shell_snapshots/{uuid}.one.sh",
            home / f"tui-thread-reference-capabilities/{uuid}",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            os.utime(path, (old, old))
        residue[number] = paths
    threads(home, [thread(i, rollout=Path(str(residue[i][0]).removesuffix(".zst"))) for i in (1, 2, 3, 5)])
    ledger = tmp_path / "ledger"
    calls = tmp_path / "native-calls"
    native = executable(tmp_path / "bin/codex", f"""
import os
from pathlib import Path
import sqlite3
import sys

assert sys.argv[1:4] == ["--no-daemon", "delete", "--force"]
uuid = sys.argv[4]
assert Path(os.environ["CODEX_HOME"]) == Path({str(home)!r})
with Path({str(calls)!r}).open("a") as output:
    output.write(uuid + "\\n")
if uuid == {uid(2)!r}:
    sys.exit(17)
if uuid == {uid(5)!r}:
    sys.exit(0)
with sqlite3.connect(Path(os.environ["CODEX_HOME"]) / "state_5.sqlite") as db:
    db.execute("DELETE FROM threads WHERE id = ?", (uuid,))
""")
    common = ["--codex-bin", native, "--ledger-dir", ledger,
              "--requirement-id", "REQ-101", "--require-auth"]
    denied = session_cli(home, *common, "--apply", code=1)
    assert denied["reason"] == "authorization_required"
    assert not calls.exists()
    assert not ledger.exists()

    snapshot = tmp_path / "snapshot.json"
    preview = session_cli(home, *common, "--preview-out", snapshot)
    assert set(preview["candidates"]) == {uid(1), uid(2), uid(3), uid(5)}
    assert json.loads(snapshot.read_text()) == preview
    auth = write_json(tmp_path / "auth.json", {
        "authorized": True, "authorization_id": "APPROVAL-23",
        "authorized_by": "operator", "authorized_at": "2025-01-01T00:00:00Z",
    })
    os.utime(residue[1][0], (NOW - DAY, NOW - DAY))
    result = session_cli(home, *common, "--apply", "--auth-record", auth,
                         "--from-preview", snapshot, code=1)
    assert result["requirement_id"] == "REQ-101"
    assert result["authorization_id"] == "APPROVAL-23"
    assert json.loads((ledger / "latest.json").read_text()) == result
    assert result["results"][uid(1)]["reason"] == "new_activity_or_protection_after_preview"
    assert result["results"][uid(2)]["reason"] == "native_delete_failed"
    assert result["results"][uid(2)]["exit_code"] == 17
    assert result["results"][uid(3)]["status"] == "deleted"
    assert result["results"][uid(5)]["reason"] == "native_delete_incomplete"
    assert calls.read_text().splitlines() == [uid(2), uid(3), uid(5)]
    assert all(path.is_file() for i in (1, 2, 4, 5) for path in residue[i])
    assert not any(path.exists() for path in residue[3])
    with sqlite3.connect(home / "state_5.sqlite") as db:
        assert {row[0] for row in db.execute("SELECT id FROM threads")} == {uid(1), uid(2), uid(5)}
    replay = session_cli(home, *common, "--apply", "--auth-record", auth,
                         "--from-preview", snapshot, code=1)
    assert replay["results"][uid(3)]["status"] == "already_absent"
    assert calls.read_text().splitlines().count(uid(3)) == 1

    plist_dir = tmp_path / "launchd"
    xml = cli("codex-sessions", "--codex-home", home, "--install-launchd", "--dry-run",
              "--plist-dir", plist_dir, "--auth-record", auth, "--hour", 5, "--minute", 30)
    plist = plistlib.loads(xml.encode())
    assert plist["StartCalendarInterval"] == {"Hour": 5, "Minute": 30}
    assert str(SCRIPT) in plist["ProgramArguments"]
    assert "codex-sessions" in plist["ProgramArguments"]
    assert "--apply" in plist["ProgramArguments"]
    assert "--require-auth" in plist["ProgramArguments"]
    assert not plist_dir.exists()
    native_codex_smoke(tmp_path)


def scan_d5_hygiene(paths, extra_forbidden=()):
    import re

    local_paths = (str(Path.home()) + "/", "/" + "Users" + "/")
    email = re.compile(r"(?i)(?<![\w.+-])[\w.+-]+@([\w.-]+\.[a-z]{2,})(?![\w.-])")
    extras = {word.strip().casefold() for word in extra_forbidden if word.strip()}
    for path, supplied in paths.items():
        content = path.read_text() if supplied is None else supplied
        assert not any(token in content for token in local_paths), f"Local path in {path}"
        assert not any(token in content.casefold() for token in extras), f"Private token in {path}"
        assert all(match[1].lower() == "example.invalid" for match in email.finditer(content)), (
            f"Email address in {path}"
        )
        assert all(line == line.rstrip() for line in content.splitlines()), f"Trailing whitespace in {path}"


def test_d5_public_repository_hygiene():
    wordlist = os.environ.get("D5_FORBIDDEN_WORDS_FILE")
    extras = Path(wordlist).expanduser().read_text().splitlines() if wordlist else ()
    skill = ROOT / "skills/post-close-cleanup"
    readme = ROOT / "README.md"
    diff = git(ROOT, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
               "--unified=0", "origin/main", "--", "README.md").splitlines()
    first_hunk = next((i for i, line in enumerate(diff) if line.startswith("@@ ")), len(diff))
    readme_additions = "\n".join(line[1:] for line in diff[first_hunk:] if line.startswith("+"))
    paths = {path: None for folder in (skill, Path(__file__).parent) for path in folder.rglob("*")
             if path.is_file() and path.suffix not in {".pyc", ".pyo"}}
    paths[readme] = readme_additions
    scan_d5_hygiene(paths, extras)
    assert (skill / "SKILL.md").is_file()
    assert (skill / "CHANGELOG.md").is_file()
    assert not list(skill.rglob("test_*.py"))
    assert os.access(SCRIPT, os.X_OK)
    assert "](skills/post-close-cleanup/SKILL.md)" in readme.read_text()
    git(ROOT, "diff", "--check")


@pytest.mark.parametrize("criteria,comments", [
    ("1. A\n2. B", ["验收 A：PASS"]),
    ("- A\n- B", ["验收 A：PASS"]),
    ("- A\n- B", ["验收尚未全部通过"]),
    ("- A\n- B", ["验收未全部通过"]),
    ("- A\n- B", ["Acceptance: not all acceptance passed"]),
    ("- A\n- B", ["验收 A：PASS", "验收 B：FAIL", "验收全部通过"]),
])
def test_ticket_requires_complete_nonnegated_acceptance(tickets, criteria, comments):
    repo, roots, args = tickets
    source = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")

    def issue(verdicts):
        write_json(roots["fixtures"] / "42.json", {
            "number": 42, "state": "CLOSED", "body": f"## Acceptance\n{criteria}",
            "comments": [{"body": value} for value in verdicts],
        })

    issue(comments)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert source.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue(["验收 A：PASS", "验收 B：N/A（纯文档改动无需部署）"])
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not source.exists()


def test_ticket_protects_paths_shared_with_another_ticket(tickets):
    _, roots, args = tickets
    parent = roots["evidence"] / "issue42-source"
    shared = parent / "shared-build"
    child = shared / "build"
    exclusive = parent / "build"
    other = roots["evidence"] / "issue43-task"
    for path in (child, exclusive, other):
        path.mkdir(parents=True)
    (child / "source.txt").write_text("tracked source")
    (exclusive / "source.txt").write_text("tracked source")
    write_json(parent / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(parent), str(shared), str(child)],
    })
    write_json(other / "STATE.json", {
        "issue_number": 43, "issue_state": "OPEN", "registered_paths": [str(shared)],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    paths = ticket_ledger(roots)["paths"]
    assert paths[str(parent)]["reason"] == "contains_retained_children"
    assert paths[str(shared)]["reason"] == paths[str(child)]["reason"] == "different_issue"
    assert child.is_dir() and not exclusive.exists()


@pytest.mark.parametrize("protection", ["archive_recovery_unverified", "pending_followup"])
def test_ticket_propagates_subtree_protection_to_registered_children(tickets, protection):
    _, roots, args = tickets
    parent = roots["evidence"] / "issue42-task"
    stage = parent / "stage-home"
    child = stage / "build"
    sibling = parent / "dist"
    child.mkdir(parents=True)
    sibling.mkdir()
    (child / "source.txt").write_text("tracked source")
    (sibling / "source.txt").write_text("tracked source")
    record = {"issue_number": 42, "registered_paths": [str(stage), str(child)]}
    if protection == "pending_followup":
        write_json(stage / "STATE.json", {"issue_number": 42, "pending_followup": True})
    else:
        record["requires_archive"] = {str(stage): str(parent / "absent.tar.zst")}
    write_json(parent / "STATE.json", record)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    paths = ticket_ledger(roots)["paths"]
    assert paths[str(stage)]["reason"] == paths[str(child)]["reason"] == protection
    assert child.is_dir() and not sibling.exists()


def test_ticket_requires_provenance_for_ordinary_artifacts(tickets):
    _, roots, args = tickets
    parent = roots["evidence"] / "issue42-task"
    names = ("test-run-1", "stage-home", "build", "dist", "accept-01", "rerun-01")
    for name in names:
        directory = parent / name
        directory.mkdir(parents=True)
        (directory / "observation.json").write_text(f"unique result from {name}")
    matches_git = parent / "accept-02"
    declared = parent / "test-run-2"
    mirrored = parent / "rerun-02"
    for path in (matches_git, declared, mirrored):
        path.mkdir()
    (matches_git / "source.txt").write_text("tracked source")
    (declared / "synthetic-output.json").write_text("explicitly disposable")
    (mirrored / "observation.json").write_text("replicated result")
    backup = parent / "retained-copy.json"
    backup.write_text("replicated result")
    write_json(parent / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(parent)],
        "disposable_paths": [str(declared)],
        "evidence_paths": [str(backup)],
    })

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    paths = ticket_ledger(roots)["paths"]
    for name in names:
        output = parent / name / "observation.json"
        assert output.is_file()
        assert paths[str(output)]["reason"] == "sole_or_unverified_evidence"
    assert not any(path.exists() for path in (matches_git, declared, mirrored))
    assert backup.read_text() == "replicated result"


@pytest.mark.parametrize("condition", [
    "missing", "bad-checksum", "corrupt-archive", "verified", "compressed-non-tar",
    "later-file", "changed-file", "symlink",
])
def test_ticket_verifies_archive_before_releasing_staged_output(tickets, tmp_path, condition):
    import tarfile

    _, roots, args = tickets
    parent = roots["evidence"] / "issue42-task"
    stage = parent / "stage-home"
    stage.mkdir(parents=True)
    payload = stage / "observation.json"
    payload.write_text("unique archived result")
    archive = parent / "observations.tar.zst"
    checksum = Path(f"{archive}.sha256")
    if condition in {"bad-checksum", "verified", "compressed-non-tar", "later-file", "changed-file", "symlink"}:
        zstd = shutil.which("zstd")
        if zstd is None:
            pytest.skip("zstd is required to produce the compressed archive fixture")
        raw = tmp_path / "observations.tar"
        if condition == "compressed-non-tar":
            raw.write_bytes(b"this is a compressed payload, not a tar archive")
        else:
            with tarfile.open(raw, "w") as output:
                output.add(payload, arcname=f"./{stage.name}/{payload.name}")
        subprocess.run([zstd, "-q", "-o", archive, raw], check=True)
    elif condition == "corrupt-archive":
        archive.write_bytes(b"this is neither a tar archive nor a compressed frame")
    if condition == "later-file":
        (stage / "final.json").write_text("new result after archiving")
    elif condition == "changed-file":
        payload.write_text("edited archived result")
    elif condition == "symlink":
        (stage / "linked.json").symlink_to(payload)
    if archive.exists():
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksum.write_text(("0" * 64 if condition == "bad-checksum" else digest) + "\n")
    write_json(parent / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(stage)],
        "requires_archive": {str(stage): str(archive)},
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    status = ticket_ledger(roots)["paths"][str(stage)]
    if condition == "verified":
        assert status["status"] == "freed" and not stage.exists()
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == checksum.read_text().strip()
    else:
        assert status["reason"] == "archive_recovery_unverified"
        assert payload.read_text() == ("edited archived result" if condition == "changed-file"
                                       else "unique archived result")
        if condition == "later-file":
            assert (stage / "final.json").read_text() == "new result after archiving"
        if condition == "symlink":
            assert (stage / "linked.json").is_symlink()


@pytest.mark.parametrize("quoted", [False, True])
def test_ticket_preserves_launchagent_paths_embedded_in_shell_commands(tickets, quoted):
    import shlex

    _, roots, args = tickets
    target = roots["evidence"] / "issue42-task" / ("build two" if quoted else "build")
    target.mkdir(parents=True)
    script = target / "run.sh"
    (target / "source.txt").write_text("tracked source")
    write_json(target.parent / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(target)], "disposable_paths": [str(target)],
    })
    command = f"exec {shlex.quote(str(script)) if quoted else script} --flag"
    (roots["launchd"] / "service.plist").write_bytes(
        plistlib.dumps({"ProgramArguments": ["/bin/sh", "-c", command]}),
    )
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert ticket_ledger(roots)["paths"][str(target)]["reason"] == "active_or_service_referenced"
    assert target.is_dir()


def test_ticket_does_not_treat_versioned_source_directories_as_issues(tickets):
    repo, roots, args = tickets
    version = repo / "api/v2"
    version.mkdir(parents=True)
    (version / "service.py").write_text("# tracked")
    git(repo, "add", "api")
    git(repo, "commit", "-m", "Add versioned source")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    preview = json.loads(cli(*args, "--reconcile", "--no-writeback"))
    assert [ticket["issue"] for ticket in preview["tickets"]] == [42]
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()
    assert json.loads(cli(*args, "--reconcile", "--no-writeback"))["tickets"] == []


def test_ticket_requires_remote_ref_evidence_for_worktree_removal(tickets):
    repo, roots, args = tickets
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["paths"][str(worktree)]["reason"] == "unmerged_unique_commits"


def test_ticket_unlinks_ignored_cache_symlinks_without_following_them(tickets, tmp_path):
    repo, roots, args = tickets
    target = tmp_path / "fixture-interpreter"
    target.write_bytes(b"outside interpreter")
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    cache = worktree / ".venv" / "bin"
    cache.mkdir(parents=True)
    (cache / "python").symlink_to(target)
    unsafe = add_worktree(repo, roots["worktree"] / "issue42-linked", "issue42-linked")
    (unsafe / ".venv").symlink_to(tmp_path, target_is_directory=True)
    protected = add_worktree(repo, roots["worktree"] / "issue42-data", "issue42-data")
    (protected / ".venv").mkdir()
    (protected / ".venv" / ".env").write_text("synthetic fixture")
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()
    assert target.read_bytes() == b"outside interpreter"
    assert (unsafe / ".venv").is_symlink() and (protected / ".venv" / ".env").is_file()


def test_ticket_preserves_missing_worktree_registration_for_other_ticket(tickets, tmp_path):
    repo, roots, args = tickets
    git(repo, "config", "gc.worktreePruneExpire", "now")
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    other = add_worktree(repo, roots["worktree"] / "issue43-source", "issue43-source")
    other.rename(tmp_path / "parked-checkout")
    assert f"worktree {other}" in git(repo, "worktree", "list", "--porcelain")
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()
    assert f"worktree {other}" in git(repo, "worktree", "list", "--porcelain")


def test_ticket_replays_removed_git_only_worktree_outside_candidate_roots(tickets, tmp_path):
    repo, roots, args = tickets
    worktree = add_worktree(repo, tmp_path / "elsewhere", "issue42-source")
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists() and ticket_ledger(roots)["paths"][str(worktree)]["status"] == "freed"
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert ticket_ledger(roots)["paths"][str(worktree)]["status"] == "already_freed"


def test_ticket_preserves_original_if_clone_metadata_differs(tickets, tmp_path):
    if sys.platform != "darwin":
        pytest.skip("APFS clone fixture")
    _, roots, args = tickets
    evidence = roots["evidence"] / "issue42-task"
    evidence.mkdir()
    mount = subprocess.check_output(["df", "-P", evidence], text=True).splitlines()[-1].split(maxsplit=5)[-1]
    info = plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", mount]))
    if info.get("FilesystemType") != "apfs":
        pytest.skip("APFS clone fixture")
    canonical, duplicate = (evidence / name for name in ("copy-a.bin", "copy-b.bin"))
    content = b"x" * (128 * 1024)
    for path in (canonical, duplicate):
        path.write_bytes(content)
    inode = duplicate.stat().st_ino
    trace = tmp_path / "clone-attempted"
    clone = executable(tmp_path / "bin/cp", f"""
from pathlib import Path
import subprocess
import sys

subprocess.run([{shutil.which('cp')!r}, *sys.argv[1:]], check=True)
subprocess.run([{shutil.which('xattr')!r}, "-w", "com.example.synthetic", "changed", sys.argv[-1]], check=True)
Path({str(trace)!r}).touch()
""")
    env = {**os.environ, "PATH": str(clone.parent) + os.pathsep + os.environ["PATH"]}
    cli(*args, "--issue", 42, "--apply", "--no-writeback", env=env)
    assert trace.exists()
    assert duplicate.stat().st_ino == inode and duplicate.read_bytes() == content
    assert ticket_ledger(roots)["deduped_logical_bytes"] == 0


def test_codex_handoff_scan_skips_nested_worktrees_but_checks_task_metadata(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    threads(home, [thread(1), thread(2)])
    task_root = tmp_path / "tasks"
    task = task_root / "current"
    skills = task / "worktree/.claude/skills"
    skills.mkdir(parents=True)
    (task / "worktree/.git").write_text("gitdir: external fixture")
    skill_dir = task / "worktree/.agents/skills/post-close-cleanup"
    skill_dir.mkdir(parents=True)
    (skills / "post-close-cleanup").symlink_to(skill_dir, target_is_directory=True)
    (task / "HANDOVER.md").write_text(f"Resume {uid(1)}")
    result = session_cli(home, "--handoff-root", task_root)
    assert set(result["candidates"]) == {uid(2)}
    assert "handoff_referenced" in result["retained"][uid(1)]["reasons"]

    handoff_dir = task / "handoffs"
    handoff_dir.mkdir()
    (handoff_dir / "linked.md").symlink_to(task / "HANDOVER.md")
    result = session_cli(home, "--handoff-root", task_root)
    assert not result["candidates"]
    assert "unverifiable_handoff_reference" in result["retained"][uid(2)]["reasons"]


def test_codex_apply_retries_only_confirmed_native_delete_residue(tmp_path):
    if os.getuid() == 0:
        pytest.skip("read-only directory fixture requires a non-root user")
    home = tmp_path / "codex"
    stage = home / "sessions/2020/01/01"
    stage.mkdir(parents=True)
    residue = stage / f"rollout-t-{uid(1)}.jsonl.zst"
    orphan = stage / f"rollout-t-{uid(2)}.jsonl.zst"
    for path in (residue, orphan):
        path.write_bytes(b"fixture")
        old = NOW - 25 * DAY
        os.utime(path, (old, old))
    threads(home, [thread(1, rollout=Path(str(residue).removesuffix(".zst")))])
    calls = tmp_path / "native-calls"
    native = executable(tmp_path / "bin/codex", f"""
import os
from pathlib import Path
import sqlite3
import sys

assert sys.argv[1:4] == ["--no-daemon", "delete", "--force"]
with Path({str(calls)!r}).open("a") as log:
    log.write(sys.argv[4] + "\\n")
with sqlite3.connect(Path(os.environ["CODEX_HOME"]) / "state_5.sqlite") as db:
    db.execute("DELETE FROM threads WHERE id = ?", (sys.argv[4],))
""")
    args = ["--codex-bin", native, "--ledger-dir", tmp_path / "ledger", "--apply"]
    stage.chmod(0o500)
    try:
        first = session_cli(home, *args, code=1)
        assert first["status"] == "partial"
        assert first["results"][uid(1)]["status"] == "deleted"
        assert [item["path"] for item in first["results"][uid(1)]["retained_residue"]] == [str(residue)]
        assert residue.exists() and orphan.exists()
    finally:
        stage.chmod(0o700)

    second = session_cli(home, *args)
    assert second["status"] == "completed"
    assert second["results"][uid(1)]["status"] == "deleted"
    assert str(residue) in second["results"][uid(1)]["removed_residue"]
    assert not second["results"][uid(1)]["retained_residue"]
    assert not residue.exists() and orphan.exists()
    assert calls.read_text().splitlines() == [uid(1)]


def test_d5_hygiene_rejects_synthetic_private_values(tmp_path):
    fixture = tmp_path / "public-source.txt"
    extras = ("synthetic_private_repo", "TK-999")
    email = "synthetic" + chr(64) + "example.test"
    for value in (*extras, str(Path.home()) + "/synthetic", "/" + "Users" + "/example/data", email):
        fixture.write_text(value)
        with pytest.raises(AssertionError, match=fixture.name):
            scan_d5_hygiene({fixture: None}, extras)
    fixture.write_text("public API contact example@example.invalid")
    scan_d5_hygiene({fixture: None}, extras)


def test_codex_sessions_protects_corrupt_activity_from_each_source(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    threads(home, [thread(i, NOW - 30 * DAY) for i in range(1, 6)])
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", ("corrupt", uid(1)))
        db.execute("UPDATE threads SET recency_at_ms = ? WHERE id = ?", (-1000, uid(4)))
        db.execute("UPDATE threads SET updated_at = 0 WHERE id = ?", (uid(5),))
    sql(home / "thread_history_1.sqlite",
        "CREATE TABLE thread_turns(thread_id TEXT, started_at INTEGER, completed_at INTEGER)",
        [("INSERT INTO thread_turns VALUES (?, ?, ?)", (uid(2), "NaN", NOW - 25 * DAY))])
    write_json(home / ".codex-global-state.json", {
        "thread-user-activity-times-v1": {uid(3): "Infinity"},
    })
    result = session_cli(home)
    assert set(result["candidates"]) == {uid(5)}
    for number in (1, 2, 3, 4):
        assert "unverifiable_last_activity" in result["retained"][uid(number)]["reasons"]


def test_ticket_whole_acceptance_summary_must_follow_declared_criteria(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    criteria = "## Acceptance\n1. A\n2. B"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": f"验收全部通过\n\n{criteria}",
        "comments": [],
    }
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()

    issue["comments"] = [{"body": "All acceptance criteria passed."}]
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("criteria,verdicts,freed", [
    ("| ID | Criterion |\n| --- | --- |\n| A | First |\n| B | Second |", ["验收 A：PASS"], False),
    ("| ID | Criterion |\n| --- | --- |\n| A | First |\n| B | Second |",
     ["验收 First：PASS", "验收 B：USER_ACCEPTED"], True),
    ("A and B both require verification.", ["验收 A：PASS"], False),
    ("A and B both require verification.", ["All acceptance criteria passed."], True),
    ("A and B both require verification.\n\nAll acceptance criteria passed.", [], True),
    ("| ID | Criterion | Result | Reason |\n| --- | --- | --- | --- |\n"
     "| A | First | PASS | |\n| B | Second | N/A | No deployment applies |", [], True),
    ("| ID | Criterion | Result | Reason |\n| --- | --- | --- | --- |\n"
     "| A | First | PASS | |\n| B | Second | N/A | |", [], False),
    ("1. A\n2. B", ["验收 A：PASS", "验收 B：N/A"], False),
    ("1. A\n2. B", ["验收 A：PASS", "验收 B：N/A（纯文档改动无需部署）"], True),
    ("1. A\n2. B", ["验收 A：PASS", "验收 B：N/A: no persistent state"], True),
    ("1. A\n2. B", ["验收 A：PASS", "验收 B：USER_ACCEPTED"], True),
    ("1. A\n2. B", ["验收 A：FAIL", "验收 1：PASS", "验收 2：PASS"], True),
    ("1. A\n2. B", ["验收 1：PASS", "验收 B：PASS", "验收 A：FAIL"], False),
])
def test_ticket_acceptance_tables_justified_dispositions_and_aliases(tickets, criteria, verdicts, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": f"## Acceptance\n{criteria}",
        "comments": [{"body": verdict} for verdict in verdicts],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed)
    report = ticket_ledger(roots)
    if freed:
        assert report["paths"][str(worktree)]["status"] == "freed"
    else:
        assert report["reason"] == "acceptance_incomplete_or_premature_close"


def test_ticket_preserves_nested_foreign_worktree_with_shorthand_name(tickets):
    repo, roots, args = tickets
    parent = roots["worktree"] / "issue42-shared"
    parent.mkdir()
    other = add_worktree(repo, parent / "task43-source", "feature-branch")
    (parent / "build").mkdir()
    (parent / "build/source.txt").write_text("tracked source")
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert other.is_dir() and not (parent / "build").exists()
    assert ticket_ledger(roots)["paths"][str(other)]["reason"] == "different_issue"


@pytest.mark.parametrize("field,reason", [
    ("pending_followup", "pending_followup"),
    ("requires_archive", "archive_recovery_unverified"),
])
def test_ticket_protects_children_of_configured_task_root(tickets, field, reason):
    _, roots, args = tickets
    task_root = roots["worktree"]
    build = task_root / "build"
    build.mkdir()
    (build / "source.txt").write_text("tracked source")
    root_record = {"issue_number": 42, field: True}
    if field == "requires_archive":
        root_record["archive_path"] = str(task_root / "missing.tar")
    write_json(task_root / "STATE.json", root_record)
    write_json(roots["evidence"] / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(build)],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert build.is_dir()
    assert ticket_ledger(roots)["paths"][str(build)]["reason"] == reason


@pytest.mark.parametrize("command,target_name", [
    ("cd {path}; exec ./run.sh", "build"),
    ("(cd {path}&&./run.sh)||true", "stage-home"),
    ("cd {path}& wait | true", "dist"),
    ("(cd {path}; ./run.sh)", "build; cache"),
])
def test_ticket_resolves_launchagent_shell_separators(tickets, command, target_name):
    import shlex

    _, roots, args = tickets
    parent = roots["evidence"] / "issue42-task"
    target = parent / target_name
    target.mkdir(parents=True)
    (target / "source.txt").write_text("tracked source")
    write_json(parent / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(target)], "disposable_paths": [str(target)],
    })
    (roots["launchd"] / "service.plist").write_bytes(plistlib.dumps({
        "ProgramArguments": ["/bin/sh", "-c", command.format(path=shlex.quote(str(target)))],
    }))
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert target.is_dir()
    assert ticket_ledger(roots)["paths"][str(target)]["reason"] == "active_or_service_referenced"


def test_codex_handoff_reads_nested_worktree_root_metadata(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    threads(home, [thread(1, parent=uid(2)), thread(2), thread(3), thread(4), thread(5), thread(6)])
    task_root = tmp_path / "tasks"
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "-c", "user.email=example@example.invalid", "-c", "user.name=Fixture",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
    task_root.mkdir()
    worktree = add_worktree(repo, task_root / "current", "active-fixture")
    (worktree / "HANDOVER.md").write_text(f"Resume {uid(1)}")
    handoffs = worktree / "handoffs"
    handoffs.mkdir()
    (handoffs / "batch.md").write_text(f"Keep {uid(3)}")
    (worktree / "BRIEF-review.md").write_text(f"Review {uid(5)}")
    source = worktree / "api"
    source.mkdir()
    (source / "README.md").write_text(f"Ordinary source example {uid(6)}")
    skills = worktree / ".claude/skills"
    skills.mkdir(parents=True)
    (skills / "post-close-cleanup").symlink_to(source, target_is_directory=True)

    result = session_cli(home, "--handoff-root", task_root)
    assert set(result["candidates"]) == {uid(4), uid(6)}
    for number in (1, 3, 5):
        assert "handoff_referenced" in result["retained"][uid(number)]["reasons"]
    assert f"ancestor_of_retained:{uid(1)}" in result["retained"][uid(2)]["reasons"]


def test_codex_handoff_ignores_symlinks_to_logs_only(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    threads(home, [thread(1)])
    task = tmp_path / "task"
    task.mkdir()
    log = task / "run-01.log"
    log.write_text(f"Historical log mentions {uid(1)}")
    (task / "latest.log").symlink_to(log)
    assert set(session_cli(home, "--handoff-root", task)["candidates"]) == {uid(1)}

    (task / "target.md").write_text("synthetic task metadata")
    (task / "linked.md").symlink_to(task / "target.md")
    report = session_cli(home, "--handoff-root", task)
    assert not report["candidates"]
    assert "unverifiable_handoff_reference" in report["retained"][uid(1)]["reasons"]


@pytest.fixture
def pending_residue_fixture(tmp_path):
    if os.getuid() == 0:
        pytest.skip("read-only directory fixture requires a non-root user")
    home = tmp_path / "home-a"
    stage = home / "sessions/2020/01/01"
    stage.mkdir(parents=True)
    residue = stage / f"rollout-t-{uid(1)}.jsonl.zst"
    residue.write_bytes(b"expected old residue")
    old = NOW - 25 * DAY
    os.utime(residue, (old, old))
    threads(home, [thread(1, rollout=Path(str(residue).removesuffix(".zst")))])
    calls = tmp_path / "native-calls"
    native = executable(tmp_path / "bin/codex", f"""
import os
from pathlib import Path
import sqlite3
import sys

assert sys.argv[1:4] == ["--no-daemon", "delete", "--force"]
home = Path(os.environ["CODEX_HOME"])
assert home.is_relative_to(Path({str(tmp_path)!r}))
with Path({str(calls)!r}).open("a") as log:
    log.write(sys.argv[4] + "\\n")
with sqlite3.connect(home / "state_5.sqlite") as db:
    db.execute("DELETE FROM threads WHERE id = ?", (sys.argv[4],))
""")
    args = ["--codex-bin", native, "--ledger-dir", tmp_path / "ledger"]
    stage.chmod(0o500)
    try:
        initial = session_cli(home, *args, "--apply", code=1)
    finally:
        stage.chmod(0o700)
    assert initial["results"][uid(1)]["status"] == "deleted"
    assert [entry["path"] for entry in initial["results"][uid(1)]["retained_residue"]] == [str(residue)]
    return home, residue, args, calls


def test_codex_snapshot_does_not_act_on_other_pending_residue(pending_residue_fixture, tmp_path):
    home, residue, args, calls = pending_residue_fixture
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("INSERT INTO threads (id, created_at) VALUES (?, ?)", (uid(2), NOW - 25 * DAY))
    snapshot = tmp_path / "preview.json"
    preview = session_cli(home, *args, "--preview-out", snapshot)
    assert set(preview["candidates"]) == {uid(2)}

    scoped = session_cli(home, *args, "--apply", "--from-preview", snapshot)
    assert residue.exists()
    assert set(scoped["results"]) == {uid(2)}
    later = session_cli(home, *args, "--apply")
    assert later["results"][uid(1)]["removed_residue"] == [str(residue)]
    assert not residue.exists()
    assert calls.read_text().splitlines() == [uid(1), uid(2)]


@pytest.mark.parametrize("change", ["replace", "modify"])
def test_codex_residue_retry_preserves_changed_file_identity(pending_residue_fixture, change):
    home, residue, args, calls = pending_residue_fixture
    content = b"new file to preserve"
    if change == "replace":
        replacement = residue.with_name("replacement")
        replacement.write_bytes(content)
        replacement.replace(residue)
    else:
        residue.write_bytes(content)
    os.utime(residue, (NOW - DAY, NOW - DAY))

    report = session_cli(home, *args, "--apply", code=1)
    retained_file, = report["results"][uid(1)]["retained_residue"]
    assert retained_file["path"] == str(residue)
    assert retained_file["reason"] == "replaced_or_modified_after_delete"
    assert residue.read_bytes() == content
    again = session_cli(home, *args, "--apply", code=1)
    assert again["results"][uid(1)]["retained_residue"] == [retained_file]
    assert residue.read_bytes() == content and calls.read_text().splitlines() == [uid(1)]


def test_codex_pending_residue_survives_another_home_using_same_ledger(pending_residue_fixture, tmp_path):
    home, residue, args, calls = pending_residue_fixture
    other = tmp_path / "home-b"
    other.mkdir()
    threads(other, [])
    assert session_cli(other, *args, "--apply")["results"] == {}
    assert residue.exists()

    replay = session_cli(home, *args, "--apply")
    assert not residue.exists()
    assert replay["results"][uid(1)]["removed_residue"] == [str(residue)]
    assert calls.read_text().splitlines() == [uid(1)]


@pytest.mark.parametrize("reason,freed", [("", False), ("Docs only", True)])
def test_comment_table_uses_only_its_reason_column(tickets, reason, freed):
    repo, roots, args = tickets
    source = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "## Acceptance\n1. A\n2. B",
        "comments": [{"body": (
            "| ID | Result | Reason | Reviewer |\n| --- | --- | --- | --- |\n"
            f"| A | PASS | | QA |\n| B | N/A | {reason} | QA |"
        )}],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert source.exists() == (not freed)


@pytest.mark.parametrize("checkbox,comments,freed", [
    ("A：FAIL", [], False),
    ("A：N/A", [], False),
    ("A：N/A（No deployment applies）", [], True),
    ("A：FAIL", [{"body": "验收 A：PASS"}], True),
])
def test_checked_acceptance_preserves_explicit_verdict(tickets, checkbox, comments, freed):
    repo, roots, args = tickets
    source = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": f"## Acceptance\n- [x] {checkbox}",
        "comments": comments,
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert source.exists() == (not freed)


def test_configured_handoff_root_can_be_a_git_repository(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    threads(home, [thread(1, parent=uid(2)), thread(2), thread(3)])
    root = tmp_path / "tasks"
    root.mkdir()
    git(root, "init", "-b", "main")
    task = root / "issue42"
    task.mkdir()
    (task / "HANDOVER.md").write_text(f"Resume {uid(1)}")
    result = session_cli(home, "--handoff-root", root)
    assert set(result["candidates"]) == {uid(3)}
    assert "handoff_referenced" in result["retained"][uid(1)]["reasons"]
    assert f"ancestor_of_retained:{uid(1)}" in result["retained"][uid(2)]["reasons"]


def test_codex_retry_detects_a_rewrite_with_restored_mtime(pending_residue_fixture):
    home, residue, args, calls = pending_residue_fixture
    initial = residue.stat()
    replacement = b"x" * initial.st_size
    residue.write_bytes(replacement)
    os.utime(residue, ns=(initial.st_atime_ns, initial.st_mtime_ns))
    current = residue.stat()
    assert (current.st_ino, current.st_size, current.st_mtime_ns) == (
        initial.st_ino, initial.st_size, initial.st_mtime_ns,
    )

    result = session_cli(home, *args, "--apply", code=1)
    entry, = result["results"][uid(1)]["retained_residue"]
    assert entry["reason"] == "replaced_or_modified_after_delete"
    assert entry["identity"]["dev"] == initial.st_dev
    assert entry["identity"]["ctime_ns"] == initial.st_ctime_ns
    assert entry["identity"]["sha256"] == hashlib.sha256(b"expected old residue").hexdigest()
    assert residue.read_bytes() == replacement
    assert calls.read_text().splitlines() == [uid(1)]


def compressed_fixture(source, archive):
    zstd = shutil.which("zstd")
    if not zstd:
        pytest.skip("zstd is required for the archive fixture")
    subprocess.run([zstd, "-q", "-o", archive, source], check=True)
    Path(f"{archive}.sha256").write_text(hashlib.sha256(archive.read_bytes()).hexdigest() + "\n")
    return zstd


@pytest.mark.parametrize("matching", [True, False])
def test_ticket_raw_zstd_recovers_one_exact_file(tickets, tmp_path, matching):
    _, roots, args = tickets
    task = roots["evidence"] / "issue42-task"
    task.mkdir()
    observation = task / "observation.json"
    observation.write_bytes(b"original observation")
    independent = task / "separate-evidence.txt"
    independent.write_bytes(b"unrelated evidence")
    source = tmp_path / "archive-source"
    source.write_bytes(b"original observation" if matching else b"modified observation")
    archive = tmp_path / "observation.json.zst"
    compressed_fixture(source, archive)
    write_json(task / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(observation)],
        "requires_archive": {str(observation): str(archive)},
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    report = ticket_ledger(roots)["paths"][str(observation)]
    if matching:
        assert report["status"] == "freed" and not observation.exists()
    else:
        assert report["reason"] == "archive_recovery_unverified"
        assert observation.read_bytes() == b"original observation"
    assert independent.read_bytes() == b"unrelated evidence"
    assert archive.is_file() and Path(f"{archive}.sha256").is_file()


def test_ticket_archives_can_use_members_relative_to_candidate_root(tickets, tmp_path):
    import tarfile

    _, roots, args = tickets
    task = roots["evidence"] / "issue42-task"
    observations = task / "observations"
    observations.mkdir(parents=True)
    final = observations / "final.json"
    final.write_text("final observation")
    archive = tmp_path / "evidence.tar"
    with tarfile.open(archive, "w") as output:
        output.add(final, arcname=final.relative_to(roots["evidence"]))
    Path(f"{archive}.sha256").write_text(hashlib.sha256(archive.read_bytes()).hexdigest() + "\n")
    write_json(task / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(observations)],
        "requires_archive": {str(observations): str(archive)},
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not observations.exists() and archive.is_file()
    assert ticket_ledger(roots)["paths"][str(observations)]["status"] == "freed"


@pytest.mark.parametrize("replace_before_remove", [False, True])
def test_ticket_archive_index_is_reused_and_invalidated(tickets, tmp_path, replace_before_remove):
    import io
    import tarfile

    _, roots, args = tickets
    task = roots["evidence"] / "issue42-task"
    candidates = [task / name for name in ("first", "second")]
    for candidate in candidates:
        candidate.mkdir(parents=True)
        (candidate / "observation.json").write_bytes(b"archived contents")

    def make_archive(name, payload):
        raw = tmp_path / f"{name}.tar"
        with tarfile.open(raw, "w") as output:
            for candidate in candidates:
                info = tarfile.TarInfo(f"{candidate.name}/observation.json")
                info.size = len(payload)
                output.addfile(info, io.BytesIO(payload))
        compressed = tmp_path / f"{name}.tar.zst"
        return compressed, compressed_fixture(raw, compressed)

    archive, zstd = make_archive("observations", b"archived contents")
    replacement, _ = make_archive("replacement", b"modified contents")
    write_json(task / "STATE.json", {
        "issue_number": 42, "registered_paths": list(map(str, candidates)),
        "requires_archive": {str(path): str(archive) for path in candidates},
    })
    trace = tmp_path / "decodes"
    stub = executable(tmp_path / "bin/zstd", f"""
import os
from pathlib import Path
import sys

args = sys.argv[1:]
if args == ["-dc", "--", {str(archive)!r}]:
    with Path({str(trace)!r}).open("a") as log:
        log.write("decoded" + chr(10))
os.execv({zstd!r}, ["zstd", *args])
""")
    if replace_before_remove:
        executable(stub.parent / "lsof", f"""
import os
from pathlib import Path
import sys

args = sys.argv[1:]
replacement = Path({str(replacement)!r})
if args[-1] in {list(map(str, candidates))!r} and replacement.exists():
    replacement.replace({str(archive)!r})
    Path({str(replacement) + '.sha256'!r}).replace({str(archive) + '.sha256'!r})
os.execv({shutil.which('lsof')!r}, ["lsof", *args])
""")
    env = {**os.environ, "PATH": str(stub.parent) + os.pathsep + os.environ["PATH"]}
    cli(*args, "--issue", 42, "--apply", "--no-writeback", env=env, code=int(replace_before_remove))
    report = ticket_ledger(roots)["paths"]
    if replace_before_remove:
        assert len(trace.read_text().splitlines()) == 2
        for path in candidates:
            assert (path / "observation.json").read_bytes() == b"archived contents"
            assert report[str(path)]["reason"] == "archive_recovery_unverified"
    else:
        assert len(trace.read_text().splitlines()) == 1
        assert all(not path.exists() and report[str(path)]["status"] == "freed" for path in candidates)


@pytest.mark.parametrize("comment,freed", [
    ("| Check | Status |\n| --- | --- |\n| Lint | PASS |", False),
    ("| Check | Status |\n| --- | --- |\n| AC-1 | PASS |", True),
    ("| Acceptance | Status |\n| --- | --- |\n| Deployment | PASS |", True),
    ("## 验收\n| ID | Status |\n| --- | --- |\n| Deployment | PASS |", True),
    ("## Acceptance\n| ID | Status |\n| --- | --- |\n| Deployment | FAIL |\n\n"
     "All acceptance criteria passed.", False),
    ("## Acceptance\n| ID | Status |\n| --- | --- |\n| Deployment | PASS |\n\n"
     "## CI\n| Check | Status |\n| --- | --- |\n| Lint | FAIL |", True),
])
def test_unrelated_comment_table_cannot_establish_acceptance(tickets, comment, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": comment}],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    report = ticket_ledger(roots)
    assert worktree.exists() == (not freed)
    if not freed:
        assert report["reason"] == "acceptance_incomplete_or_premature_close"


@pytest.mark.parametrize("verdict,freed", [
    ("`FAIL`", False),
    ("**FAIL**", False),
    ("_FAIL_", False),
    ("`N/A`", False),
    ("`N/A` (no deployment applies)", True),
    ("`PASS`", True),
])
def test_formatted_comment_table_verdict_overrides_checked_item(tickets, verdict, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED",
        "body": "## Acceptance\n- [x] A",
        "comments": [{"body": f"| ID | Result |\n| --- | --- |\n| A | {verdict} |"}],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed)


@pytest.mark.parametrize("separator", [" — ", " – ", " - ", "：", " | ", " -> ", " → ", " "])
def test_checked_failure_with_explanation_is_retained_until_overridden(tickets, separator):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    issue = {
        "number": 42, "state": "CLOSED",
        "body": f"## 验收\n- [x] 部署检查{separator}FAIL（服务未启动）",
        "comments": [],
    }
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"] = [{"body": "验收 部署检查：PASS"}]
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("separator", ["：", " - ", " — ", "；"], ids=["colon", "dash", "em-dash", "semicolon"])
def test_checked_failure_with_punctuated_note_is_retained_until_overridden(tickets, separator):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": f"## 验收\n- [x] 部署检查 FAIL{separator}服务未启动",
        "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"] = [{"body": "验收 部署检查：PASS"}]
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("condition", ["dirty", "clean", "unverified-archive", "owner-not-enrolled"])
def test_archived_child_follows_owning_worktree_decision(tickets, tmp_path, condition):
    repo, roots, args = tickets
    name = "unrelated-checkout" if condition == "owner-not-enrolled" else "issue42-source"
    worktree = add_worktree(repo, roots["worktree"] / name, name)
    child = worktree / "source.txt"
    original = child.read_bytes()
    if condition == "dirty":
        (worktree / "untracked.txt").write_text("preserve local work")
    payload = tmp_path / "archived-source"
    payload.write_bytes(b"different contents" if condition == "unverified-archive" else original)
    archive = tmp_path / "source.txt.zst"
    compressed_fixture(payload, archive)
    write_json(roots["evidence"] / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(child)],
        "requires_archive": {str(child): str(archive)},
    })

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    paths = ticket_ledger(roots)["paths"]
    if condition == "clean":
        assert not worktree.exists() and str(worktree) not in git(repo, "worktree", "list", "--porcelain")
        assert git(repo, "branch", "--list", name)
        assert paths[str(worktree)]["status"] == paths[str(child)]["status"] == "freed"
        assert ticket_ledger(roots)["reclaimed_logical_bytes"] == paths[str(worktree)]["logical_bytes"]
    else:
        assert worktree.is_dir() and child.read_bytes() == original
        assert paths[str(child)]["status"] == "retained"
        if condition == "dirty":
            assert (worktree / "untracked.txt").read_text() == "preserve local work"
            assert paths[str(worktree)]["reason"] == paths[str(child)]["reason"] == "dirty_or_untracked_worktree"
        elif condition == "unverified-archive":
            assert "retained_children" in paths[str(worktree)]["reason"]
            assert paths[str(child)]["reason"] == paths[str(worktree)]["reason"]


@pytest.mark.parametrize("source,heading", [
    ("comment", "验收前 CI 检查"),
    ("comment", "Pre-acceptance CI"),
    ("body", "验收前准备"),
    ("body", "Before acceptance"),
    ("column", "验收前检查"),
])
def test_pre_acceptance_heading_or_column_does_not_approve(tickets, source, heading):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    content = f"## {heading}\n| Check | Status |\n| --- | --- |\n| Lint | PASS |"
    issue = {"number": 42, "state": "CLOSED", "body": "Task description", "comments": []}
    if source == "body":
        issue["body"] = content
    elif source == "column":
        issue["comments"] = [{"body": f"| {heading} | Status |\n| --- | --- |\n| Lint | PASS |"}]
    else:
        issue["comments"] = [{"body": content}]
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


@pytest.mark.parametrize("followup", [
    "验收 B：PASS",
    "| ID | Result |\n| --- | --- |\n| B | PASS |",
    "验收 Second criterion：PASS",
])
def test_blank_acceptance_table_row_blocks_until_disposition(tickets, followup):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": "## 验收\n| ID | Criterion | Result |\n| --- | --- | --- |\n"
                              "| A | First criterion | PASS |\n| B | Second criterion | |"}],
    }
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": followup})
    write_json(roots["fixtures"] / "42.json", issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("result", ["**FAIL（服务未启动）**", "`FAIL (down)`", "__`FAIL: service down`__"])
def test_whole_cell_formatting_preserves_failure_with_explanation(tickets, result):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "## Acceptance\n- [x] A",
        "comments": [{"body": f"| ID | Result |\n| --- | --- |\n| A | {result} |"}],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


@pytest.mark.parametrize("criterion,freed", [
    ("有效输入应返回 PASS — FAIL（实际返回错误）", False),
    ("非法输入应返回 FAIL 状态", True),
    ("有效输入应返回 PASS 状态", True),
    ("部署检查：FAIL。", False),
    ("无效输入应返回 FAIL — PASS（返回正确）", True),
    ("FAIL（原因）", False),
])
def test_checkbox_prose_is_separate_from_trailing_delimited_verdict(tickets, criterion, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    issue = {
        "number": 42, "state": "CLOSED", "body": f"## 验收\n- [x] {criterion}",
        "comments": [],
    }
    fixture = roots["fixtures"] / "42.json"
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() != freed
    if not freed:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"
    if criterion.startswith("有效输入"):
        issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n| 有效输入应返回 PASS | PASS |"})
        write_json(fixture, issue)
        cli(*args, "--issue", 42, "--apply", "--no-writeback")
        assert not worktree.exists()


def test_clean_nested_git_worktree_is_removed_independently_of_primary_checkout(tickets):
    repo, roots, args = tickets
    with (repo / ".gitignore").open("a") as ignored:
        ignored.write(".worktrees/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-m", "Ignore nested fixture worktrees")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    nested = repo / ".worktrees" / "issue42-source"
    nested.parent.mkdir()
    add_worktree(repo, nested, "issue42-source")
    primary_head = git(repo, "rev-parse", "HEAD")

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not nested.exists() and str(nested) not in git(repo, "worktree", "list", "--porcelain")
    assert git(repo, "rev-parse", "HEAD") == primary_head
    assert git(repo, "branch", "--list", "issue42-source")
    assert (repo / "source.txt").read_text() == "tracked source"
    assert ticket_ledger(roots)["paths"][str(nested)]["status"] == "freed"


def test_git_only_worktree_and_archived_child_replay_together(tickets, tmp_path):
    repo, roots, args = tickets
    worktree = add_worktree(repo, tmp_path / "outside-candidates", "issue42-source")
    child = worktree / "source.txt"
    archive = tmp_path / "source.txt.zst"
    compressed_fixture(child, archive)
    write_json(roots["evidence"] / "STATE.json", {
        "issue_number": 42, "registered_paths": [str(child)],
        "requires_archive": {str(child): str(archive)},
    })

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    first = ticket_ledger(roots)
    assert not worktree.exists() and not child.exists()
    assert first["paths"][str(worktree)]["status"] == "freed"
    assert first["paths"][str(child)] == {
        "status": "freed", "covered_by": str(worktree), "logical_bytes": 0,
    }
    assert first["reclaimed_logical_bytes"] == first["paths"][str(worktree)]["logical_bytes"] > 0

    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    replay = ticket_ledger(roots)
    assert replay["paths"][str(worktree)]["status"] == replay["paths"][str(child)]["status"] == "already_freed"
    assert replay["reclaimed_logical_bytes"] == 0
    assert replay["total_reclaimed_logical_bytes"] == first["reclaimed_logical_bytes"]


@pytest.mark.parametrize("heading,freed", [
    ("## 验收前 CI 检查", False),
    ("## 验收前 CI 检查\n### 验收结果", False),
    ("## Pre-acceptance CI\n### Acceptance Criteria", False),
    ("## 验收结果", True),
])
def test_pre_acceptance_scope_overrides_labeled_column(tickets, heading, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": f"{heading}\n| Criteria | Status |\n| --- | --- |\n| Lint | PASS |"}],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed)
    if not freed:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


def test_acceptance_conditions_heading_requires_all_checkboxes(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "## 验收条件\n- [x] A\n- [ ] B",
        "comments": [{"body": "验收 A：PASS"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["body"] = "## 验收条件\n- [x] A\n- [x] B"
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_functional_acceptance_heading_requires_all_checkboxes(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "## 功能验收\n- [x] A\n- [ ] B",
        "comments": [{"body": "验收 A：PASS"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["body"] = "## 功能验收\n- [x] A\n- [x] B"
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_pre_acceptance_section_skips_plain_verdicts_and_tables(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    preliminary = ("## 验收前 CI 检查\n验收 A：PASS\n\n"
                   "| Criteria | Status |\n| --- | --- |\n| B | FAIL |")
    issue = {
        "number": 42, "state": "CLOSED", "body": "## 验收\n- A",
        "comments": [{"body": preliminary}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"] = [{"body": preliminary + "\n\n## 验收结果\n验收 A：PASS"}]
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("title_column", ["Name", "Criterion"])
@pytest.mark.parametrize("result_a,result_b,unresolved", [
    ("FAIL", "PASS", "A"),
    ("PASS", "", "B"),
])
def test_standalone_acceptance_slots_distinguish_ids_with_same_name(tickets, title_column, result_a,
                                                              result_b, unresolved):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": (
            f"## 验收\n| ID | {title_column} | Result |\n| --- | --- | --- |\n"
            f"| A | 启动检查 | {result_a} |\n| B | 启动检查 | {result_b} |"
        )}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "验收 启动检查：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()

    issue["comments"].append({"body": f"验收 {unresolved}：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_ambiguous_failure_in_standalone_acceptance_table_stays_blocking(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [
            {"body": "## 验收\n| ID | Name | Result |\n| --- | --- | --- |\n"
                     "| A | 启动检查 | PASS |\n| B | 启动检查 | PASS |"},
            {"body": "验收 启动检查：FAIL"},
            {"body": "| ID | Name | Result |\n| --- | --- | --- |\n| A | 启动检查 | PASS |"},
        ],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()

    issue["comments"].append({"body": "| ID | Name | Result |\n| --- | --- | --- |\n| B | 启动检查 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_comment_table_with_different_id_cannot_override_declared_failure(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    header = "| ID | Name | Result |\n| --- | --- | --- |\n"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": "## 验收\n" + header + "| A | 启动检查 | FAIL |",
        "comments": [{"body": header + "| B | 启动检查 | PASS |"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": header + "| A | 启动检查 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("duplicate_name", [False, True], ids=["unique-name", "shared-name"])
def test_name_only_acceptance_table_requires_unique_name_for_followup(tickets, duplicate_name):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    header = "| Name | Result |\n| --- | --- |\n"
    first_table = "## 验收\n" + header + "| 启动检查 | FAIL |"
    if duplicate_name:
        first_table += "\n| 启动检查 | PASS |"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": first_table}, {"body": header + "| 启动检查 | PASS |"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == duplicate_name
    if duplicate_name:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


def test_unlabeled_ci_retry_does_not_establish_acceptance(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    table = "## CI\n| ID | Status |\n| --- | --- |\n"
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": table + f"| lint | {outcome} |"} for outcome in ("FAIL", "PASS")],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


def test_name_only_failure_marks_body_and_comment_criteria(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    table = "## 验收\n| ID | Name | Result |\n| --- | --- | --- |\n"
    issue = {
        "number": 42, "state": "CLOSED", "body": table + "| A | 启动检查 | PASS |",
        "comments": [
            {"body": table + "| B | 启动检查 | PASS |"},
            {"body": "## 验收\n| Name | Result |\n| --- | --- |\n| 启动检查 | FAIL |"},
            {"body": "验收 A：PASS"},
        ],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "验收 B：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_comment_table_id_resolves_prior_plain_acceptance_verdict(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": "验收 A：FAIL"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "## 验收\n| ID | Result |\n| --- | --- |\n| A | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_rollback_criterion_heading_does_not_establish_acceptance(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "## Rollback criterion\n- [x] Error rate above threshold",
        "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["body"] = "## 功能验收\n- [x] Verified"
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("checkbox", [
    "回执检查：FAIL（实际超时，期望 PASS：已确认）",
    "回执检查 FAIL (实际超时 (期望 PASS: 已确认))",
], ids=["fullwidth-parentheses", "nested-ascii-parentheses"])
def test_checked_verdict_ignores_outcomes_inside_parentheses(tickets, checkbox):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": f"## 验收\n- [x] {checkbox}",
        "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"] = [{"body": "验收 回执检查：PASS"}]
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_plain_verdict_collision_between_id_and_name_requires_both_retests(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    results = "| ID | Result |\n| --- | --- |\n"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": "## 验收\n| ID | Name | Result |\n| --- | --- | --- |\n"
                "| API | 鉴权 | PASS |\n| B | API | PASS |",
        "comments": [{"body": "验收 API：FAIL"}, {"body": results + "| API | PASS |"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": results + "| B | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_idless_table_row_cannot_override_an_identified_row_in_the_same_table(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": (
            "## 验收\n| ID | Name | Platform | Result |\n| --- | --- | --- | --- |\n"
            "| A | 启动检查 | Linux | FAIL |\n| | 启动检查 | macOS | PASS |"
        )}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n| A | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("clause,freed", [
    ("（结果：FAIL，服务未启动）", False),
    ("(Result: N/A).", False),
    ("（结果：N/A，纯文档）", True),
], ids=["failure", "unjustified-na", "justified-na"])
def test_checked_verdict_recognizes_trailing_parenthetical_result(tickets, clause, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": f"## 验收\n- [x] 部署检查{clause}",
        "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed)
    if not freed:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"
        issue["comments"] = [{"body": "验收 部署检查：PASS"}]
        write_json(fixture, issue)
        cli(*args, "--issue", 42, "--apply", "--no-writeback")
        assert not worktree.exists()


@pytest.mark.parametrize("linux_result,macos_id,macos_result,freed_after_retest", [
    ("FAIL", "", "PASS", True),
    ("PASS", "", "FAIL", False),
    ("FAIL", "AC-1", "PASS", True),
], ids=["idless-pass", "idless-fail", "duplicate-explicit-id"])
def test_headingless_acceptance_table_preserves_failed_rows(
    tickets, linux_result, macos_id, macos_result, freed_after_retest,
):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": (
            "| ID | Name | Platform | Result |\n| --- | --- | --- | --- |\n"
            f"| AC-1 | 启动检查 | Linux | {linux_result} |\n| {macos_id} | 启动检查 | macOS | {macos_result} |"
        )}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n| AC-1 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed_after_retest)


@pytest.mark.parametrize("criterion,clause,freed,followup", [
    ("有效输入应返回 PASS", "结果：FAIL，实际返回错误", False, "验收 有效输入应返回 PASS：PASS"),
    ("非法输入应返回 FAIL", "结果：PASS，已按预期拦截", True, None),
    ("响应包含 status: PASS", "结果：FAIL，实际返回 500", False, None),
], ids=["expected-pass", "expected-fail", "status-pass"])
def test_checked_expected_outcome_does_not_override_trailing_result(tickets, criterion, clause, freed, followup):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": f"## 验收\n- [x] {criterion}（{clause}）",
        "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed)
    if not freed:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    if followup:
        issue["comments"] = [{"body": followup}]
        write_json(fixture, issue)
        cli(*args, "--issue", 42, "--apply", "--no-writeback")
        assert not worktree.exists()


@pytest.mark.parametrize("comments,freed", [
    (["验收 有效输入应返回 PASS：FAIL"], False),
    (["验收 A：PASS", "有效输入应返回 PASS：FAIL"], False),
    (["验收 输入 PASS 或 FAIL：FAIL"], False),
    (["验收 有效输入应返回 PASS — FAIL"], False),
    (["验收 回执检查：FAIL（实际超时，期望 PASS：已确认）"], False),
    (["验收 A：N/A：纯文档无需部署"], True),
], ids=["prefixed", "unprefixed", "multiple-words", "em-dash", "nested-prose", "justified-na"])
def test_plain_delimited_verdict_is_separate_from_verdict_words_in_prose(tickets, comments, freed):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": comment} for comment in comments],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (not freed)
    if not freed:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


def test_checked_trailing_failure_wins_after_intervening_prose(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED",
        "body": "## 验收\n- [x] 有效输入应返回 PASS — 补充说明（结果：FAIL，实际返回错误）",
        "comments": [],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


def test_pending_duplicate_explicit_id_requires_retest_in_a_later_table(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": (
            "| ID | Name | Platform | Result |\n| --- | --- | --- | --- |\n"
            "| AC-1 | 启动检查 | Linux | PASS |\n| AC-1 | 启动检查 | macOS | |"
        )}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n| AC-1 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("idless_first", [True, False], ids=["idless-first", "explicit-first"])
def test_headingless_table_keeps_idless_failure_in_either_row_order(tickets, idless_first):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    table = "| ID | Name | Platform | Result |\n| --- | --- | --- | --- |\n"
    rows = ["| AC-1 | 启动检查 | Linux | PASS |", "| | 启动检查 | macOS | FAIL |"]
    if idless_first:
        rows.reverse()
    write_json(roots["fixtures"] / "42.json", {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": table + "\n".join(rows)}],
    })
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"


@pytest.mark.parametrize("blank_first", [True, False], ids=["blank-first", "pass-first"])
def test_duplicate_id_retest_aggregates_pending_in_either_row_order(tickets, blank_first):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    pass_table = "| ID | Result |\n| --- | --- |\n| AC-1 | PASS |"
    retest_table = "| ID | Platform | Result |\n| --- | --- | --- |\n"
    rows = ["| AC-1 | Linux | |", "| AC-1 | macOS | PASS |"]
    if not blank_first:
        rows.reverse()
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": pass_table}, {"body": retest_table + "\n".join(rows)}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": pass_table})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("body,comment,retest", [
    ("## 验收\n- [x] A", "验收 A：FAIL，期望结果：PASS", "验收 A：PASS"),
    ("Task description", "验收 A：FAIL，期望结果：PASS", "验收 A：PASS"),
    ("Task description", "验收 部署检查 FAIL，期望结果：PASS", "验收 部署检查：PASS"),
], ids=["body-criterion", "comment-criterion", "space-separated-failure"])
def test_plain_failure_survives_trailing_expected_pass(tickets, body, comment, retest):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": body, "comments": [{"body": comment}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": retest})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("note", ["（已接受本轮偏差）", ""], ids=["with-note", "without-note"])
def test_checked_user_accepted_keeps_criterion_name_for_retest(tickets, note):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    table = "| ID | Result |\n| --- | --- |\n"
    issue = {
        "number": 42, "state": "CLOSED", "body": f"## 验收\n- [x] 部署检查 USER_ACCEPTED{note}",
        "comments": [{"body": table + "| 部署检查 | FAIL |"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": table + "| 部署检查 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_comma_less_expected_pass_does_not_replace_plain_failure(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": "验收 部署检查 FAIL 期望结果：PASS"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "验收 部署检查：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("failure_first", [True, False], ids=["fail-first", "fail-last"])
def test_ambiguous_table_failure_requires_later_retests_in_either_row_order(tickets, failure_first):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    failure = "| 启动检查 | FAIL |"
    passes = ["| A | PASS |", "| B | PASS |"]
    rows = [failure, *passes] if failure_first else [*passes, failure]
    issue = {
        "number": 42, "state": "CLOSED",
        "body": "## 验收\n| ID | Name | Result |\n| --- | --- | --- |\n"
                "| A | 启动检查 | PASS |\n| B | 启动检查 | PASS |",
        "comments": [{"body": "| Name | Result |\n| --- | --- |\n" + "\n".join(rows)}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n" + "\n".join(passes)})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_earlier_acceptance_summary_does_not_clear_a_pending_retest(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "## 验收\n- AC-1",
        "comments": [
            {"body": "验收全部通过"},
            {"body": "| ID | Platform | Result |\n| --- | --- | --- |\n"
                     "| AC-1 | Linux | |\n| AC-1 | macOS | PASS |"},
        ],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n| AC-1 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("evidence_source", ["comment", "checkbox"])
@pytest.mark.parametrize("statement,criterion", [
    ("回执检查，预期结果：PASS，实际结果：FAIL", "回执检查"),
    ("回执检查，实际结果：FAIL，预期结果：PASS", "回执检查"),
    ("回执检查：预期 PASS，实际 FAIL", "回执检查"),
    ("延迟符合预期：FAIL", "延迟符合预期"),
], ids=["expected-first", "actual-first", "space-separated", "criterion-name"])
def test_actual_verdict_overrides_expected_value_and_keeps_criterion_name(tickets, evidence_source, statement, criterion):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {"number": 42, "state": "CLOSED", "body": "Task description", "comments": []}
    if evidence_source == "checkbox":
        issue["body"] = f"## 验收\n- [x] {statement}"
    else:
        issue["comments"] = [{"body": f"验收 {statement}"}]
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": f"验收 {criterion}：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("description", ["期望", "目标"], ids=["expected-tag", "prose"])
def test_checkbox_whitespace_pass_note_does_not_mask_failure(tickets, description):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": f"## 验收\n- [x] 回执检查：FAIL，{description} PASS（收到确认回执）", "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "验收 回执检查：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("body,comment,retest", [
    ("## 验收\n- [x] A", "验收 A（结果：FAIL，服务未启动）", "验收 A：PASS"),
    ("## 验收\n- [x] A", "A（结果：FAIL）", "验收 A：PASS"),
    ("## 验收\n- [x] A", "验收 A（结果：N/A）", "验收 A：PASS"),
    ("Task description", "验收 A（结果：N/A，纯文档）", None),
    ("Task description", "验收 有效输入应返回 PASS（结果：FAIL，服务未启动）", "验收 有效输入应返回 PASS：PASS"),
], ids=["failure", "unprefixed", "unjustified-na", "justified-na", "prose-pass"])
def test_plain_trailing_parenthetical_result_controls_cleanup(tickets, body, comment, retest):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {"number": 42, "state": "CLOSED", "body": body, "comments": [{"body": comment}]}
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.exists() == (retest is not None)
    if retest is not None:
        assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"
        issue["comments"].append({"body": retest})
        write_json(fixture, issue)
        cli(*args, "--issue", 42, "--apply", "--no-writeback")
        assert not worktree.exists()


@pytest.mark.parametrize("body,comment,criterion", [
    ("## Acceptance\n- [x] Service responds as expected", "Acceptance Service responds as expected: FAIL",
     "Service responds as expected"),
    ("Task description", "Acceptance Service responds as expected: FAIL", "Service responds as expected"),
    ("## Acceptance\n- [x] Service responds as expected: FAIL", None, "Service responds as expected"),
    ("## Acceptance\n- [x] Service reports expected status", "Acceptance Service reports expected status: FAIL",
     "Service reports expected status"),
    ("Task description", "Acceptance Receipt check, expected: PASS, actual: FAIL", "Receipt check"),
    ("Task description", "Acceptance Receipt check FAIL expected result: PASS", "Receipt check"),
], ids=["known-criterion", "new-criterion", "checkbox", "registered-expected-noun", "bare-tag", "noun-tag"])
def test_english_expected_phrase_respects_criterion_and_clause_boundaries(tickets, body, comment, criterion):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    comments = [{"body": comment}] if comment else []
    issue = {"number": 42, "state": "CLOSED", "body": body, "comments": comments}
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    comments.append({"body": f"Acceptance {criterion}: PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("checkbox", [
    "部署检查 PASS（已完成冒烟）",
    "回执检查：FAIL，期望 PASS（收到确认回执）",
    "回执检查：FAIL，上次运行 PASS（收到确认回执）",
], ids=["standalone-pass", "expected-pass", "previous-pass"])
def test_checkbox_pass_note_preserves_name_without_overriding_failure(tickets, checkbox):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {"number": 42, "state": "CLOSED", "body": f"## 验收\n- [x] {checkbox}", "comments": []}
    if checkbox.startswith("部署检查"):
        table = "| ID | Result |\n| --- | --- |\n"
        issue["comments"] = [{"body": table + "| 部署检查 | FAIL |"}]
        retest = table + "| 部署检查 | PASS |"
    else:
        retest = "验收 回执检查：PASS"
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": retest})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("labeled_first", [False, True], ids=["label-last", "label-first"])
def test_acceptance_labeled_id_includes_same_table_siblings_in_either_order(tickets, labeled_first):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    table = "| ID | Name | Platform | Result |\n| --- | --- | --- | --- |\n"
    rows = ["| R1 | 启动检查 | Linux | FAIL |", "| R1 | 验收 启动检查 | macOS | PASS |"]
    if labeled_first:
        rows.reverse()
    issue = {"number": 42, "state": "CLOSED", "body": "", "comments": [{"body": table + "\n".join(rows)}]}
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "| ID | Result |\n| --- | --- |\n| R1 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_trailing_failure_keeps_registered_criterion_binding(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "## 验收\n- [x] A",
        "comments": [{"body": "验收 A：PASS（结果：FAIL，冒烟超时）"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "验收 A：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


@pytest.mark.parametrize("body,comment,criterion", [
    ("Task description", "Acceptance Receipt check expected: PASS, actual: FAIL", "Receipt check"),
    ("Task description", "Acceptance Receipt check, expected: PASS, actual: FAIL", "Receipt check"),
    ("## Acceptance\n- [x] Receipt check expected: PASS, actual: FAIL", None, "Receipt check"),
    ("## Acceptance\n- [x] Service reports expected status: FAIL", None, "Service reports expected status"),
    ("## Acceptance\n- [x] Service reports expected status: FAIL, expected: PASS", None,
     "Service reports expected status"),
    ("## Acceptance\n- [x] Service reports expected status", "Acceptance Service reports expected status: FAIL",
     "Service reports expected status"),
], ids=["bare-comment", "punctuated-comment", "bare-checkbox", "inline-name", "inline-with-note", "registered-name"])
def test_expected_clause_contrast_preserves_actual_outcome_and_name(tickets, body, comment, criterion):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    comments = [{"body": comment}] if comment else []
    issue = {"number": 42, "state": "CLOSED", "body": body, "comments": comments}
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    comments.append({"body": f"Acceptance {criterion}: PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_delimited_checkbox_pass_preserves_name_before_historical_pass_note(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    table = "| ID | Result |\n| --- | --- |\n"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": "## 验收\n- [x] 回执检查：PASS，上次运行 PASS（收到确认回执）",
        "comments": [{"body": table + "| 回执检查 | FAIL |"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": table + "| 回执检查 | PASS |"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_unregistered_delimited_label_stays_bound_to_trailing_failure(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED", "body": "Task description",
        "comments": [{"body": "验收 A：PASS（结果：FAIL，冒烟超时）"}],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "验收 A：PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()


def test_checkbox_expected_status_failure_survives_historical_pass_note(tickets):
    repo, roots, args = tickets
    worktree = add_worktree(repo, roots["worktree"] / "issue42-source", "issue42-source")
    fixture = roots["fixtures"] / "42.json"
    issue = {
        "number": 42, "state": "CLOSED",
        "body": "## Acceptance\n- [x] Service reports expected status: FAIL，上次运行 PASS（收到确认回执）",
        "comments": [],
    }
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert worktree.is_dir()
    assert ticket_ledger(roots)["reason"] == "acceptance_incomplete_or_premature_close"

    issue["comments"].append({"body": "Acceptance Service reports expected status: PASS"})
    write_json(fixture, issue)
    cli(*args, "--issue", 42, "--apply", "--no-writeback")
    assert not worktree.exists()
