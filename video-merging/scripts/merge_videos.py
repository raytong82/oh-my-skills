#!/usr/bin/env python3
"""Safe batch video + SRT merger with in-band SPS/PPS concat, ADTS audio, and disk-space guards."""
import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".m4v", ".ts", ".avi", ".webm"}
IMAGE_CODECS = {"png", "mjpeg", "bmp", "webp"}


def discover_items(input_dir: str, pattern: str, start_num: int | None, end_num: int | None):
    regex = re.compile(pattern)
    by_num = {}
    for fname in sorted(os.listdir(input_dir)):
        full = os.path.join(input_dir, fname)
        if not os.path.isfile(full):
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext not in VIDEO_EXTS and ext != ".srt":
            continue
        m = regex.search(fname)
        if not m:
            continue
        if not m.groups():
            raise ValueError(
                f"Pattern {pattern!r} must contain a capture group for the sequence number, e.g. r'S02E(\\d+)'"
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

    resolved = {}
    for num, entry in sorted(by_num.items()):
        if len(entry["videos"]) != 1:
            raise RuntimeError(
                f"Expected 1 video for #{num:02d}, found {len(entry['videos'])}: {entry['videos']}"
            )
        srt = entry["srts"][0] if entry["srts"] else None
        resolved[num] = (entry["videos"][0], srt)
    return resolved


def compute_batches(nums: list[int], batch_size: int, fold_remainder: bool = False):
    if batch_size <= 0:
        raise ValueError(f"--batch-size must be >= 1, got {batch_size}")
    batches = [nums[i : i + batch_size] for i in range(0, len(nums), batch_size)]
    if fold_remainder and len(batches) >= 2 and len(batches[-1]) < batch_size:
        batches[-2].extend(batches[-1])
        batches.pop()
    return batches


def extract_ep_title(vid_path: str, ep_num: int) -> str:
    base = os.path.splitext(os.path.basename(vid_path))[0]
    m = re.search(r"\[([^\]]+)\]", base)
    if m:
        return f"E{ep_num:02d} - {m.group(1)}"
    return f"E{ep_num:02d} - {base}"


def probe_ffprobe(path: str):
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


def probe_mkvmerge(path: str):
    out = subprocess.check_output(["mkvmerge", "-J", path], text=True)
    return json.loads(out)


def get_video_streams(ff_info: dict) -> list[dict]:
    return [
        s
        for s in ff_info["streams"]
        if s["codec_type"] == "video" and s["codec_name"] not in IMAGE_CODECS
    ]


def get_audio_streams(ff_info: dict) -> list[dict]:
    return [s for s in ff_info["streams"] if s["codec_type"] == "audio"]


def is_valid_srt(path: str | None) -> bool:
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        return False
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return "-->" in f.read()
    except UnicodeDecodeError:
        return False


def fmt_chapter_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def parse_srt_time_ms(ts: str) -> int:
    h, m, s, ms = map(int, re.split(r"[:,]", ts.strip()))
    return ((h * 3600 + m * 60 + s) * 1000) + ms


def fmt_srt_time_ms(total_ms: int) -> str:
    total_ms = max(0, total_ms)
    h, rem = divmod(total_ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def merge_srts(srt_entries: list[tuple[str | None, float]], out_srt_path: str) -> int:
    cue_idx = 0
    out_blocks = []
    time_re = re.compile(
        r"^(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})(.*)$"
    )

    for srt_path, offset_sec in srt_entries:
        if not is_valid_srt(srt_path):
            continue
        offset_ms = int(round(offset_sec * 1000))
        with open(srt_path, "r", encoding="utf-8-sig") as f:
            content = f.read().replace("\r\n", "\n").replace("\r", "\n")

        blocks = re.split(r"\n{2,}", content.strip())
        for blk in blocks:
            lines = [ln for ln in blk.split("\n") if ln.strip() != ""]
            if not lines:
                continue
            ts_line_idx = None
            for i, ln in enumerate(lines):
                if time_re.match(ln.strip()):
                    ts_line_idx = i
                    break
            if ts_line_idx is None:
                continue
            m = time_re.match(lines[ts_line_idx].strip())
            start_ms = parse_srt_time_ms(m.group(1)) + offset_ms
            end_ms = parse_srt_time_ms(m.group(2)) + offset_ms
            tail = m.group(3)
            text_lines = lines[ts_line_idx + 1 :]
            if not text_lines:
                continue
            cue_idx += 1
            out_blocks.append(
                f"{cue_idx}\n{fmt_srt_time_ms(start_ms)} --> {fmt_srt_time_ms(end_ms)}{tail}\n"
                + "\n".join(text_lines)
            )

    with open(out_srt_path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(out_blocks) + ("\n" if out_blocks else ""))
    return cue_idx


def parse_audio_spec(spec_str: str) -> list[dict]:
    specs = []
    for part in spec_str.split(","):
        part = part.strip()
        if not part:
            continue
        fields = part.split(":")
        if len(fields) != 3:
            raise ValueError(
                f"Invalid --audio-spec item {part!r}; expected 'name:lang:codec' (e.g. 'Cantonese:zh-HK:aac')"
            )
        name, lang, codec = [f.strip() for f in fields]
        codec = codec.lower()
        if codec not in ("aac", "ac3"):
            raise ValueError(f"Unsupported target codec {codec!r} in --audio-spec; use 'aac' or 'ac3'")
        specs.append({"name": name, "lang": lang or "und", "codec": codec})
    if not specs:
        raise ValueError("--audio-spec was provided but empty.")
    return specs


def infer_majority_specs(items: dict[int, tuple[str, str | None]], audio_mode: str, audio_spec_arg: str | None):
    v_counter = collections.Counter()
    a_sig_counter = collections.Counter()
    probes = {}

    for num, (vid_path, _srt_path) in items.items():
        ff_info = probe_ffprobe(vid_path)
        probes[num] = ff_info
        v_streams = get_video_streams(ff_info)
        if not v_streams:
            raise RuntimeError(f"No video stream found in #{num:02d}: {vid_path}")
        v0 = v_streams[0]
        vsig = (
            v0["codec_name"],
            v0.get("profile") or "High",
            int(v0["width"]),
            int(v0["height"]),
            v0.get("pix_fmt") or "yuv420p",
            v0.get("r_frame_rate") or "24000/1001",
        )
        v_counter[vsig] += 1

        a_streams = get_audio_streams(ff_info)
        asig = tuple(
            (
                s["codec_name"],
                int(s.get("channels") or 2),
                str(s.get("sample_rate") or "48000"),
                s.get("tags", {}).get("language") or "und",
                s.get("tags", {}).get("title") or "",
            )
            for s in a_streams
        )
        a_sig_counter[asig] += 1

    maj_v = v_counter.most_common(1)[0][0]
    target_video = {
        "codec": maj_v[0],
        "profile": maj_v[1],
        "width": maj_v[2],
        "height": maj_v[3],
        "pix_fmt": maj_v[4],
        "r_frame_rate": maj_v[5],
    }

    if audio_spec_arg:
        target_audio = parse_audio_spec(audio_spec_arg)
    else:
        maj_a = a_sig_counter.most_common(1)[0][0]
        target_audio = []
        for idx, (codec, _ch, _sr, lang, title) in enumerate(maj_a, start=1):
            t_codec = codec if (audio_mode == "copy-uniform" and len(a_sig_counter) == 1) else "aac"
            target_audio.append(
                {
                    "name": title or f"Audio {idx}",
                    "lang": lang or "und",
                    "codec": t_codec,
                }
            )
    return probes, target_video, target_audio


def transcode_audio_elementary(src_path: str, stream_idx: int, out_path: str, codec: str):
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        src_path,
        "-vn",
        "-map",
        f"0:{stream_idx}",
    ]
    if codec == "aac":
        cmd += [
            "-c:a", "aac",
            "-profile:a", "aac_low",
            "-ac", "2",
            "-ar", "48000",
            "-b:a", "192k",
            out_path,
        ]
    elif codec == "ac3":
        cmd += [
            "-c:a", "ac3",
            "-ac", "2",
            "-ar", "48000",
            "-b:a", "192k",
            out_path,
        ]
    else:
        raise ValueError(f"Unsupported elementary audio codec: {codec}")
    subprocess.run(cmd, check=True)


def generate_silence_aac(duration_sec: float, out_path: str):
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-t",
            f"{duration_sec:.3f}",
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-b:a",
            "192k",
            out_path,
        ],
        check=True,
    )


