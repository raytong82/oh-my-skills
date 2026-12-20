---
name: video-merging
description: >-
  Use this skill when the user asks to batch-merge sequential video files (and
  optional matching `.srt` subtitles) into multi-episode `.mkv` files with
  chapter markers, stream normalization, strict playback verification, and
  disk-space-safe source cleanup.
---

# Video Merging

Merge sequential video files and optional `.srt` subtitles into clean, chaptered multi-episode `.mkv` files safely without losing source files or corrupting playback.

## Required Inputs (5)

Only collect these 5 items (ask briefly only for any that are missing or ambiguous):

1. **Input folder** containing source video and optional `.srt` files.
2. **File pattern** matching sequence/episode numbers (e.g., regex with one capture group such as `S02E(\d+)`, plus optional `--start`/`--end` range).
3. **Batch size** (number of files per merged output; note any remainder preference if applicable).
4. **Output folder** where merged `.mkv` files will be saved.
5. **Output filename pattern** using `{start}` and `{end}` (e.g., `Bluey_S02_E{start:02d}_E{end:02d}.mkv`).

## Step 1 — Pre-Flight Inspection (Mandatory, Read-Only)

Always run [inspect_videos.py](./scripts/inspect_videos.py) **before** modifying, merging, or deleting any file:

```bash
python3 ./scripts/inspect_videos.py \
  --input-dir "<INPUT_DIR>" \
  --pattern "<REGEX_WITH_CAPTURE_GROUP>" \
  --batch-size <N> \
  --output-dir "<OUTPUT_DIR>" \
  [--start <S>] [--end <E>] [--fold-remainder]
```

Present a concise review summary covering:

- Matched count, sequence range, missing sequence gaps, and container extensions.
- Planned batches with approximate source size per batch.
- Total source size vs destination disk free space vs `/dev/shm` free space.
- Unique video signatures (codec, profile, resolution, pixel format, frame rate) and any outliers.
- Unique audio signatures (codec, channels, sample rate, language, title) and any mismatched/missing/swapped tracks.
- Subtitle status (`OK` vs `MISSING`, `EMPTY_0B`, `NON_UTF8`, `INVALID_FORMAT`) and any embedded subtitle streams or duplicate files.
- Tool availability (`ffmpeg`, `ffprobe`, `mkvmerge`).

**Stop and wait for user confirmation before merging or deleting anything.**

## Step 2 — Conditional Follow-Up Questions

Only ask questions triggered by what Step 1 actually found:

- **Low disk space / source deletion**: If free space cannot hold both originals and outputs, ask whether to delete each batch's sources after verification (warn the user to **pause concurrent downloads** writing to the same disk) and offer to run **Batch 1 alone first** for playback verification.
- **Trailing remainder batch**: If the file count is not divisible by batch size, ask whether to fold the remainder into the previous batch (`--fold-remainder`) or output a smaller trailing file.
- **Video outliers**: If episodes differ in container, codec, profile, resolution, or frame rate, confirm selectively re-encoding only those outlier episodes to match the majority spec (while stream-copying matching episodes losslessly).
- **Audio mismatches / missing slots**: Confirm target audio format (`aac-stereo` vs `copy-uniform`), track mapping (`index` vs `title` when track order is swapped across episodes), and how to fill missing audio slots (`duplicate` vs `silence`).
- **Subtitle anomalies**: Report missing, 0-byte, non-UTF-8, or embedded subtitles and confirm whether to skip missing/empty files or use external `.srt` over embedded tracks.

## Step 3 — Batch Execution & Verification

Run [merge_videos.py](./scripts/merge_videos.py) using the confirmed options (pass `--batch-index 1` first if the user wants to test Batch 1 before proceeding):

```bash
python3 ./scripts/merge_videos.py \
  --input-dir "<INPUT_DIR>" \
  --pattern "<REGEX_WITH_CAPTURE_GROUP>" \
  --batch-size <N> \
  --output-dir "<OUTPUT_DIR>" \
  --output-pattern "<OUTPUT_PATTERN>" \
  [--start <S>] [--end <E>] [--fold-remainder] [--batch-index <K>] \
  [--audio-mode aac-stereo|copy-uniform] \
  [--missing-audio duplicate|silence] \
  [--map-audio-by index|title] \
  [--audio-spec "Name:lang:codec,..."] \
  [--sub-lang <LANG>] [--sub-name "<NAME>"] \
  [--crf 20] [--preset fast] \
  [--delete-originals]
```

Notes during execution:

- Run long batches asynchronously and let background completion notify you.
- Report any `mkvmerge` cluster resync notices (indicating pre-existing corruption in a source `.mkv` that was resynced).
- Do not proceed past a failed batch; inspect the preserved staged output path printed to `stderr`.

## Hard-Won Technical & Safety Rules

- **Never append H.264 MKVs directly with `mkvmerge +`**: Differing PPS `codec_private_data` corrupts macroblocks from episode 2 onward. Use `ffmpeg -f concat -c copy` to preserve each episode's SPS/PPS in-band at keyframes with zero video re-encoding, then remux once with `mkvmerge`.
- **Keep original video untouched during prep**: Only re-encode true video outliers; matching `.mkv` video tracks are muxed directly via `mkvmerge` (with `-M -T --no-chapters`).
- **Transcode audio to raw elementary ADTS `.aac` (or `.ac3`), never `.mka`**: Avoids AAC priming `-0.021s` negative start timestamps that trigger non-monotonic DTS errors across episode boundaries.
- **Merge `.srt` files in Python using exact cumulative durations**: Cleanly skips missing or 0-byte `.srt` files without breaking stream alignment during `ffmpeg -f concat`.
- **Require strict pre-copy verification**: Check exact track count, chapter count, duration diff `< 2.0s`, subtitle cue presence in every episode window with a valid `.srt`, and zero-error `ffmpeg -v error` decoding across every episode boundary and mid-episode seek (video + all audio tracks).
- **Ironclad disk-space safety**: Prefer copy-before-delete. If deleting sources first is unavoidable, verify `free_bytes + src_total >= staged_size + 150 MB` *before* deleting any source file, re-check free space after deleting, verify copied file size matches staged size, and **never** use an unconditional `finally: shutil.rmtree()` that wipes a staged output on error.

## Step 4 — Final Summary

After all requested batches complete:

1. Verify every output file in `<OUTPUT_DIR>` with `mkvmerge -J` (track layout, duration, chapter count), check `ls -lh`, and confirm remaining disk space with `df -h`.
2. Present a concise Markdown table of merged files with clickable `file://` links, sizes, durations, and chapter counts.
3. Highlight any skipped/empty subtitles, duplicated/silent audio slots, re-encoded outlier episodes, or source-file cluster resync notices.
