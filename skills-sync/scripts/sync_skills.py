#!/usr/bin/env python3
"""Two-way Git sync and 3-way conflict helper for Antigravity skills."""
import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys

DEFAULT_REPO_DIR = os.path.expanduser("~/.gemini/config/skills")
CONFLICT_MARKER_RE = re.compile(r"^(<{7}|\|{7}|={7}|>{7})(?: |$)", re.MULTILINE)


def run_git(repo_dir: str, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo_dir] + args,
        capture_output=True,
        text=True,
        check=check,
    )


def ensure_repo(repo_dir: str):
    if not os.path.isdir(repo_dir):
        raise RuntimeError(f"Repository directory does not exist: {repo_dir}")
    res = run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"], check=False)
    if res.returncode != 0 or res.stdout.strip() != "true":
        raise RuntimeError(f"Not a git repository: {repo_dir}")


def ensure_zdiff3(repo_dir: str):
    run_git(repo_dir, ["config", "merge.conflictStyle", "zdiff3"])


def get_current_branch(repo_dir: str) -> str:
    res = run_git(repo_dir, ["branch", "--show-current"], check=False)
    branch = res.stdout.strip()
    if branch:
        return branch
    res = run_git(repo_dir, ["rev-parse", "--short", "HEAD"], check=False)
    return res.stdout.strip() or "main"


def get_remote_url(repo_dir: str, remote: str = "origin") -> str | None:
    res = run_git(repo_dir, ["remote", "get-url", remote], check=False)
    return res.stdout.strip() if res.returncode == 0 else None


def is_merge_in_progress(repo_dir: str) -> bool:
    res = run_git(repo_dir, ["rev-parse", "-q", "--verify", "MERGE_HEAD"], check=False)
    return res.returncode == 0


def get_unmerged_files(repo_dir: str) -> list[str]:
    res = run_git(repo_dir, ["diff", "--name-only", "--diff-filter=U"], check=False)
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def get_dirty_files(repo_dir: str) -> dict[str, list[str]]:
    res = run_git(repo_dir, ["status", "--porcelain"])
    modified, added_untracked, deleted, other = [], [], [], []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:]
        if code == "??":
            added_untracked.append(path)
        elif "D" in code:
            deleted.append(path)
        elif "M" in code or "A" in code or "R" in code:
            modified.append(path)
        else:
            other.append(path)
    return {
        "modified": modified,
        "untracked": added_untracked,
        "deleted": deleted,
        "other": other,
    }


def has_dirty_changes(dirty: dict[str, list[str]]) -> bool:
    return any(dirty.values())


def get_ahead_behind(repo_dir: str, branch: str) -> tuple[int | None, int | None]:
    res = run_git(repo_dir, ["rev-parse", "-q", "--verify", f"origin/{branch}"], check=False)
    if res.returncode != 0:
        return None, None
    res = run_git(
        repo_dir, ["rev-list", "--left-right", "--count", f"HEAD...origin/{branch}"], check=False
    )
    if res.returncode != 0:
        return None, None
    parts = res.stdout.strip().split()
    if len(parts) != 2:
        return None, None
    return int(parts[0]), int(parts[1])


def summarize_affected_skills(dirty: dict[str, list[str]]) -> str:
    all_paths = dirty["modified"] + dirty["untracked"] + dirty["deleted"] + dirty["other"]
    roots = sorted({p.split("/", 1)[0] for p in all_paths if p})
    if not roots:
        return "Sync local skill updates"
    return f"Update skills: {', '.join(roots)}"


def git_show_stage(repo_dir: str, stage: int, relpath: str) -> str | None:
    res = run_git(repo_dir, ["show", f":{stage}:{relpath}"], check=False)
    if res.returncode != 0:
        return None
    return res.stdout


def make_unified_diff(a_text: str | None, b_text: str | None, a_label: str, b_label: str) -> str:
    a_lines = (a_text or "").splitlines(keepends=True)
    b_lines = (b_text or "").splitlines(keepends=True)
    return "".join(difflib.unified_diff(a_lines, b_lines, fromfile=a_label, tofile=b_label))