def choose_work_root(requested_root: str | None, estimated_batch_bytes: int) -> str:
    if requested_root:
        return requested_root
    needed = max(estimated_batch_bytes * 2 + 256 * 1024 * 1024, 512 * 1024 * 1024)
    if os.path.exists("/dev/shm") and shutil.disk_usage("/dev/shm").free >= needed:
        return "/dev/shm/video_merge_work"
    return os.path.join(tempfile.gettempdir(), "video_merge_work")


AUDIO_TITLE_ALIASES = {
    "粤语": "粵語",
    "国语": "國語",
    "英语": "英語",
}


def canonical_audio_title(title: str) -> str:
    t = title.strip()
    return AUDIO_TITLE_ALIASES.get(t, t)


def lang_prefix(lang: str) -> str:
    base = lang.strip().lower().split("-", 1)[0]
    if base in ("chi", "zho"):
        return "zh"
    if base == "eng":
        return "en"
    return base[:2]


def resolve_audio_slots(
    a_streams: list[dict],
    target_audio: list[dict],
    map_audio_by: str,
) -> list[dict | None]:
    n_target = len(target_audio)
    if not a_streams:
        return [None] * n_target

    if map_audio_by == "title":
        by_title = {}
        for s in a_streams:
            t = canonical_audio_title(s.get("tags", {}).get("title") or "")
            if t and t not in by_title:
                by_title[t] = s

        used_indices = set()
        slots: list[dict | None] = []
        for spec in target_audio:
            key = canonical_audio_title(spec["name"])
            matched = by_title.get(key)
            if matched is not None and matched["index"] not in used_indices:
                slots.append(matched)
                used_indices.add(matched["index"])
            else:
                slots.append(None)

        # Fallback: match remaining None slots to unused streams sharing the same language prefix
        # only when unambiguous (exact 1 unused stream matching the prefix).
        if any(x is None for x in slots):
            unused = [s for s in a_streams if s["index"] not in used_indices]
            for i, spec in enumerate(target_audio):
                if slots[i] is not None:
                    continue
                target_lp = lang_prefix(spec.get("lang") or "")
                if not target_lp or target_lp == "un":
                    continue
                candidates = [
                    s
                    for s in unused
                    if s["index"] not in used_indices
                    and lang_prefix(s.get("tags", {}).get("language") or "") == target_lp
                ]
                if len(candidates) == 1:
                    slots[i] = candidates[0]
                    used_indices.add(candidates[0]["index"])

        if any(x is not None for x in slots):
            return slots

    # Default / fallback: map by stream index
    slots = []
    for i in range(n_target):
        slots.append(a_streams[i] if i < len(a_streams) else None)
    return slots


