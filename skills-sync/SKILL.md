---
name: skills-sync
description: >-
  Use this skill when the user asks to sync Antigravity skills between
  `~/.gemini/config/skills/` and GitHub (`raytong82/oh-my-skills`) in either
  direction (GitHub to local, local to GitHub, or two-way), or to resolve merge
  conflicts between local and remote skills using a 3-way diff and intelligent
  merge suggestions.
---

# Skills Sync

Safely sync Antigravity skills between `~/.gemini/config/skills/` and `https://github.com/raytong82/oh-my-skills` (branch `main`), with full 3-way diff inspection and intelligent merge suggestions whenever conflicts occur.

## Step 1 — Check Status (Always First)

Run [sync_skills.py](./scripts/sync_skills.py) `status`:

```bash
python3 ./scripts/sync_skills.py status
```

Summarize for the user:
- Current branch and remote (`origin`) URL.
- Local uncommitted changes (modified, untracked, deleted).
- Commits ahead/behind `origin/main` (and whether a merge is already in progress).

## Step 2 — Run Sync

Choose direction based on the user's request (`both`, `pull`, or `push`):

```bash
python3 ./scripts/sync_skills.py sync \
  --direction <both|pull|push> \
  [--branch main] \
  [--auto-commit] \
  [--message "<COMMIT_MESSAGE>"] \
  [--dry-run]
```

- For `push` and `both`, uncommitted local changes are auto-committed so Git has a clean 3-way merge base (`BASE` / `LOCAL` / `REMOTE`).
- For `pull` with dirty local files, ask whether to commit first or pass `--auto-commit`.
- If the script exits with code **`2`**, conflicts occurred—proceed directly to Step 3.

## Step 3 — 3-Way Diff & Intelligent Merge (On Exit Code `2`)

Never blindly overwrite either side. Run:

```bash
python3 ./scripts/sync_skills.py inspect-conflicts
```

For each conflicted file:

1. Present a concise **3-way summary**:
   - **Base**: original shared content.
   - **Local changed**: what this machine modified (`base -> local`).
   - **Remote changed**: what GitHub modified (`base -> remote`).
2. Propose an **Intelligent Merge Suggestion** that preserves compatible improvements from both sides (and explicitly highlights any true contradiction), showing the exact proposed merged block/file.
3. Ask the user to choose per file:
   - **Accept suggested merge (Recommended)**
   - **Keep Local**
   - **Keep Remote**
   - **Custom edit**
   - **Abort merge**

Apply the user's decision per file:

```bash
# Keep local or remote:
python3 ./scripts/sync_skills.py resolve --file "<REL_PATH>" --strategy local|remote

# Apply suggested or custom merged content:
python3 ./scripts/sync_skills.py resolve --file "<REL_PATH>" --strategy custom --content-file "<MERGED_FILE>"
```

Once all conflicts are resolved, finalize (add `--push` for `both` or `push`):

```bash
python3 ./scripts/sync_skills.py finalize [--push] [--message "<MSG>"]
```

To cancel the merge cleanly instead:

```bash
python3 ./scripts/sync_skills.py abort
```

## Safety Rules

- **Never force-push** (`--force` / `--force-with-lease` are intentionally unused).
- **Never resolve conflicts silently** — always present the 3-way diff and get user confirmation first.
- **Never commit** `__pycache__/`, `*.py[cod]`, `.env`, or credentials.
- If `fetch` or `push` fails with an authentication error, ask the user to run `gh auth status` / `gh auth login --hostname github.com --git-protocol https --web`.

## New-Machine Bootstrap

```bash
git clone https://github.com/raytong82/oh-my-skills.git ~/.gemini/config/skills
```
