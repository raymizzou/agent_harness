---
name: post-close-cleanup
description: Preview reclaimable git worktrees and disposable copies for a GitHub issue at close time, then clean only after explicit user confirmation in chat.
---

# Post-close cleanup

Use Python 3.11+ and GitHub CLI. Set `cleanup` to this skill's
`scripts/post_close_cleanup.py` and `config` to the project's local JSON file.
Use the confirmed ticket number in place of `42`.

1. When the user confirms the ticket can close, run the read-only preview.

   ```sh
   python3 "$cleanup" ticket --issue 42 --config "$config" --json
   ```

2. Report `eligible_logical_bytes`, eligible paths, and retained paths with
   their reasons in chat. Ask the user whether to clean up those paths.
3. After explicit confirmation in chat, run apply. The script checks that the
   issue is closed, removes eligible paths, and posts or updates one summary
   comment for this host. Use `--no-writeback` to skip the comment.

   ```sh
   python3 "$cleanup" ticket --issue 42 --config "$config" --apply --json
   ```

The config accepts strings `repo` (owner/name), `repo_root`, `gh_bin`, `host_label`,
and `comment_footer`, string arrays `worktree_root`, `evidence_root`,
`protected_path`, and `launchd_dir`, and the boolean `no_writeback`. Explicit CLI
values override their config keys. Apply is CLI-only. Use a stable host label
where multiple machines might share a hostname.

Keep primary, locked, dirty, and unmerged worktrees, unknown ignored files,
pending follow-ups, paths cited on the issue, and protected or LaunchAgent
paths. Preserve evidence files and foreign-ticket children. Symlink targets
stay untouched. Git removes eligible worktrees without force or branch deletion.