def prepare_episode(
    ep_num: int,
    vid_path: str,
    srt_path: str | None,
    ff_info: dict,
    target_video: dict,
    target_audio: list[dict],
    batch_audio_uniform: bool,
    audio_mode: str,
    missing_audio: str,
    map_audio_by: str,
    crf: int,
    preset: str,
    work_dir: str,
) -> tuple[str, str, str | None, float]:
    ep_title = extract_ep_title(vid_path, ep_num)
    ready_mkv = os.path.join(work_dir, f"ep{ep_num:02d}_ready.mkv")

    v0 = get_video_streams(ff_info)[0]
    a_streams = get_audio_streams(ff_info)
    ep_dur_est = float(ff_info.get("format", {}).get("duration") or 0.0)
    temp_files = []

    needs_video_reencode = not (
        os.path.splitext(vid_path)[1].lower() == ".mkv"
        and v0["codec_name"] == target_video["codec"]
        and (v0.get("profile") or "") == target_video["profile"]
        and int(v0["width"]) == target_video["width"]
        and int(v0["height"]) == target_video["height"]
        and (v0.get("pix_fmt") or "") == target_video["pix_fmt"]
        and (v0.get("r_frame_rate") or "") == target_video["r_frame_rate"]
    )

    mm_info = probe_mkvmerge(vid_path) if os.path.splitext(vid_path)[1].lower() == ".mkv" else None
    mm_audio_by_ff_order = (
        [t for t in mm_info["tracks"] if t["type"] == "audio"] if mm_info else []
    )

    if needs_video_reencode:
        vid_norm = os.path.join(work_dir, f"ep{ep_num:02d}_vid.mkv")
        temp_files.append(vid_norm)
        print(
            f"[#{ep_num:02d}] Re-encoding video ({v0['codec_name']} {v0.get('profile')} "
            f"{v0.get('width')}x{v0.get('height')} @ {v0.get('r_frame_rate')}) -> "
            f"{target_video['width']}x{target_video['height']} H.264 High @ {target_video['r_frame_rate']}..."
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                vid_path,
                "-map",
                f"0:{v0['index']}",
                "-an",
                "-sn",
                "-vf",
                f"scale={target_video['width']}:{target_video['height']}:flags=lanczos,setsar=1",
                "-r",
                target_video["r_frame_rate"],
                "-c:v",
                "libx264",
                "-profile:v",
                "high",
                "-level:v",
                "4.0",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                str(crf),
                "-preset",
                preset,
                vid_norm,
            ],
            check=True,
        )
        vid_src_args = ["--no-chapters", "-M", "-T", "-A", "-S", vid_norm]
    else:
        mm_vid = [t for t in mm_info["tracks"] if t["type"] == "video"][0]
        vid_src_args = [
            "--no-chapters",
            "-M",
            "-T",
            "-A",
            "-S",
            "-d",
            str(mm_vid["id"]),
            vid_path,
        ]

    # Map audio stream index -> mkvmerge track ID for direct lossless copy
    ff_to_mm_audio_id = {}
    if mm_info and len(mm_audio_by_ff_order) == len(a_streams):
        for fa, ma in zip(a_streams, mm_audio_by_ff_order):
            ff_to_mm_audio_id[fa["index"]] = ma["id"]

    slots = resolve_audio_slots(a_streams, target_audio, map_audio_by)
    first_avail = next((s for s in a_streams), None)

    audio_args = []
    cached_transcodes = {}
    silence_path = None

    for slot_i, (spec, fa) in enumerate(zip(target_audio, slots)):
        if fa is None:
            if missing_audio == "silence":
                if not silence_path:
                    silence_path = os.path.join(work_dir, f"ep{ep_num:02d}_silence.aac")
                    temp_files.append(silence_path)
                    print(f"[#{ep_num:02d}] Generating silence ({ep_dur_est:.1f}s) for missing '{spec['name']}'...")
                    generate_silence_aac(ep_dur_est, silence_path)
                audio_args.append(silence_path)
                continue
            # duplicate mode
            if first_avail is None:
                raise RuntimeError(f"#{ep_num:02d} has no audio tracks at all to duplicate!")
            fa = first_avail
            print(f"[#{ep_num:02d}] Duplicating available audio into missing slot '{spec['name']}'...")

        target_codec = spec["codec"]
        can_copy_uniform = (
            audio_mode == "copy-uniform"
            and batch_audio_uniform
            and fa["index"] in ff_to_mm_audio_id
            and os.path.splitext(vid_path)[1].lower() == ".mkv"
        )
        can_copy_matching = (
            fa["index"] in ff_to_mm_audio_id
            and os.path.splitext(vid_path)[1].lower() == ".mkv"
            and fa["codec_name"] == target_codec
            and int(fa.get("channels") or 0) == 2
            and str(fa.get("sample_rate") or "") == "48000"
        )

        if can_copy_uniform or can_copy_matching:
            audio_args += [
                "--no-chapters",
                "-M",
                "-T",
                "-D",
                "-S",
                "-a",
                str(ff_to_mm_audio_id[fa["index"]]),
                vid_path,
            ]
        else:
            cache_key = (fa["index"], target_codec)
            if cache_key not in cached_transcodes:
                ext = ".aac" if target_codec == "aac" else ".ac3"
                out_a = os.path.join(work_dir, f"ep{ep_num:02d}_s{fa['index']}{ext}")
                temp_files.append(out_a)
                print(
                    f"[#{ep_num:02d}] Transcoding '{spec['name']}' ({fa['codec_name']} {fa.get('channels')}ch) "
                    f"-> {target_codec.upper()} 2ch 48kHz ({ext})..."
                )
                transcode_audio_elementary(vid_path, fa["index"], out_a, target_codec)
                cached_transcodes[cache_key] = out_a
            audio_args.append(cached_transcodes[cache_key])

    mux_cmd = ["mkvmerge", "-q", "-o", ready_mkv] + vid_src_args + audio_args
    print(f"[#{ep_num:02d}] Muxing clean A/V -> {ep_title}")
    res = subprocess.run(mux_cmd, capture_output=True, text=True)
    if res.returncode not in (0, 1):
        print(res.stdout)
        print(res.stderr, file=sys.stderr)
        raise RuntimeError(f"mkvmerge failed for #{ep_num:02d} (code {res.returncode})")
    if res.stdout.strip() or res.stderr.strip():
        print(f"[#{ep_num:02d}] mkvmerge notice: {res.stdout.strip()} {res.stderr.strip()}")

    for tf in temp_files:
        if os.path.exists(tf):
            os.remove(tf)

    ready_dur = float(probe_ffprobe(ready_mkv)["format"]["duration"])
    return ready_mkv, ep_title, srt_path, ready_dur


