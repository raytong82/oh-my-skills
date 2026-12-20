# oh-my-skills

Global Antigravity custom skills maintained under `~/.gemini/config/skills/`.

## Included Skills

| Skill | Description |
| --- | --- |
| [`video-merging`](./video-merging/SKILL.md) | Batch-merge sequential video files (and optional `.srt` subtitles) into chaptered `.mkv` files with pre-flight inspection, stream normalization, strict verification, and disk-space-safe cleanup. |
| [`skills-sync`](./skills-sync/SKILL.md) | Two-way Git sync between `~/.gemini/config/skills/` and `raytong82/oh-my-skills` with `zdiff3` 3-way diff inspection and intelligent merge suggestions for conflicts. |

## Setup on a New Machine

```bash
git clone https://github.com/raytong82/oh-my-skills.git ~/.gemini/config/skills
```

## Quick Sync Usage

```bash
# Check status
python3 ~/.gemini/config/skills/skills-sync/scripts/sync_skills.py status

# Pull from GitHub to local
python3 ~/.gemini/config/skills/skills-sync/scripts/sync_skills.py sync --direction pull

# Push local changes to GitHub
python3 ~/.gemini/config/skills/skills-sync/scripts/sync_skills.py sync --direction push

# Two-way sync (pull + merge + push)
python3 ~/.gemini/config/skills/skills-sync/scripts/sync_skills.py sync --direction both
```

Or simply invoke `/skills-sync` in Antigravity—it will inspect conflicts via 3-way diff (`BASE` / `LOCAL` / `REMOTE`) and suggest an intelligent merge before committing.
