import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills/post-close-cleanup"
SCRIPT = SKILL / "scripts/post_close_cleanup.py"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo, worktrees, evidence, launch = (
        tmp_path / name for name in ("repo", "worktrees", "evidence", "LaunchAgents")
    )
    for directory in (repo, worktrees, evidence, launch):
        directory.mkdir()

    def git(*args, cwd=repo):
        return subprocess.check_output(["git", "-C", cwd, *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Example")
    git("config", "user.email", "example@example.invalid")
    (repo / ".gitignore").write_text(".venv\n*.sqlite3\n")
    git("add", ".gitignore")
    git("commit", "-qm", "initial")
    git("update-ref", "refs/remotes/origin/main", "HEAD")

    def worktree(path):
        git("worktree", "add", "-q", "--detach", path, "main")
        return path

    def plist(*values):
        (launch / "example.plist").write_bytes(plistlib.dumps({"ProgramArguments": values}))

    issue = tmp_path / "issue.json"
    issue.write_text(json.dumps(dict(number=42, state="CLOSED", title="Example",
                                     body="", comments=[], url="https://example.invalid/42")))
    gh = tmp_path / "gh"
    gh.write_text(f"""#!{sys.executable}
import json, pathlib, sys
root = pathlib.Path(__file__).parent
with (root / 'gh.log').open('a') as log:
    print(json.dumps(sys.argv[1:]), file=log)
if sys.argv[1:3] == ['issue', 'view']:
    print((root / 'issue.json').read_text())
    raise SystemExit
if sys.argv[1] == 'api':
    saved = root / 'comment.json'
    existing = json.loads(saved.read_text()) if saved.exists() else None
    if '--paginate' in sys.argv:
        assert sys.argv[2].endswith('/issues/42/comments')
        assert '--slurp' in sys.argv
        issue = json.loads((root / 'issue.json').read_text())
        body = 'Another comment' if issue.get('body') is not None else None
        print(json.dumps([[dict(id=7, body=body)], [existing] if existing else []]))
        raise SystemExit
    if (root / 'fail-write').exists():
        raise SystemExit(1)
    method = sys.argv[sys.argv.index('-X') + 1]
    assert (method, existing is None) in [('POST', True), ('PATCH', False)]
    assert sys.argv[2].endswith('/issues/42/comments' if method == 'POST' else '/issues/comments/9')
    comment = dict(id=9, body=json.load(sys.stdin)['body'],
                   html_url='https://example.invalid/42#issuecomment-9')
    saved.write_text(json.dumps(comment))
    print(json.dumps(comment))
    raise SystemExit
raise SystemExit(1)
""")
    gh.chmod(0o755)
    options = dict(repo="example/project", repo_root=str(repo), worktree_root=[str(worktrees)],
                   evidence_root=[str(evidence)], launchd_dir=[str(launch)], gh_bin=str(gh))

    def invoke(*args, options=options, issue_number=42):
        argv = [sys.executable, str(SCRIPT), "ticket", "--issue", str(issue_number), "--json"]
        for key, values in options.items():
            for value in values if isinstance(values, list) else [values]:
                argv.extend(["--" + key.replace("_", "-"), value])
        return subprocess.run([*argv, *args], capture_output=True, text=True)

    def run(*args, code=0, **kwargs):
        result = invoke(*args, **kwargs)
        assert result.returncode == code, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    return repo, worktrees, evidence, worktree, git, plist, issue, options, invoke, run


def retained(result, path, reason):
    assert {"path": str(path), "reason": reason} in result["retained"]


def test_cleans_only_eligible_children(sandbox):
    repo, _, evidence, worktree, git, plist, _, _, _, run = sandbox
    container = evidence / "ticket42-report.ANf0b3HI"
    container.mkdir()
    merged = worktree(container / "merged")
    (merged / ".venv").symlink_to(repo, target_is_directory=True)
    for name in ("accept-01", "accept02", "b01", "accept-active", "deploy570", "publication"):
        (container / name).mkdir()
    (container / "publication" / "report.html").write_text("evidence")
    current = repo / "current"
    current.symlink_to(container / "accept-active", target_is_directory=True)
    plist(f"PATH={current}/bin:/usr/bin")
    result = run("--apply", "--no-writeback")
    assert set(result["freed"]) == {str(merged), str(container / "accept-01"), str(container / "accept02")}
    assert not any(Path(path).exists() for path in result["freed"])
    assert str(merged) not in git("worktree", "list", "--porcelain")
    assert (repo / ".gitignore").is_file()
    retained(result, container, "contains_retained_children")
    retained(result, container / "accept-active", "active_or_service_referenced")
    retained(result, container / "deploy570", "different_issue")
    retained(result, container / "publication", "sole_or_fixed_evidence")
    retained(result, container / "b01", "contains_retained_children")


def test_preserves_worktree_and_protected_path_guards(sandbox):
    _, worktrees, evidence, worktree, git, _, _, _, _, run = sandbox
    dirty, unique, ignored, pending, cited = [
        worktree(worktrees / f"unnamed-{name}") for name in ("dirty", "unique", "ignored", "pending", "cited")
    ]
    (dirty / "local.txt").write_text("untracked")
    git("commit", "--allow-empty", "-qm", "unique", cwd=unique)
    (ignored / "local.sqlite3").write_text("database")
    container = evidence / "ticket42"
    protected = container / "accept-01"
    protected.mkdir(parents=True)
    (container / "STATE.json").write_text(json.dumps({
        "issue_url": "https://example.invalid/example/project/issues/42",
        "registered_paths": [str(path) for path in (dirty, unique, ignored, pending, cited)],
        "pending_followup": {"worktree": str(pending)},
    }))
    issue = evidence.parent / "issue.json"
    data = json.loads(issue.read_text())
    data["comments"] = [{"body": f"Keep the evidence at `{cited / 'tracked.txt'}`."}]
    issue.write_text(json.dumps(data))
    result = run("--apply", "--no-writeback", "--protected-path", str(protected / "output"))
    for folder, reason in ((dirty, "dirty_or_untracked_worktree"), (unique, "unmerged_unique_commits"),
                           (ignored, "protected_or_unknown_ignored_files"), (pending, "pending_followup"),
                           (protected, "protected_path"), (cited, "issue_referenced_evidence")):
        assert folder.is_dir()
        retained(result, folder, reason)
    assert result["freed"] == []


def test_open_preview_counts_once_and_apply_is_read_only(sandbox):
    _, _, evidence, _, _, plist, issue, _, _, run = sandbox
    container = evidence / "ticket42.X8yt5KQp"
    copy = container / "accept-01"
    copy.mkdir(parents=True)
    (copy / "data").write_bytes(b"123456789")
    plist(f"HOME={evidence.parent}")
    data = json.loads(issue.read_text())
    issue.write_text(json.dumps({**data, "state": "OPEN"}))
    preview = run("--preview")
    assert preview["eligible"] == [str(container)]
    assert preview["eligible_logical_bytes"] == 9
    applied = run("--apply")
    assert applied["freed"] == []
    retained(applied, copy, "issue_not_closed")
    retained(applied, container, "issue_not_closed")
    assert (copy / "data").read_bytes() == b"123456789"
    assert all(json.loads(line)[:2] == ["issue", "view"]
               for line in (issue.parent / "gh.log").read_text().splitlines())


def test_shared_config_and_invalid_overrides(sandbox):
    _, _, evidence, _, _, _, issue, options, invoke, run = sandbox
    copy = evidence / "ticket42" / "accept-01"
    copy.mkdir(parents=True)
    config = issue.parent / "config.json"
    valid = {**options, "host_label": "test.host-1", "comment_footer": "Example", "no_writeback": True}
    config.write_text(json.dumps(valid))
    assert run("--config", str(config), options={})["eligible"] == [str(copy.parent)]
    for extra in ({"unexpected": True}, {"apply": True}, {"worktree_root": "oops"},
                  {"host_label": "bad host"}, {"no_writeback": 1}):
        config.write_text(json.dumps({**valid, **extra}))
        assert invoke("--config", str(config), options={}).returncode == 2
    config.write_text(json.dumps(valid))
    assert invoke("--config", str(config), options={}, issue_number=0).returncode == 2
    assert invoke("--config", str(config), "--host-label", "bad/host", options={}).returncode == 2


def test_writeback_is_paginated_idempotent_and_reports_failure(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    copy = evidence / "ticket42" / "accept-01"
    comment = issue.parent / "comment.json"
    opts = ("--apply", "--host-label", "test-host", "--comment-footer", "Example footer")
    for payload in (b"data", b"new data"):
        copy.mkdir(parents=True)
        (copy / "data").write_bytes(payload)
        result = run(*opts)
        assert result["comment_url"] == "https://example.invalid/42#issuecomment-9"
        assert result["reclaimed_logical_bytes"] == len(payload)
        body = json.loads(comment.read_text())["body"]
        assert body.startswith("<!-- post-close-cleanup:host=test-host:issue=42 -->")
        assert f"Reclaimed logical bytes: {len(payload)}" in body
        assert re.search(r"Container free delta: -?\d+", body)
        assert str(copy) in body and body.endswith("Example footer")
    calls = [json.loads(line) for line in (issue.parent / "gh.log").read_text().splitlines()]
    assert [call[call.index("-X") + 1] for call in calls if "-X" in call] == ["POST", "PATCH"]
    (issue.parent / "fail-write").touch()
    copy.mkdir(parents=True)
    failed = run(*opts, code=1)
    assert failed["status"] == "partial" and str(copy) in failed["freed"]
    assert not copy.exists()


def test_writeback_caps_itemization_and_preserves_marker_and_footer(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    copy = task / "accept-01"
    copy.mkdir(parents=True)
    for index in range(1000):
        (task / f"report-{index:04d}-{'a' * 60}.html").touch()

    footer = "Example footer\n"
    result = run("--apply", "--host-label", "test-host", "--comment-footer", footer)
    body = json.loads((issue.parent / "comment.json").read_text())["body"]
    all_items = [f"- Removed `{copy}`"] + [
        f"- Retained `{item['path']}` ({item['reason']})" for item in result["retained"]
    ]
    assert len("\n".join(all_items)) > 65_536
    assert len(body) <= 60_000
    assert body.startswith("<!-- post-close-cleanup:host=test-host:issue=42 -->\n")
    assert body.endswith("\n" + footer)
    written_items = [line for line in body.splitlines() if line.startswith(("- Retained ", "- Removed "))]
    assert written_items and written_items == all_items[:len(written_items)]
    assert f"- ... ({len(all_items) - len(written_items)} more items)\n{footer}" in body


def test_symlinks_never_expose_external_targets(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    outside = evidence.parent / "outside"
    (outside / "ticket42").mkdir(parents=True)
    (outside / "ticket42" / "private").write_text("keep")
    root_link = evidence.parent / "evidence-link"
    root_link.symlink_to(outside, target_is_directory=True)
    task = evidence / "ticket42"
    disposable = task / "accept-real"
    disposable.mkdir(parents=True)
    (disposable / "external").symlink_to(outside, target_is_directory=True)
    copy_link = task / "accept-link"
    copy_link.symlink_to(outside, target_is_directory=True)
    archive_copy = task / "accept-archive"
    archive_copy.mkdir()
    (archive_copy / "export.tar.gz").write_text("keep archive")
    result = run("--apply", "--no-writeback", "--evidence-root", str(evidence), "--evidence-root", str(root_link))
    assert not disposable.exists() and not (disposable / "external").is_symlink()
    assert (outside / "ticket42" / "private").read_text() == "keep"
    assert root_link.is_symlink()
    retained(result, copy_link, "symlink_path")
    retained(result, archive_copy, "sole_or_fixed_evidence")


def test_d5_public_hygiene():
    readme = ROOT / "README.md"
    baseline = subprocess.check_output(["git", "-C", ROOT, "show", "origin/main:README.md"])
    status = re.compile(rb"(?ms)^## " + "状态".encode() + rb"\n.*?(?=^## |\Z)")
    assert status.search(readme.read_bytes()).group() == status.search(baseline).group()
    assert all((SKILL / name).is_file() for name in ("SKILL.md", "CHANGELOG.md"))
    word_file = os.environ.get("D5_FORBIDDEN_WORDS_FILE")
    if not word_file:
        pytest.skip("Set D5_FORBIDDEN_WORDS_FILE for the deployment-specific scan")
    words = [line.strip().casefold() for line in Path(word_file).read_text().splitlines() if line.strip()]
    assert words
    for location in (SKILL, ROOT / "tests"):
        for path in location.rglob("*"):
            if path.is_file():
                content = path.read_text().casefold()
                assert not any(word in content for word in words), path.relative_to(ROOT)


def test_calibrates_nested_worktree_ownership(sandbox):
    repo, _, evidence, worktree, git, plist, issue, _, _, run = sandbox
    (repo / "index.html").write_text("<main>Tracked source</main>")
    (repo / ".gitignore").write_text(".venv\n*.sqlite3\n.code-review-graph/\n.cache/\n")
    git("add", ".gitignore", "index.html")
    git("commit", "-qm", "add tracked web source")
    git("update-ref", "refs/remotes/origin/main", "HEAD")

    task = evidence / "kelly42-report.ANf0b3HI"
    wrapper = task / "accept-group.KcQqnvmI"
    merged = wrapper / "public"
    branch = "feat/kelly42-auto-danger-ui9gzt44-Ql43VK3F-20261203-" + "1234567890" * 4
    git("worktree", "add", "-q", "-b", branch, merged, "main")
    detached = worktree(wrapper / "build" / "detached")
    for directory, file in ((".code-review-graph", "graph.db"), (".cache", "cache.bin")):
        (merged / directory).mkdir()
        (merged / directory / file).write_bytes(b"generated")
    foreign = worktree(task / "accept573.5ja60sft" / "public")
    unrelated = worktree(evidence / "ticket99" / "public")
    kept_wrapper = task / "accept-evidence" / "build"
    sibling = worktree(kept_wrapper / "public")
    (kept_wrapper / "report.html").write_text("evidence")
    guarded = task / "accept-service"
    guarded.mkdir()
    plist(f"cd {guarded}&&./run.sh")
    issue.write_text(json.dumps({**json.loads(issue.read_text()), "body": None, "comments": [{"body": None}]}))

    preview = run()
    assert preview["eligible"] == sorted(map(str, (wrapper, sibling)))
    assert str(unrelated) not in {item["path"] for item in preview["retained"]}
    retained(preview, foreign, "different_issue")
    retained(preview, guarded, "active_or_service_referenced")
    applied = run("--apply")
    assert applied["comment_url"] == "https://example.invalid/42#issuecomment-9"
    assert set(applied["freed"]) == set(map(str, (merged, detached, detached.parent, wrapper, sibling)))
    assert not wrapper.exists()
    assert (kept_wrapper / "report.html").read_text() == "evidence"
    assert (foreign / "index.html").read_text() == "<main>Tracked source</main>"
    assert (unrelated / "index.html").read_text() == "<main>Tracked source</main>"
    assert guarded.is_dir()
    assert git("rev-parse", f"refs/heads/{branch}") == git("rev-parse", "main")


def test_r01_01_keeps_copy_with_tracked_files(sandbox):
    repo, _, _, _, git, _, _, _, _, run = sandbox
    evidence = repo / "evidence"
    copy = evidence / "ticket42" / "build"
    clean = copy.with_name("dist")
    copy.mkdir(parents=True)
    clean.mkdir()
    tracked = copy / "result.txt"
    tracked.write_text("tracked output")
    (clean / "result.txt").write_text("replaceable")
    git("add", "--", tracked)
    git("commit", "-qm", "track evidence fixture")
    opts = ("--evidence-root", str(evidence), "--no-writeback")
    for mode in ("--preview", "--apply"):
        result = run(mode, *opts)
        retained(result, copy, "protected_path")
        assert result["eligible"] == [str(clean)]
        assert tracked.read_text() == "tracked output"
    assert not clean.exists()


def test_r01_02_keeps_worktree_registered_by_two_issues(sandbox):
    _, worktrees, evidence, worktree, git, _, _, _, _, run = sandbox
    shared = worktree(worktrees / "shared")
    alias = evidence.parent / "shared-alias"
    alias.symlink_to(shared, target_is_directory=True)
    for number, path in ((42, shared), (99, alias)):
        directory = evidence / f"ticket{number}"
        directory.mkdir()
        (directory / "STATE.json").write_text(json.dumps({"issue_number": number, "registered_paths": [str(path)]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, shared, "different_issue")
        assert result["eligible"] == []
        assert str(shared) in git("worktree", "list", "--porcelain")


def test_r01_03_keeps_foreign_directories_and_files_inside_copies(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    foreign_dir = task / "accept-run" / "ticket99" / "result.txt"
    foreign_file = task / "accept-other" / "issue99.txt"
    ordinary_file = task / "accept-clean" / "test-run-1" / "part-2.txt"
    for path in (foreign_dir, foreign_file, ordinary_file):
        path.parent.mkdir(parents=True)
        path.write_text("data")
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, foreign_dir.parents[1], "different_issue")
        retained(result, foreign_file.parent, "different_issue")
        assert result["eligible_logical_bytes"] == 4
        assert foreign_dir.read_text() == foreign_file.read_text() == "data"
    assert not ordinary_file.exists()


def test_r01_04_keeps_nested_git_checkout_in_ignored_cache(sandbox):
    repo, worktrees, _, worktree, git, _, _, _, _, run = sandbox
    candidate = worktree(worktrees / "ticket42")
    with (repo / ".git/info/exclude").open("a") as exclude:
        exclude.write("\n.cache/\n")
    nested = candidate / ".cache" / "checkout"
    nested.mkdir(parents=True)
    git("init", "-q", nested)
    (nested / "local.txt").write_text("uncommitted")
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, candidate, "contains_retained_children")
        assert result["eligible"] == []
        assert (nested / ".git").is_dir()
        assert (nested / "local.txt").read_text() == "uncommitted"


def test_r01_05_protects_launchagent_pathstate_keys(sandbox):
    _, _, evidence, _, _, _, _, options, _, run = sandbox
    ready = evidence / "ticket42" / "accept-service" / "ready"
    ready.parent.mkdir(parents=True)
    ready.write_text("ready")
    launchd = Path(options["launchd_dir"][0])
    (launchd / "pathstate.plist").write_bytes(plistlib.dumps({"KeepAlive": {"PathState": {str(ready): True}}}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, ready.parent, "active_or_service_referenced")
        assert ready.read_text() == "ready"


def test_r01_06_protects_both_followup_fields(sandbox):
    _, worktrees, evidence, worktree, _, _, _, _, _, run = sandbox
    first, second = [worktree(worktrees / name) for name in ("first", "second")]
    task = evidence / "ticket42"
    task.mkdir()
    (task / "STATE.json").write_text(json.dumps({
        "issue": 42,
        "registered_paths": [str(first), str(second)],
        "pending_followup": {"worktree": str(first)},
        "followup": {"worktree": str(second)},
    }))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, first, "pending_followup")
        retained(result, second, "pending_followup")
        assert not result["eligible"]
        assert first.is_dir() and second.is_dir()


def test_r01_07_keeps_registered_worktree_for_url_only_followup(sandbox):
    _, worktrees, evidence, worktree, _, _, _, _, _, run = sandbox
    candidate = worktree(worktrees / "shared")
    task = evidence / "ticket42"
    copy = task / "accept-run"
    copy.mkdir(parents=True)
    (task / "STATE.json").write_text(json.dumps({
        "issue": 42,
        "worktree_path": str(candidate),
        "pending_followup": "https://example.invalid/example/project/issues/99?target=/srv/other",
    }))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, candidate, "pending_followup")
        retained(result, copy, "pending_followup")
        assert result["eligible"] == []
        assert candidate.is_dir() and copy.is_dir()


def test_r01_08_protects_bare_paths_with_sentence_punctuation(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    plain, literal = (task / "accept-run", task / "accept-literal,")
    exact, stem = (task / "accept-exact!", task / "accept-exact")
    for path in (plain, literal, exact, stem):
        path.mkdir(parents=True)
        (path / "result.txt").write_text("preserve the evidence")
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"Keep {plain}.",
                                 "comments": [{"body": f"Keep {literal}"}, {"body": f"Keep `{exact}`"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        for path in (plain, literal, exact):
            retained(result, path, "issue_referenced_evidence")
            assert (path / "result.txt").read_text() == "preserve the evidence"
        assert result["eligible"] == [str(stem)]
    assert not stem.exists()


def test_r01_09_counts_nested_roots_once_and_removes_inside_out(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    nested_root = evidence / "ticket42"
    copy = nested_root / "accept42"
    data = copy / "build" / "data"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"123456789")
    opts = ("--evidence-root", str(nested_root), "--no-writeback")
    preview = run("--preview", *opts)
    assert preview["eligible"] == [str(copy)]
    assert preview["eligible_logical_bytes"] == 9
    applied = run("--apply", *opts)
    assert applied["status"] == "ok" and applied["errors"] == []
    assert applied["reclaimed_logical_bytes"] == 9
    assert applied["freed"] == [str(data.parent), str(copy)]
    assert not copy.exists() and nested_root.is_dir()


def test_r01_10_prunable_worktree_does_not_block_cleanup(sandbox):
    _, worktrees, evidence, worktree, git, _, _, _, _, run = sandbox
    missing = worktree(worktrees / "ticket42-stale")
    moved = missing.with_name("relocated")
    missing.rename(moved)
    assert "prunable " in git("worktree", "list", "--porcelain")
    copy = evidence / "ticket42" / "accept-clean"
    copy.mkdir(parents=True)
    (copy / "data").write_bytes(b"replaceable")
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, missing, "unregistered_worktree")
        assert result["status"] == "ok"
        assert moved.is_dir()
    assert not copy.exists()
    assert str(missing) in git("worktree", "list", "--porcelain")


def test_r01_11_cleans_copy_siblings_in_owned_wrappers(sandbox):
    _, _, evidence, worktree, _, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    wrapper = task / "accept-group"
    merged = worktree(wrapper / "public")
    copy = wrapper / "rerun-local"
    copy.mkdir()
    (copy / "data").write_text("replaceable")
    evidence_worktree = worktree(task / "accept-evidence" / "public")
    archive = evidence_worktree.with_name("accept-archive") / "export.tar.gz"
    archive.parent.mkdir()
    archive.write_text("keep archive")

    preview = run("--preview")
    assert preview["eligible"] == sorted(map(str, (wrapper, evidence_worktree)))
    retained(preview, archive.parent, "sole_or_fixed_evidence")
    applied = run("--apply", "--no-writeback")
    assert set(applied["freed"]) == set(map(str, (merged, copy, wrapper, evidence_worktree)))
    assert not wrapper.exists() and archive.read_text() == "keep archive"


def test_r01_12_acceptance_run_is_a_disposable_copy(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    copy = task / "acceptance-run"
    report = task / "acceptance-evidence" / "report.html"
    copy.mkdir(parents=True)
    report.parent.mkdir()
    report.write_text("acceptance evidence")
    (copy / "result.txt").write_text("replaceable")

    preview = run("--preview")
    assert preview["eligible"] == [str(copy)]
    retained(preview, report.parent, "sole_or_fixed_evidence")
    applied = run("--apply", "--no-writeback")
    assert applied["freed"] == [str(copy)]
    assert not copy.exists() and report.read_text() == "acceptance evidence"


def test_r01_13_keeps_locked_worktree_and_unregistered_git_copy(sandbox):
    _, worktrees, evidence, worktree, git, _, _, _, _, run = sandbox
    locked = worktree(worktrees / "ticket42-locked")
    git("worktree", "lock", locked)
    copy = evidence / "ticket42" / "accept-run"
    copy.mkdir(parents=True)
    git("init", "-q", copy)
    content = copy / "local.txt"
    content.write_text("local Git checkout")

    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, locked, "active_or_service_referenced")
        retained(result, copy, "unregistered_worktree")
        assert result["eligible"] == []
        assert result["freed"] == []
        assert str(locked) in git("worktree", "list", "--porcelain")
        assert (copy / ".git").is_dir() and content.read_text() == "local Git checkout"


@pytest.mark.parametrize("nested", [False, True])
def test_r02_01_shared_registration_in_state_without_issue_number(sandbox, nested):
    _, worktrees, evidence, worktree, git, _, _, _, _, run = sandbox
    shared = worktree(worktrees / "shared")
    current, foreign = evidence / "ticket42", evidence / "ticket99"
    if nested:
        foreign /= "handoffs"
    current.mkdir()
    foreign.mkdir(parents=True)
    state = {"registered_paths": [str(shared)]}
    (current / "STATE.json").write_text(json.dumps({**state, "issue_number": 42}))
    (foreign / "STATE.json").write_text(json.dumps(state))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, shared, "different_issue")
        assert not result["eligible"]
        assert str(shared) in git("worktree", "list", "--porcelain")


def test_r02_02_copy_preserves_dot_prefixed_explicit_ticket_tag(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    copy = task / "accept-run"
    foreign = copy / "build.issue99" / "result.txt"
    ordinary = task / "accept-clean" / "test-run-1" / "part-2.txt"
    for path in (foreign, ordinary):
        path.parent.mkdir(parents=True)
        path.write_text("data")
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, copy, "different_issue")
        assert result["eligible_logical_bytes"] == 4
        assert foreign.read_text() == "data"
    assert not ordinary.exists()


def test_r02_03_chinese_punctuation_delimits_paths_without_spaces(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    endpoint, clause, exact, stem = [task / name for name in (
        "accept-end", "accept-clause", "accept-literal，归档", "accept-literal",
    )]
    for path in (endpoint, clause, exact, stem):
        path.mkdir(parents=True)
        (path / "result.txt").write_text("data")
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"请保留 {endpoint}。",
                                 "comments": [{"body": f"请保留 {clause}，稍后复查，并保留 `{exact}`。"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        assert result["eligible"] == [str(stem)]
        for path in (endpoint, clause, exact):
            retained(result, path, "issue_referenced_evidence")
            assert (path / "result.txt").read_text() == "data"
    assert not stem.exists()


def test_r02_04_file_uris_protect_local_paths_and_ignore_remote_hosts(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    plain, local, quoted, linked, remote = [task / name for name in (
        "accept-plain", "accept-local", "accept-quoted space", "accept-linked", "accept-remote",
    )]
    for path in (plain, local, quoted, linked, remote):
        path.mkdir(parents=True)
        (path / "result.txt").write_text("data")
    localhost = quoted.as_uri().replace("file://", "file://localhost", 1)
    remote_link = "file://otherhost" + remote.as_posix()
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"保留 {local.as_uri()}，稍后复查",
                                 "comments": [{"body": f"Keep {plain.as_uri()}. and \"{localhost}\""},
                                              {"body": f"[Evidence]({linked.as_uri()}) and {remote_link}"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        assert result["eligible"] == [str(remote)]
        for path in (plain, local, quoted, linked):
            retained(result, path, "issue_referenced_evidence")
            assert (path / "result.txt").read_text() == "data"
    assert not remote.exists()


@pytest.mark.parametrize("foreign_registration", [False, True])
def test_r02_05_nested_roots_keep_direct_copy_contents_in_the_plan(sandbox, foreign_registration):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    nested_root = evidence / "ticket42"
    copy = nested_root / "accept42"
    data = copy / "result.txt"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"123456789")
    (nested_root / "HANDOVER.md").write_text("keep the issue directory")
    if foreign_registration:
        foreign = evidence / "ticket99"
        foreign.mkdir()
        (foreign / "STATE.json").write_text(json.dumps({"registered_paths": [str(data)], "issue_number": 99}))
    nested_opts = ("--evidence-root", str(nested_root))
    for opts in ((), nested_opts):
        result = run("--preview", *opts)
        if foreign_registration:
            assert result["eligible_logical_bytes"] == 0
            retained(result, copy, "different_issue")
        else:
            assert result["eligible_logical_bytes"] == 9
            assert result["eligible"] == [str(copy)]

    applied = run("--apply", "--no-writeback", *nested_opts)
    assert applied["status"] == "ok" and applied["errors"] == []
    if foreign_registration:
        retained(applied, copy, "different_issue")
        assert not applied["freed"] and data.read_bytes() == b"123456789"
    else:
        assert applied["freed"] == [str(copy)] and not copy.exists()
    assert nested_root.is_dir()


def test_r02_05_nested_roots_keep_safe_recursive_copy_cleanup(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    nested_root = evidence / "ticket42"
    copy = nested_root / "accept42"
    data = copy / "test-run-1" / "result.txt"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"123456789")
    (nested_root / "HANDOVER.md").write_text("keep the issue directory")
    (copy / "build").symlink_to(issue.parent, target_is_directory=True)
    nested_opts = ("--evidence-root", str(nested_root))
    previews = [run("--preview", *opts) for opts in ((), nested_opts)]
    assert all(plan["eligible"] == [str(copy)] for plan in previews)
    assert previews[0]["eligible_logical_bytes"] == previews[1]["eligible_logical_bytes"]
    applied = run("--apply", "--no-writeback", *nested_opts)
    assert applied["freed"] == [str(copy)] and not copy.exists()
    assert issue.is_file()


def test_r03_01_foreign_acceptance_children_stay_protected(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    copy = task / "accept42"
    foreign = copy / "accept573" / "result.txt"
    ordinary = task / "accept42-ordinary" / "test-run-1" / "result.txt"
    for path in (foreign, ordinary):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"123456789")
    single = run("--preview")
    retained(single, copy, "different_issue")
    assert single["eligible_logical_bytes"] == 9
    nested = ("--evidence-root", str(task))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback", *nested)
        retained(result, foreign.parent, "different_issue")
        retained(result, copy, "contains_retained_children")
        assert result["eligible_logical_bytes"] == 9
        assert foreign.read_bytes() == b"123456789"
    assert not ordinary.exists()


@pytest.mark.parametrize("root_name", ["ticket99", "work2"])
def test_r03_02_state_inherits_only_explicit_ticket_tags_from_scan_root(sandbox, root_name):
    _, worktrees, evidence, worktree, git, _, _, options, _, run = sandbox
    shared = worktree(worktrees / "shared")
    local_root, other_root = evidence / "current", evidence / root_name
    local_state, other_state = local_root / "ticket42" / "STATE.json", other_root / "handoffs" / "STATE.json"
    for state in (local_state, other_state):
        state.parent.mkdir(parents=True)
        data = {"registered_paths": [str(shared)]}
        if state == local_state:
            data["issue_number"] = 42
        state.write_text(json.dumps(data))
    opts = {**options, "evidence_root": [str(local_root), str(other_root)]}
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback", options=opts)
        if root_name == "ticket99":
            retained(result, shared, "different_issue")
            assert not result["eligible"]
        else:
            assert result["eligible"] == [str(shared)]
    assert (str(shared) in git("worktree", "list", "--porcelain")) == (root_name == "ticket99")


def test_r03_03_separates_adjacent_file_uris_without_losing_internal_brackets(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    first, second, third, fourth, bracketed = [task / name for name in (
        "accept-a", "accept-b", "accept-c", "accept-d", "accept-交付（定稿）",
    )]
    folders = (first, second, third, fourth, bracketed)
    for directory in folders:
        directory.mkdir(parents=True)
        (directory / "result.txt").write_text("evidence")
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"请保留 {first.as_uri()}、{second.as_uri()}。",
                                 "comments": [{"body": f"Keep {third.as_uri()},{fourth.as_uri()}."},
                                              {"body": f"请保留 file://{bracketed / 'result.txt'}。"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        for directory in folders:
            retained(result, directory, "issue_referenced_evidence")
            assert (directory / "result.txt").read_text() == "evidence"
        assert result["eligible"] == []


def test_r03_04_bare_paths_keep_internal_brackets_and_literal_commas(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    file_ref, dir_ref, wrapped, literal, clean = [task / name for name in (
        "accept-交付（定稿）", "accept-复核【定稿】", "accept-notes", "accept-with,comma", "accept-clean",
    )]
    for path in (file_ref, dir_ref, wrapped, literal, clean):
        path.mkdir(parents=True)
        (path / "result.txt").write_text("evidence")
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"请保留 {file_ref / 'result.txt'}",
                                 "comments": [{"body": f"请保留 {dir_ref}。"},
                                              {"body": f"（请保留 {wrapped}）。"},
                                              {"body": f"Keep {literal}"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        for path in (file_ref, dir_ref, wrapped, literal):
            retained(result, path, "issue_referenced_evidence")
            assert (path / "result.txt").read_text() == "evidence"
        assert result["eligible"] == [str(clean)]
    assert not clean.exists()


def test_r03_05_foreign_registered_directory_protects_its_worktree(sandbox):
    _, _, evidence, worktree, git, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    wrapper = task / "accept-group"
    public = worktree(wrapper / "public")
    clean = task / "accept-clean"
    clean.mkdir()
    (clean / "result.txt").write_bytes(b"123456789")
    state = evidence / "ticket99" / "STATE.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"issue_number": 99,
                                 "registered_paths": [str(wrapper), str(evidence), str(evidence.parent), "/"]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        retained(result, wrapper, "different_issue")
        retained(result, public, "different_issue")
        assert result["eligible"] == [str(clean)]
        assert str(public) in git("worktree", "list", "--porcelain")
    assert public.is_dir() and not clean.exists()


def test_r04_01_outer_scan_root_supplies_explicit_registration_owner(sandbox):
    _, worktrees, evidence, worktree, git, _, _, options, _, run = sandbox
    shared = worktree(worktrees / "shared")
    local_root, outer = evidence / "current", evidence / "ticket99"
    inner = outer / "handoffs"
    local_state, outer_state = local_root / "ticket42" / "STATE.json", inner / "STATE.json"
    for state, fields in ((local_state, {"issue_number": 42}), (outer_state, {})):
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({**fields, "registered_paths": [str(shared)]}))
    opts = {**options, "evidence_root": [str(local_root), str(outer), str(inner)]}
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback", options=opts)
        retained(result, shared, "different_issue")
        assert not result["eligible"]
        assert str(shared) in git("worktree", "list", "--porcelain")


@pytest.mark.parametrize("source", ["state", "citation"])
def test_r04_02_specific_inner_scan_root_references_still_protect_children(sandbox, source):
    _, _, evidence, worktree, git, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    inner = task / "accept-group"
    public = worktree(inner / "public")
    clean = task / "accept-clean"
    clean.mkdir()
    (clean / "result.txt").write_bytes(b"123456789")
    if source == "state":
        foreign = evidence / "ticket99" / "STATE.json"
        foreign.parent.mkdir()
        foreign.write_text(json.dumps({"issue_number": 99, "registered_paths": [str(inner), str(evidence), "/"]}))
    else:
        issue.write_text(json.dumps({**json.loads(issue.read_text()), "body": f"Keep {inner}. Root: {evidence}."}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--evidence-root", str(inner), "--no-writeback")
        if source == "state":
            retained(result, inner, "different_issue")
        retained(result, public, "different_issue" if source == "state" else "issue_referenced_evidence")
        assert result["eligible"] == [str(clean)]
        assert str(public) in git("worktree", "list", "--porcelain")
    assert inner.is_dir() and public.is_dir() and not clean.exists()


def test_r04_03_adjacent_markdown_and_wrapped_bare_targets_stay_protected(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    first, second, uri, left, right = [task / name for name in (
        "accept-a", "accept-b(v2)", "accept-交付（定稿）", "accept-left", "accept-right",
    )]
    protected = (first, second, uri, left, right)
    for path in protected:
        path.mkdir(parents=True)
        (path / "result.txt").write_text("evidence")
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"[初验]({first})和[复验]({second})、[归档]({uri.as_uri()})",
                                 "comments": [{"body": f"({left})、({right})"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        for path in protected:
            retained(result, path, "issue_referenced_evidence")
            assert (path / "result.txt").read_text() == "evidence"
        assert result["eligible"] == []


def test_r04_04_regular_numeric_file_names_do_not_claim_ticket_ownership(sandbox):
    _, _, evidence, _, _, _, _, _, _, run = sandbox
    task = evidence / "ticket42"
    ordinary = task / "accept42" / "part-2.txt"
    foreign = task / "accept42-evidence" / "issue99.txt"
    for path in (ordinary, foreign):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"123456789")
    single = run("--preview")
    retained(single, foreign.parent, "different_issue")
    assert single["eligible"] == [str(ordinary.parent)]
    assert single["eligible_logical_bytes"] == 9
    for mode in ("--preview", "--apply"):
        result = run(mode, "--evidence-root", str(task), "--no-writeback")
        retained(result, foreign, "different_issue")
        assert result["eligible"] == [str(ordinary.parent)]
        assert result["eligible_logical_bytes"] == 9
        assert foreign.read_bytes() == b"123456789"
    assert result["freed"] == [str(ordinary.parent)] and not ordinary.exists()


def test_r05_01_generic_scan_root_never_claims_registered_worktree(sandbox):
    _, worktrees, evidence, worktree, git, _, issue, options, _, run = sandbox
    shared = worktree(worktrees / "shared")
    inner = evidence / "work2"
    state = inner / "handoffs" / "STATE.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"registered_paths": [str(shared)]}))
    issue.write_text(json.dumps({**json.loads(issue.read_text()), "number": 2}))
    for roots in ([inner], [evidence, inner]):
        opts = {**options, "evidence_root": list(map(str, roots))}
        for mode in ("--preview", "--apply"):
            result = run(mode, "--no-writeback", issue_number=2, options=opts)
            assert result["eligible"] == result["freed"] == []
            assert str(shared) in git("worktree", "list", "--porcelain")


def test_r05_01_explicit_root_and_shorthand_child_keep_mixed_registration(sandbox):
    _, worktrees, evidence, worktree, git, _, _, options, _, run = sandbox
    shared = worktree(worktrees / "shared")
    foreign = evidence / "ticket99"
    current = foreign / "accept42"
    handoffs = current / "handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "STATE.json").write_text(json.dumps({"registered_paths": [str(shared)]}))
    opts = {**options, "evidence_root": list(map(str, (evidence, foreign, handoffs)))}
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback", options=opts)
        retained(result, shared, "different_issue")
        assert result["eligible"] == []
        assert str(shared) in git("worktree", "list", "--porcelain")


def test_r05_02_broad_registrations_do_not_claim_unrelated_worktrees(sandbox):
    repo, _, evidence, worktree, git, _, _, options, _, run = sandbox
    projects = repo.parent
    scratch = worktree(repo / ".worktrees" / "scratch")
    assigned = worktree(repo / ".worktrees" / "assigned")
    task = evidence / "ticket42"
    task.mkdir()
    (task / "STATE.json").write_text(json.dumps({
        "issue_number": 42, "registered_paths": [str(repo), str(projects), "/", str(assigned)],
    }))
    opts = {**options, "worktree_root": [str(projects)]}
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback", options=opts)
        assert result["eligible"] == [str(assigned)]
        assert str(scratch) in git("worktree", "list", "--porcelain")
        assert (scratch / ".gitignore").is_file()
    assert result["freed"] == [str(assigned)] and not assigned.exists()


def test_r05_03_markdown_labels_containing_paths_do_not_hide_targets(sandbox):
    _, _, evidence, _, _, _, issue, _, _, run = sandbox
    task = evidence / "ticket42"
    first, second, repeated, uri, local, quoted = [task / name for name in (
        "accept-a", "accept-b", "accept-c", "accept-d", "accept-e", "accept-quoted](literal",
    )]
    folders = (first, second, repeated, uri, local, quoted)
    for path in folders:
        path.mkdir(parents=True)
        (path / "result.txt").write_text("evidence")
    issue.write_text(json.dumps({**json.loads(issue.read_text()),
                                 "body": f"[初验]({first})、[/other/path]({second})",
                                 "comments": [{"body": f"[{repeated}]({repeated})"},
                                              {"body": f"[file:///old]({uri.as_uri()})"},
                                              {"body": f"[file:///old]({local})"},
                                              {"body": f"Keep `{quoted}`"}]}))
    for mode in ("--preview", "--apply"):
        result = run(mode, "--no-writeback")
        for path in folders:
            retained(result, path, "issue_referenced_evidence")
            assert (path / "result.txt").read_text() == "evidence"
        assert result["eligible"] == result["freed"] == []