def verify_merged(
    mkv_path: str,
    ep_durs: list[float],
    ep_srts: list[str | None],
    num_audio_slots: int,
    has_sub_track: bool,
):
    expected_eps = len(ep_durs)
    expected_dur = sum(ep_durs)
    expected_tracks = 1 + num_audio_slots + (1 if has_sub_track else 0)

    meta = probe_mkvmerge(mkv_path)
    tracks = meta["tracks"]
    dur_sec = meta["container"]["properties"]["duration"] / 1e9
    chapters = meta.get("chapters", [])
    num_chapters = chapters[0]["num_entries"] if chapters else 0

    print("\n--- VERIFICATION ---")
    print(
        f"Duration: {dur_sec:.3f}s (expected ~{expected_dur:.3f}s, diff {abs(dur_sec - expected_dur):.3f}s)"
    )
    print(f"Chapters: {num_chapters} (expected {expected_eps})")
    for t in tracks:
        p = t["properties"]
        print(
            f"  Track {t['id']}: {t['type']} | {t['codec']} | lang={p.get('language_ietf', p.get('language'))} "
            f"| name={p.get('track_name')} | default={p.get('default_track')} | ch={p.get('audio_channels')}"
        )

    assert len(tracks) == expected_tracks, f"Expected {expected_tracks} tracks, got {len(tracks)}"
    assert abs(dur_sec - expected_dur) < 2.0, f"Duration mismatch: {dur_sec} vs {expected_dur}"
    assert num_chapters == expected_eps, f"Expected {expected_eps} chapters, got {num_chapters}"

    if has_sub_track:
        sub_out = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", mkv_path, "-map", "0:s:0", "-f", "srt", "-"],
            text=True,
        )
        timestamps = re.findall(r"(\d\d):(\d\d):(\d\d),\d\d\d -->", sub_out)
        secs = [int(h) * 3600 + int(m) * 60 + int(s) for h, m, s in timestamps]
        print(f"Subtitle cues: {len(secs)}, first={timestamps[0]}, last={timestamps[-1]}")
        cur = 0.0
        for i, (d, srt_p) in enumerate(zip(ep_durs, ep_srts), start=1):
            if is_valid_srt(srt_p):
                ep_cues = [s for s in secs if cur <= s < cur + d]
                assert len(ep_cues) > 0, f"Episode {i} window has 0 subtitle cues despite valid SRT!"
            cur += d

    # Strict zero-error decode check across every boundary + mid-episode seek (video + ALL audio tracks)
    check_points = []
    cur = 0.0
    for i, d in enumerate(ep_durs):
        check_points.append((f"Ep{i+1} mid", cur + d * 0.5, 4))
        if i > 0:
            check_points.append((f"Ep{i}->Ep{i+1} boundary", max(0.0, cur - 3.0), 6))
        cur += d

    map_args = ["-map", "0:v:0"]
    for ai in range(num_audio_slots):
        map_args += ["-map", f"0:a:{ai}"]

    for label, ss, dur in check_points:
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{ss:.2f}", "-t", str(dur), "-i", mkv_path]
            + map_args
            + ["-fps_mode", "vfr", "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=True,
        )
        if res.stderr.strip():
            raise RuntimeError(f"Decode errors at {label} (ss={ss:.2f}s):\n{res.stderr}")

    print(
        f"Strict zero-error decode check ({len(check_points)} boundaries & seeks, "
        f"video + all {num_audio_slots} audio tracks): PASSED"
    )


