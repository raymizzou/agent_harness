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
if "--paginate" in args:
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
    cli(*args, "--issue", 42, "--apply", "--gh-bin", gh, "--host-label", "test-host",
        "--comment-footer", "Example attribution", code=1)
    prior = ticket_ledger(roots)
    assert not wt.exists()
    assert prior["paths"][str(wt)]["status"] == "freed"
    assert prior["writeback_pending"] is True
    assert prior["paths"][str(missing)]["reason"] == "unknown_missing_without_freed_record"
    offline.unlink()

    cli(*args, "--reconcile", "--apply", "--gh-bin", gh, "--host-label", "test-host",
        "--comment-footer", "Example attribution")
    report = ticket_ledger(roots)
    assert report["status"] == "completed"
    assert report["paths"][str(wt)]["status"] == "already_freed"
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
    assert mutations == ["POST", "POST", "PATCH"]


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
    for number in range(1, 5):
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
    threads(home, [thread(i, rollout=Path(str(residue[i][0]).removesuffix(".zst"))) for i in range(1, 4)])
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
    assert set(preview["candidates"]) == {uid(1), uid(2), uid(3)}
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
    assert calls.read_text().splitlines() == [uid(2), uid(3)]
    assert all(path.is_file() for i in (1, 2, 4) for path in residue[i])
    assert not any(path.exists() for path in residue[3])
    with sqlite3.connect(home / "state_5.sqlite") as db:
        assert {row[0] for row in db.execute("SELECT id FROM threads")} == {uid(1), uid(2)}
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


def test_d5_public_repository_hygiene():
    import re

    forbidden_names = [
        "open" + "_trader", "open" + "-trader", "open" + "trader",
        "lp" + "-v2", "trend" + "_v3", "trend" + "-animals", "grok" + "-bot",
    ]
    forbidden_issue_numbers = [600 + 43, 500 + 7, 500 + 48]
    forbidden_issues = re.compile(
        r"(?i)(?<![a-z0-9])(?:#|tk|issue[-_]?)?(?:"
        + "|".join(map(str, forbidden_issue_numbers)) + r")(?![a-z0-9])",
    )
    private_path = str(Path.home()) + "/"
    skill = ROOT / "skills/post-close-cleanup"
    readme = ROOT / "README.md"
    diff = git(ROOT, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
               "--unified=0", "origin/main", "--", "README.md").splitlines()
    first_hunk = next((i for i, line in enumerate(diff) if line.startswith("@@ ")), len(diff))
    readme_additions = "\n".join(line[1:] for line in diff[first_hunk:] if line.startswith("+"))
    paths = [readme, *skill.rglob("*"), *Path(__file__).parent.rglob("*")]
    for path in sorted(set(paths)):
        if not path.is_file() or path.suffix not in {".md", ".py", ".json", ".toml"}:
            continue
        content = readme_additions if path == readme else path.read_text()
        assert private_path not in content, path.relative_to(ROOT)
        assert not any(token in content.lower() for token in forbidden_names), path.relative_to(ROOT)
        assert not forbidden_issues.search(content), path.relative_to(ROOT)
        assert all(line == line.rstrip() for line in content.splitlines()), path.relative_to(ROOT)
    assert (skill / "SKILL.md").is_file()
    assert (skill / "CHANGELOG.md").is_file()
    assert not list(skill.rglob("test_*.py"))
    assert os.access(SCRIPT, os.X_OK)
    assert "](skills/post-close-cleanup/SKILL.md)" in readme.read_text()
    git(ROOT, "diff", "--check")