def check_conflict_markers_in_file(abs_path: str) -> list[int]:
    if not os.path.isfile(abs_path):
        return []
    try:
        with open(abs_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except UnicodeDecodeError:
        return []
    bad = []
    for i, ln in enumerate(lines, start=1):
        if re.match(r"^(<{7}|\|{7}|={7}|>{7})(?: |$)", ln):
            bad.append(i)
    return bad


def cmd_status(args):
    repo_dir = os.path.abspath(args.repo_dir)
    ensure_repo(repo_dir)
    branch = get_current_branch(repo_dir)
    remote_url = get_remote_url(repo_dir)
    fetch_error = None

    if remote_url and not args.no_fetch:
        fres = run_git(repo_dir, ["fetch", "origin"], check=False)
        if fres.returncode != 0:
            fetch_error = fres.stderr.strip() or fres.stdout.strip()

    ahead, behind = get_ahead_behind(repo_dir, branch) if remote_url else (None, None)
    dirty = get_dirty_files(repo_dir)
    unmerged = get_unmerged_files(repo_dir)
    merging = is_merge_in_progress(repo_dir)

    data = {
        "repo_dir": repo_dir,
        "branch": branch,
        "remote_url": remote_url,
        "fetch_error": fetch_error,
        "merge_in_progress": merging,
        "ahead": ahead,
        "behind": behind,
        "unmerged": unmerged,
        "dirty": dirty,
    }

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    print(f"=== SKILLS SYNC STATUS: {repo_dir} ===")
    print(f"Branch: {branch}")
    print(f"Remote (origin): {remote_url or '(not configured)'}")
    if fetch_error:
        print(f"WARNING - fetch failed: {fetch_error}")
    if ahead is not None and behind is not None:
        print(f"Sync state vs origin/{branch}: {ahead} ahead, {behind} behind")
    if merging:
        print(f"MERGE IN PROGRESS ({len(unmerged)} unmerged conflict(s)):")
        for p in unmerged:
            print(f"  CONFLICT: {p}")
    elif unmerged:
        print(f"Unmerged files ({len(unmerged)}): {unmerged}")

    if has_dirty_changes(dirty):
        print("Local uncommitted changes:")
        for k in ("modified", "untracked", "deleted", "other"):
            for p in dirty[k]:
                print(f"  [{k}] {p}")
    else:
        print("Working tree: clean")


def cmd_sync(args):
    repo_dir = os.path.abspath(args.repo_dir)
    ensure_repo(repo_dir)
    ensure_zdiff3(repo_dir)

    if is_merge_in_progress(repo_dir):
        unmerged = get_unmerged_files(repo_dir)
        print(
            f"ERROR: A merge is already in progress ({len(unmerged)} unmerged file(s)). "
            "Run inspect-conflicts, resolve, finalize, or abort first.",
            file=sys.stderr,
        )
        sys.exit(1)

    branch = args.branch or get_current_branch(repo_dir)
    remote_url = get_remote_url(repo_dir)
    if not remote_url:
        print(
            "ERROR: Remote 'origin' is not configured. Configure origin first (e.g., via gh repo create).",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"Fetching origin for branch '{branch}'...")
    fres = run_git(repo_dir, ["fetch", "origin"], check=False)
    if fres.returncode != 0:
        print(f"ERROR: git fetch origin failed:\n{fres.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    dirty = get_dirty_files(repo_dir)
    auto_commit = args.auto_commit or args.direction in ("push", "both")

    if has_dirty_changes(dirty):
        if args.direction == "pull" and not args.auto_commit:
            print(
                "ERROR: Local uncommitted changes exist. Commit them first or re-run with --auto-commit "
                "so Git can perform a clean 3-way merge.",
                file=sys.stderr,
            )
            sys.exit(1)
        commit_msg = args.message or summarize_affected_skills(dirty)
        if args.dry_run:
            print(f"[DRY-RUN] Would stage & commit local changes with message: {commit_msg!r}")
        elif auto_commit:
            print(f"Committing local changes: {commit_msg!r}")
            run_git(repo_dir, ["add", "-A"])
            run_git(repo_dir, ["commit", "-m", commit_msg])

    ahead, behind = get_ahead_behind(repo_dir, branch)
    remote_exists = ahead is not None and behind is not None

    if args.direction in ("pull", "both"):
        if not remote_exists:
            print(f"Remote branch origin/{branch} does not exist yet (nothing to pull).")
        elif behind == 0:
            print(f"Already up to date with origin/{branch} (0 commits behind).")
        elif args.dry_run:
            print(f"[DRY-RUN] Would merge {behind} commit(s) from origin/{branch} (zdiff3 conflict style).")
        else:
            print(f"Merging {behind} commit(s) from origin/{branch}...")
            mres = run_git(repo_dir, ["merge", "--no-edit", f"origin/{branch}"], check=False)
            if mres.returncode != 0:
                unmerged = get_unmerged_files(repo_dir)
                if unmerged:
                    print(f"\nCONFLICTS DETECTED ({len(unmerged)} file(s)):")
                    for p in unmerged:
                        print(f"  - {p}")
                    print(
                        "\nNext: run 'inspect-conflicts' to review 3-way diffs (base / local / remote), "
                        "then 'resolve' each file and run 'finalize'."
                    )
                    sys.exit(2)
                print(
                    f"ERROR: git merge failed:\n{mres.stdout}\n{mres.stderr}".strip(),
                    file=sys.stderr,
                )
                sys.exit(1)
            print(mres.stdout.strip() or "Merge completed cleanly.")

    if args.direction == "push":
        if remote_exists and behind > 0:
            if args.dry_run:
                print(
                    f"[DRY-RUN] origin/{branch} is ahead by {behind} commit(s); would merge first before pushing."
                )
            else:
                print(f"Remote origin/{branch} is ahead by {behind} commit(s); merging first (never force-pushing)...")
                mres = run_git(repo_dir, ["merge", "--no-edit", f"origin/{branch}"], check=False)
                if mres.returncode != 0:
                    unmerged = get_unmerged_files(repo_dir)
                    if unmerged:
                        print(f"\nCONFLICTS DETECTED ({len(unmerged)} file(s)):")
                        for p in unmerged:
                            print(f"  - {p}")
                        print(
                            "\nNext: run 'inspect-conflicts' to review 3-way diffs, resolve each file, "
                            "then run 'finalize --push'."
                        )
                        sys.exit(2)
                    print(
                        f"ERROR: git merge failed:\n{mres.stdout}\n{mres.stderr}".strip(),
                        file=sys.stderr,
                    )
                    sys.exit(1)
                print(mres.stdout.strip() or "Merge completed cleanly.")

    if args.direction in ("push", "both"):
        ahead, behind = get_ahead_behind(repo_dir, branch)
        if ahead is None:
            # Remote branch doesn't exist yet
            if args.dry_run:
                print(f"[DRY-RUN] Would push new branch '{branch}' to origin (set upstream).")
            else:
                print(f"Pushing new branch '{branch}' to origin...")
                pres = run_git(repo_dir, ["push", "-u", "origin", branch], check=False)
                if pres.returncode != 0:
                    print(f"ERROR: git push failed:\n{pres.stderr.strip()}", file=sys.stderr)
                    sys.exit(1)
                print(pres.stdout.strip() or pres.stderr.strip() or "Push complete.")
        elif ahead == 0:
            print(f"Nothing to push; local '{branch}' matches origin/{branch}.")
        elif args.dry_run:
            print(f"[DRY-RUN] Would push {ahead} commit(s) to origin/{branch}.")
        else:
            print(f"Pushing {ahead} commit(s) to origin/{branch}...")
            pres = run_git(repo_dir, ["push", "origin", branch], check=False)
            if pres.returncode != 0:
                print(f"ERROR: git push failed:\n{pres.stderr.strip()}", file=sys.stderr)
                sys.exit(1)
            print(pres.stdout.strip() or pres.stderr.strip() or "Push complete.")

    print("Sync complete.")


def cmd_inspect_conflicts(args):
    repo_dir = os.path.abspath(args.repo_dir)
    ensure_repo(repo_dir)
    unmerged = get_unmerged_files(repo_dir)
    if not unmerged:
        if args.json:
            print(json.dumps({"conflicts": []}, indent=2))
        else:
            print("No unmerged conflicts.")
        return

    conflicts = []
    for relpath in unmerged:
        base = git_show_stage(repo_dir, 1, relpath)
        local = git_show_stage(repo_dir, 2, relpath)
        remote = git_show_stage(repo_dir, 3, relpath)
        abs_path = os.path.join(repo_dir, relpath)
        conflicted_text = None
        if os.path.isfile(abs_path):
            try:
                with open(abs_path, "r", encoding="utf-8") as f:
                    conflicted_text = f.read()
            except UnicodeDecodeError:
                conflicted_text = "<binary file>"

        conflicts.append(
            {
                "file": relpath,
                "base": base,
                "local": local,
                "remote": remote,
                "diff_base_to_local": make_unified_diff(base, local, f"base/{relpath}", f"local/{relpath}"),
                "diff_base_to_remote": make_unified_diff(base, remote, f"base/{relpath}", f"remote/{relpath}"),
                "conflicted_text": conflicted_text,
            }
        )

    if args.json:
        print(json.dumps({"conflicts": conflicts}, ensure_ascii=False, indent=2))
        return

    for c in conflicts:
        print(f"============================================================")
        print(f"CONFLICT FILE: {c['file']}")
        print(f"============================================================")
        print(f"--- BASE -> LOCAL ---")
        print(c["diff_base_to_local"] or "(no base or identical)")
        print(f"--- BASE -> REMOTE ---")
        print(c["diff_base_to_remote"] or "(no base or identical)")
        print(f"--- WORKING TREE (zdiff3 markers) ---")
        print(c["conflicted_text"] or "(file missing in working tree)")
        print()


def cmd_resolve(args):
    repo_dir = os.path.abspath(args.repo_dir)
    ensure_repo(repo_dir)
    relpath = args.file
    abs_path = os.path.join(repo_dir, relpath)

    if args.strategy == "local":
        run_git(repo_dir, ["checkout", "--ours", "--", relpath])
        run_git(repo_dir, ["add", "--", relpath])
        print(f"Resolved '{relpath}' using LOCAL version.")
    elif args.strategy == "remote":
        run_git(repo_dir, ["checkout", "--theirs", "--", relpath])
        run_git(repo_dir, ["add", "--", relpath])
        print(f"Resolved '{relpath}' using REMOTE version.")
    elif args.strategy == "custom":
        if args.content_file:
            if not os.path.isfile(args.content_file):
                raise RuntimeError(f"--content-file not found: {args.content_file}")
            os.makedirs(os.path.dirname(abs_path) or repo_dir, exist_ok=True)
            shutil.copyfile(args.content_file, abs_path)
        if not os.path.isfile(abs_path):
            raise RuntimeError(f"Resolved file does not exist: {abs_path}")
        marker_lines = check_conflict_markers_in_file(abs_path)
        if marker_lines:
            raise RuntimeError(
                f"Conflict markers still present in '{relpath}' at line(s): {marker_lines}"
            )
        run_git(repo_dir, ["add", "--", relpath])
        print(f"Resolved '{relpath}' using CUSTOM merged version.")


def cmd_finalize(args):
    repo_dir = os.path.abspath(args.repo_dir)
    ensure_repo(repo_dir)

    unmerged = get_unmerged_files(repo_dir)
    if unmerged:
        print(f"ERROR: Unresolved conflicts remain: {unmerged}", file=sys.stderr)
        sys.exit(1)

    # Scan staged / modified files for residual conflict markers
    staged_res = run_git(repo_dir, ["diff", "--cached", "--name-only"])
    for relpath in [ln.strip() for ln in staged_res.stdout.splitlines() if ln.strip()]:
        abs_path = os.path.join(repo_dir, relpath)
        marker_lines = check_conflict_markers_in_file(abs_path)
        if marker_lines:
            raise RuntimeError(
                f"Refusing to finalize: conflict markers remain in '{relpath}' at line(s) {marker_lines}"
            )

    if is_merge_in_progress(repo_dir):
        commit_cmd = ["commit"]
        if args.message:
            commit_cmd += ["-m", args.message]
        else:
            commit_cmd += ["--no-edit"]
        run_git(repo_dir, commit_cmd)
        print("Merge commit finalized.")
    else:
        print("No MERGE_HEAD active; nothing to commit.")

    if args.push:
        branch = args.branch or get_current_branch(repo_dir)
        print(f"Pushing '{branch}' to origin...")
        pres = run_git(repo_dir, ["push", "origin", branch], check=False)
        if pres.returncode != 0:
            print(f"ERROR: git push failed:\n{pres.stderr.strip()}", file=sys.stderr)
            sys.exit(1)
        print(pres.stdout.strip() or pres.stderr.strip() or "Push complete.")


def cmd_abort(args):
    repo_dir = os.path.abspath(args.repo_dir)
    ensure_repo(repo_dir)
    if not is_merge_in_progress(repo_dir):
        print("No merge in progress.")
        return
    run_git(repo_dir, ["merge", "--abort"])
    print("Merge aborted cleanly.")


def main():
    ap = argparse.ArgumentParser(description="Two-way sync & 3-way conflict helper for Antigravity skills.")
    ap.add_argument("--repo-dir", default=DEFAULT_REPO_DIR, help=f"Skills git repo path (default: {DEFAULT_REPO_DIR})")
    sub = ap.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show local/remote sync status")
    p_status.add_argument("--no-fetch", action="store_true")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_sync = sub.add_parser("sync", help="Sync skills with origin (both, pull, or push)")
    p_sync.add_argument("--direction", choices=["both", "pull", "push"], default="both")
    p_sync.add_argument("--branch", default="main")
    p_sync.add_argument("--message", default=None)
    p_sync.add_argument("--auto-commit", action="store_true")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    p_insp = sub.add_parser("inspect-conflicts", help="Extract base/local/remote 3-way diffs for conflicts")
    p_insp.add_argument("--json", action="store_true")
    p_insp.set_defaults(func=cmd_inspect_conflicts)

    p_res = sub.add_parser("resolve", help="Resolve a single conflicted file")
    p_res.add_argument("--file", required=True)
    p_res.add_argument("--strategy", choices=["local", "remote", "custom"], required=True)
    p_res.add_argument("--content-file", default=None)
    p_res.set_defaults(func=cmd_resolve)

    p_fin = sub.add_parser("finalize", help="Verify clean resolution, commit merge, optionally push")
    p_fin.add_argument("--message", default=None)
    p_fin.add_argument("--push", action="store_true")
    p_fin.add_argument("--branch", default="main")
    p_fin.set_defaults(func=cmd_finalize)

    p_ab = sub.add_parser("abort", help="Abort an in-progress merge")
    p_ab.set_defaults(func=cmd_abort)

    args = ap.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