def merge_batch(
    batch_nums: list[int],
    items: dict[int, tuple[str, str | None]],
    probes: dict[int, dict],
    target_video: dict,
    target_audio: list[dict],
    out_dir: str,
    output_pattern: str,
    audio_mode: str,
    missing_audio: str,
    map_audio_by: str,
    sub_lang: str,
    sub_name: str,
    crf: int,
    preset: str,
    delete_originals: bool,
    requested_work_root: str | None,
):
    os.makedirs(out_dir, exist_ok=True)
    start_num, end_num = batch_nums[0], batch_nums[-1]
    out_name = output_pattern.format(start=start_num, end=end_num)
    est_bytes = sum(os.path.getsize(items[n][0]) for n in batch_nums)
    work_root = choose_work_root(requested_work_root, est_bytes)
    work_dir = os.path.join(work_root, f"batch_{start_num:02d}_{end_num:02d}")
    if os.path.exists(work_dir):
        shutil.rmtree(work_dir)
    os.makedirs(work_dir, exist_ok=True)

    concat_mkv = os.path.join(work_dir, "concat.mkv")
    chapters_txt = os.path.join(work_dir, "chapters.txt")
    merged_srt = os.path.join(work_dir, "merged.srt")
    staged_out = os.path.join(work_dir, out_name)
    final_out = os.path.join(out_dir, out_name)

    # Determine whether audio is completely uniform across this batch (for copy-uniform mode)
    batch_a_sigs = set()
    for n in batch_nums:
        a_streams = get_audio_streams(probes[n])
        batch_a_sigs.add(
            tuple(
                (s["codec_name"], int(s.get("channels") or 0), str(s.get("sample_rate") or ""))
                for s in a_streams
            )
        )
    batch_audio_uniform = (
        len(batch_a_sigs) == 1 and len(next(iter(batch_a_sigs))) == len(target_audio)
    )

    try:
        ready_files = []
        ep_titles = []
        ep_durs = []
        ep_srts = []
        src_files_to_delete = []

        print(f"\n================ BATCH #{start_num:02d}-#{end_num:02d} -> {out_name} ================")
        for ep in batch_nums:
            vid_p, srt_p = items[ep]
            src_files_to_delete.append(vid_p)
            if srt_p:
                src_files_to_delete.append(srt_p)
            ready_mkv, ep_title, _, dur = prepare_episode(
                ep_num=ep,
                vid_path=vid_p,
                srt_path=srt_p,
                ff_info=probes[ep],
                target_video=target_video,
                target_audio=target_audio,
                batch_audio_uniform=batch_audio_uniform,
                audio_mode=audio_mode,
                missing_audio=missing_audio,
                map_audio_by=map_audio_by,
                crf=crf,
                preset=preset,
                work_dir=work_dir,
            )
            ready_files.append(ready_mkv)
            ep_titles.append(ep_title)
            ep_durs.append(dur)
            ep_srts.append(srt_p)

        # Concatenate video + audio tracks via ffmpeg concat demuxer (preserves in-band H.264 SPS/PPS)
        list_txt = os.path.join(work_dir, "concat_list.txt")
        with open(list_txt, "w", encoding="utf-8") as f:
            for rf in ready_files:
                safe_rf = rf.replace("'", "'\\''")
                f.write(f"file '{safe_rf}'\n")

        concat_maps = ["-map", "0:v:0"]
        for ai in range(len(target_audio)):
            concat_maps += ["-map", f"0:a:{ai}"]

        print(f"\nConcatenating {len(ready_files)} episodes (in-band SPS/PPS, zero video re-encode)...")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "warning", "-f", "concat", "-safe", "0", "-i", list_txt]
            + concat_maps
            + ["-c", "copy", concat_mkv],
            check=True,
        )

        for rf in ready_files:
            os.remove(rf)

        cur_t = 0.0
        srt_entries = []
        with open(chapters_txt, "w", encoding="utf-8") as cf:
            for idx, (title, dur, srt_p) in enumerate(zip(ep_titles, ep_durs, ep_srts), start=1):
                cf.write(f"CHAPTER{idx:02d}={fmt_chapter_time(cur_t)}\n")
                cf.write(f"CHAPTER{idx:02d}NAME={title}\n")
                srt_entries.append((srt_p, cur_t))
                cur_t += dur

        num_cues = merge_srts(srt_entries, merged_srt)
        print(f"Merged SRT cues: {num_cues}")

        # Finalize clean MKV with metadata, flags, chapters & merged subtitle track
        final_mux = [
            "mkvmerge",
            "-q",
            "-o",
            staged_out,
            "--title",
            os.path.splitext(out_name)[0],
            "--chapters",
            chapters_txt,
            "--language", "0:und",
            "--default-track-flag", "0:yes",
        ]
        for ai, spec in enumerate(target_audio, start=1):
            final_mux += [
                "--track-name", f"{ai}:{spec['name']}",
                "--language", f"{ai}:{spec['lang']}",
                "--default-track-flag", f"{ai}:{'yes' if ai == 1 else 'no'}",
            ]
        final_mux.append(concat_mkv)

        if num_cues > 0:
            final_mux += [
                "--sub-charset", "0:UTF-8",
                "--track-name", f"0:{sub_name}",
                "--language", f"0:{sub_lang}",
                "--default-track-flag", "0:yes",
                merged_srt,
            ]

        print(f"Finalizing {out_name} with metadata, chapters & subtitles...")
        res = subprocess.run(final_mux, capture_output=True, text=True)
        if res.returncode not in (0, 1):
            print(res.stdout)
            print(res.stderr, file=sys.stderr)
            raise RuntimeError(f"Final mkvmerge failed (code {res.returncode})")
        if res.stdout.strip() or res.stderr.strip():
            print("mkvmerge notice:", res.stdout.strip(), res.stderr.strip())

        os.remove(concat_mkv)

        # Strict verification BEFORE touching disk or originals
        verify_merged(staged_out, ep_durs, ep_srts, len(target_audio), num_cues > 0)

        staged_size = os.path.getsize(staged_out)
        free_bytes = shutil.disk_usage(out_dir).free
        src_total = sum(os.path.getsize(p) for p in src_files_to_delete if os.path.exists(p))

        deleted_first = False
        if delete_originals and free_bytes < staged_size + 100 * 1024 * 1024:
            # Pre-check BEFORE deleting a single source file!
            if free_bytes + src_total < staged_size + 150 * 1024 * 1024:
                raise RuntimeError(
                    f"Insufficient disk space even after deleting originals: need "
                    f"{(staged_size + 150 * 1024 * 1024) / (1024 * 1024):.1f} MB, have "
                    f"{(free_bytes + src_total) / (1024 * 1024):.1f} MB. "
                    f"No originals were deleted. Staged file preserved at: {staged_out}"
                )
            for p in src_files_to_delete:
                if os.path.exists(p):
                    os.remove(p)
            deleted_first = True
            print(
                f"Deleted {len(src_files_to_delete)} original files first to make space for #{start_num:02d}-#{end_num:02d}."
            )
            free_bytes = shutil.disk_usage(out_dir).free

        if free_bytes < staged_size + 50 * 1024 * 1024:
            raise RuntimeError(
                f"Insufficient disk space in {out_dir}: need "
                f"{(staged_size + 50 * 1024 * 1024) / (1024 * 1024):.1f} MB, have "
                f"{free_bytes / (1024 * 1024):.1f} MB. Staged file preserved at: {staged_out}"
            )

        print(f"Copying {out_name} ({staged_size / (1024 * 1024):.1f} MB) to {out_dir}...")
        shutil.copy2(staged_out, final_out)
        if os.path.getsize(final_out) != staged_size:
            raise RuntimeError(f"Size mismatch after copy! Staged file preserved at: {staged_out}")

        if delete_originals and not deleted_first:
            for p in src_files_to_delete:
                if os.path.exists(p):
                    os.remove(p)
            print(f"Deleted {len(src_files_to_delete)} original files for #{start_num:02d}-#{end_num:02d}.")

        # Only delete work_dir AFTER verified copy succeeds
        shutil.rmtree(work_dir)
        print(
            f"SUCCESS: {final_out} (free space: {shutil.disk_usage(out_dir).free / (1024 * 1024):.0f} MB)"
        )
    except Exception:
        if os.path.exists(staged_out):
            print(f"PRESERVED staged output at: {staged_out}", file=sys.stderr)
        raise


