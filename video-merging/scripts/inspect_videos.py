#!/usr/bin/env python3
"""Read-only pre-flight inspector for batch video + SRT merging."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".m4v", ".ts", ".avi", ".webm"}
IMAGE_CODECS = {"png", "mjpeg", "bmp", "webp"}


def discover_items(input_dir: str, pattern: str, start_num: int | None, end_num: int | None):
    regex = re.compile(pattern)
    by_num = {}
    unmatched = []

    for fname in sorted(os.listdir(input_dir)):
        full = os.path.join(input_dir, fname)
        if not os.path.isfile(full):
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext not in VIDEO_EXTS and ext != ".srt":
            continue
        m = regex.search(fname)
        if not m:
            unmatched.append(fname)
            continue
        if not m.groups():
            raise ValueError(
                f"Pattern {pattern!r} must include a capture group for the sequence/episode number, e.g. r'S02E(\\d+)'"
            )
        num = int(m.group(1))
        if start_num is not None and num < start_num:
            continue
        if end_num is not None and num > end_num:
            continue
        entry = by_num.setdefault(num, {"videos": [], "srts": []})
        if ext == ".srt":
            entry["srts"].append(full)
        else:
            entry["videos"].append(full)

    return by_num, unmatched


def probe_video(path: str):
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=index,codec_type,codec_name,profile,width,height,pix_fmt,r_frame_rate,avg_frame_rate,channels,sample_rate:stream_tags=language,title",
            "-of",
            "json",
            path,
        ],
        text=True,
    )
    return json.loads(out)


def check_srt(path: str | None) -> tuple[str, int]:
    if not path:
        return "MISSING", 0
    sz = os.path.getsize(path)
    if sz == 0:
        return "EMPTY_0B", 0
    with open(path, "rb") as f:
        raw = f.read()
    try:
        txt = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "NON_UTF8", sz
    if "-->" not in txt:
        return "INVALID_FORMAT", sz
    return "OK", sz


def compute_batches(nums: list[int], batch_size: int, merge_last_remainder: bool = False):
    if batch_size <= 0:
        raise ValueError(f"--batch-size must be >= 1, got {batch_size}")
    batches = [nums[i : i + batch_size] for i in range(0, len(nums), batch_size)]
    if merge_last_remainder and len(batches) >= 2 and len(batches[-1]) < batch_size:
        batches[-2].extend(batches[-1])
        batches.pop()
    return batches


def main():
    ap = argparse.ArgumentParser(description="Inspect video + SRT files before batch merging.")
    ap.add_argument("--input-dir", required=True, help="Directory containing source video/SRT files")
    ap.add_argument(
        "--pattern",
        required=True,
        help="Regex with 1 capture group for episode/file number, e.g. 'S01E(\\d+)'",
    )
    ap.add_argument("--batch-size", type=int, required=True, help="Number of files per merged batch")
    ap.add_argument("--output-dir", default=None, help="Planned output directory (for disk space check)")
    ap.add_argument("--start", type=int, default=None, help="Optional first sequence number (inclusive)")
    ap.add_argument("--end", type=int, default=None, help="Optional last sequence number (inclusive)")
    ap.add_argument(
        "--fold-remainder",
        action="store_true",
        help="Fold a smaller trailing remainder into the previous batch",
    )
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON summary")
    args = ap.parse_args()

    by_num, unmatched = discover_items(args.input_dir, args.pattern, args.start, args.end)
    nums = sorted(by_num.keys())
    if not nums:
        print("ERROR: No files matched the given pattern.", file=sys.stderr)
        sys.exit(1)

    v_sigs = {}
    a_sigs = {}
    anomalies = []
    sizes_by_num = {}
    srt_stats = {"OK": 0, "MISSING": [], "EMPTY_0B": [], "NON_UTF8": [], "INVALID_FORMAT": []}
    ext_counts = {}
    total_duration_sec = 0.0

    for num in nums:
        vids = by_num[num]["videos"]
        srts = by_num[num]["srts"]
        if len(vids) != 1:
            anomalies.append(
                f"#{num:02d}: expected 1 video, found {len(vids)}: {[os.path.basename(v) for v in vids]}"
            )
            continue
        vid = vids[0]
        srt = srts[0] if srts else None
        if len(srts) > 1:
            anomalies.append(
                f"#{num:02d}: multiple SRTs found: {[os.path.basename(s) for s in srts]}"
            )

        ext = os.path.splitext(vid)[1].lower()
        ext_counts[ext] = ext_counts.get(ext, 0) + 1
        sizes_by_num[num] = os.path.getsize(vid)

        srt_status, _srt_sz = check_srt(srt)
        if srt_status == "OK":
            srt_stats["OK"] += 1
        else:
            srt_stats[srt_status].append(num)

        info = probe_video(vid)
        total_duration_sec += float(info.get("format", {}).get("duration") or 0.0)
        v_streams = [
            s
            for s in info["streams"]
            if s["codec_type"] == "video" and s["codec_name"] not in IMAGE_CODECS
        ]
        a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        s_streams = [s for s in info["streams"] if s["codec_type"] == "subtitle"]

        vs = tuple(
            (
                x["codec_name"],
                x.get("profile"),
                f"{x.get('width')}x{x.get('height')}",
                x.get("pix_fmt"),
                x.get("r_frame_rate"),
                x.get("avg_frame_rate"),
            )
            for x in v_streams
        )
        asig = tuple(
            (
                x["codec_name"],
                x.get("channels"),
                x.get("sample_rate"),
                x.get("tags", {}).get("language"),
                x.get("tags", {}).get("title"),
            )
            for x in a_streams
        )
        v_sigs.setdefault(vs, []).append(num)
        a_sigs.setdefault(asig, []).append(num)

        if s_streams:
            anomalies.append(
                f"#{num:02d}: has {len(s_streams)} embedded subtitle stream(s) ({[s['codec_name'] for s in s_streams]})"
            )

    gaps = sorted(set(range(nums[0], nums[-1] + 1)) - set(nums))
    batches = compute_batches(nums, args.batch_size, args.fold_remainder)

    check_dir = args.input_dir
    if args.output_dir:
        probe_dir = os.path.abspath(args.output_dir)
        while not os.path.exists(probe_dir) and os.path.dirname(probe_dir) != probe_dir:
            probe_dir = os.path.dirname(probe_dir)
        check_dir = probe_dir

    disk_free_mb = shutil.disk_usage(check_dir).free / (1024 * 1024)
    shm_free_mb = shutil.disk_usage("/dev/shm").free / (1024 * 1024) if os.path.exists("/dev/shm") else 0.0
    total_src_mb = sum(sizes_by_num.values()) / (1024 * 1024)

    batch_info = []
    for idx, b in enumerate(batches, start=1):
        mb = sum(sizes_by_num.get(n, 0) for n in b) / (1024 * 1024)
        batch_info.append(
            {"batch": idx, "start": b[0], "end": b[-1], "count": len(b), "size_mb": round(mb, 1)}
        )

    summary = {
        "input_dir": os.path.abspath(args.input_dir),
        "output_dir": os.path.abspath(args.output_dir) if args.output_dir else None,
        "matched_count": len(nums),
        "range": [nums[0], nums[-1]],
        "gaps": gaps,
        "extensions": ext_counts,
        "total_duration_sec": round(total_duration_sec, 1),
        "total_source_mb": round(total_src_mb, 1),
        "disk_free_mb": round(disk_free_mb, 1),
        "shm_free_mb": round(shm_free_mb, 1),
        "batches": batch_info,
        "video_signatures": [
            {"count": len(eps), "episodes": eps, "streams": [list(s) for s in sig]}
            for sig, eps in v_sigs.items()
        ],
        "audio_signatures": [
            {"count": len(eps), "episodes": eps, "streams": [list(s) for s in sig]}
            for sig, eps in a_sigs.items()
        ],
        "subtitles": srt_stats,
        "anomalies": anomalies,
        "unmatched_count": len(unmatched),
        "tools": {t: shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge")},
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    print(f"=== PRE-FLIGHT INSPECTION: {args.input_dir} ===")
    print(f"Matched: {len(nums)} items (#{nums[0]:02d}..#{nums[-1]:02d}), extensions: {ext_counts}")
    if gaps:
        print(f"WARNING - Missing sequence numbers: {gaps}")
    if unmatched:
        print(f"Unmatched media/SRT files ignored: {len(unmatched)}")
    print(
        f"Total source size: {total_src_mb:.1f} MB | Disk free: {disk_free_mb:.1f} MB | /dev/shm free: {shm_free_mb:.1f} MB"
    )
    print(f"Tools: {summary['tools']}")

    print(f"\nPlanned Batches ({len(batch_info)}):")
    for bi in batch_info:
        print(f"  Batch {bi['batch']}: #{bi['start']:02d}..#{bi['end']:02d} ({bi['count']} files) ~ {bi['size_mb']:.1f} MB")

    print(f"\nVideo Signatures ({len(v_sigs)} unique):")
    for sig, eps in v_sigs.items():
        print(f"  [{len(eps)} files] {eps[:10]}{'...' if len(eps) > 10 else ''}: {sig}")

    print(f"\nAudio Signatures ({len(a_sigs)} unique):")
    for sig, eps in a_sigs.items():
        print(f"  [{len(eps)} files] {eps[:10]}{'...' if len(eps) > 10 else ''}:")
        for t in sig:
            print(f"    {t}")

    print(f"\nSubtitles: {srt_stats['OK']}/{len(nums)} valid UTF-8 SRT")
    for k in ("MISSING", "EMPTY_0B", "NON_UTF8", "INVALID_FORMAT"):
        if srt_stats[k]:
            print(f"  {k}: {srt_stats[k]}")

    if anomalies:
        print("\nAnomalies:")
        for a in anomalies:
            print(f"  - {a}")


if __name__ == "__main__":
    main()