def main():
    ap = argparse.ArgumentParser(description="Safely batch-merge video + SRT files into MKV.")
    ap.add_argument("--input-dir", required=True)
    ap.add_argument("--pattern", required=True, help="Regex with 1 capture group for sequence number")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument(
        "--output-pattern",
        required=True,
        help="Python format string using {start} and {end}, e.g. 'Show_S01_E{start:02d}_E{end:02d}.mkv'",
    )
    ap.add_argument("--batch-size", type=int, required=True)
    ap.add_argument("--start", type=int, default=None)
    ap.add_argument("--end", type=int, default=None)
    ap.add_argument("--fold-remainder", action="store_true")
    ap.add_argument("--batch-index", type=int, default=None, help="1-based batch index to run alone")
    ap.add_argument("--audio-mode", choices=["aac-stereo", "copy-uniform"], default="aac-stereo")
    ap.add_argument("--missing-audio", choices=["duplicate", "silence"], default="duplicate")
    ap.add_argument("--map-audio-by", choices=["index", "title"], default="index")
    ap.add_argument(
        "--audio-spec",
        default=None,
        help="Optional comma-separated 'name:lang:codec' list, e.g. '粵語:zh-HK:aac,國語:zh-TW:aac,英語:en:ac3'",
    )
    ap.add_argument("--sub-lang", default="und")
    ap.add_argument("--sub-name", default="Subtitles")
    ap.add_argument("--crf", type=int, default=20)
    ap.add_argument("--preset", default="fast")
    ap.add_argument("--delete-originals", action="store_true")
    ap.add_argument("--work-root", default=None)
    args = ap.parse_args()

    items = discover_items(args.input_dir, args.pattern, args.start, args.end)
    nums = sorted(items.keys())
    if not nums:
        print("ERROR: No matching video files found.", file=sys.stderr)
        sys.exit(1)

    batches = compute_batches(nums, args.batch_size, args.fold_remainder)
    if args.batch_index is not None:
        if args.batch_index < 1 or args.batch_index > len(batches):
            raise ValueError(f"--batch-index must be between 1 and {len(batches)}")
        selected_batches = [batches[args.batch_index - 1]]
    else:
        selected_batches = batches

    probes, target_video, target_audio = infer_majority_specs(items, args.audio_mode, args.audio_spec)
    print(f"Target video spec: {target_video}")
    print(f"Target audio spec: {target_audio}")
    print(f"Running {len(selected_batches)} of {len(batches)} planned batch(es).")

    for b in selected_batches:
        merge_batch(
            batch_nums=b,
            items=items,
            probes=probes,
            target_video=target_video,
            target_audio=target_audio,
            out_dir=args.output_dir,
            output_pattern=args.output_pattern,
            audio_mode=args.audio_mode,
            missing_audio=args.missing_audio,
            map_audio_by=args.map_audio_by,
            sub_lang=args.sub_lang,
            sub_name=args.sub_name,
            crf=args.crf,
            preset=args.preset,
            delete_originals=args.delete_originals,
            requested_work_root=args.work_root,
        )


if __name__ == "__main__":
    main()
