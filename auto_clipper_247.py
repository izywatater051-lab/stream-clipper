#!/usr/bin/env python3
"""
auto_clipper_247.py — 24/7 Automated Twitch Viral 9:16 Shorts Clipper Daemon.

Continuously watches one or more Twitch channels for new viral clips, skips
already-processed clips via persistent state.json, finds the audio-energy peak
for a 1.15s flash-forward cold open, renders 1080x1920 vertical Shorts with
hook banners, animated word-pop Whisper captions (with profanity masking),
retention progress bar, and -14 LUFS loudness mastering.

Dependencies:
  ffmpeg + ffprobe + fonts-liberation (system)
  pip install yt-dlp faster-whisper numpy
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from faster_whisper import WhisperModel

HYPE_WORDS = {
    "AHHH", "AHH", "NO", "WAIT", "STOP", "OMG", "GOD", "FIRE", "BRO",
    "WHAT", "CRAZY", "HEART", "JOKE", "RUN", "DEAD", "SCARED", "INSANE",
    "WHOA", "WOAH", "CRASH", "WILD", "COOKED",
}

PROFANITY_MASK = {
    "fuck": "F***", "fucking": "F***ING", "fucked": "F***ED",
    "motherfucker": "M*****F***ER", "shit": "SH*T", "shitting": "SH*TTING",
    "bitch": "B*TCH", "ass": "A**", "asshole": "A**HOLE",
}

STOP_REQUESTED = False


def handle_signal(signum, _frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True
    logging.info("Received signal %s — shutting down gracefully after current step...", signum)


def setup_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)


def run_cmd(cmd: List[str], timeout: int = 300) -> str:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd[:6])}...\n{res.stderr[-1200:]}")
    return res.stdout


def ass_time(s: float) -> str:
    s = max(0.0, s)
    h, rem = divmod(int(s), 3600)
    m, sec = divmod(rem, 60)
    cs = min(99, int(round((s - math.floor(s)) * 100)))
    return f"{h}:{m:02d}:{sec:02d}.{cs:02d}"


def clean_word(w: str) -> str:
    m = re.match(r"^([^a-zA-Z0-9']*)([a-zA-Z0-9']+)([^a-zA-Z0-9']*)$", w)
    if m and m.group(2).lower() in PROFANITY_MASK:
        return f"{m.group(1)}{PROFANITY_MASK[m.group(2).lower()]}{m.group(3)}"
    return w.upper()


def esc_ass(t: str) -> str:
    return t.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def slugify(text: str, max_len: int = 36) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", text.lower()).strip("_")
    return (s[:max_len].strip("_") or "clip")


def fit_words(words: List[str], max_chars: int = 24) -> str:
    out = []
    length = 0
    for w in words:
        add = len(w) + (1 if out else 0)
        if out and length + add > max_chars:
            break
        out.append(w)
        length += add
    return " ".join(out)[:max_chars]


def build_hook_lines(channel: str, title: str) -> Tuple[str, str]:
    """Generate punchy 2-line hook banner from Twitch clip title (word-boundary safe)."""
    cleaned = re.sub(r"[^\x20-\x7E]+", "", title or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) < 4 or cleaned.lower() in {"a", "s", "w", "clip", "lmao", "lmfao", "wild", "sus", "clip it", "gchf"}:
        return (f"@{channel.upper()} LIVE", "WAIT FOR THIS MOMENT")
    words = cleaned.upper().split()
    if len(words) <= 3:
        return (f"@{channel.upper()} MOMENT", fit_words(words, 24))
    mid = max(2, min(4, len(words) // 2))
    line1 = fit_words(words[:mid], 24)
    line2 = fit_words(words[mid:], 24)
    return (line1, line2)


def fetch_channel_clips(channel: str, time_range: str = "24hr", limit: int = 10) -> List[Dict]:
    url = f"https://www.twitch.tv/{channel}/clips?filter=clips&range={time_range}"
    cmd = ["yt-dlp", "--flat-playlist", "--playlist-end", str(limit), "--dump-json", url]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=90)
    if res.returncode != 0 and not res.stdout.strip():
        raise RuntimeError(f"yt-dlp failed for @{channel}: {res.stderr[-500:]}")
    clips = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        clip_url = item.get("url") or item.get("webpage_url") or ""
        clip_id = item.get("id") or clip_url.rstrip("/").split("/")[-1]
        if not clip_url or not clip_id:
            continue
        clips.append({
            "id": str(clip_id),
            "channel": channel,
            "title": item.get("title") or "Untitled Clip",
            "duration": float(item.get("duration") or 0.0),
            "views": int(item.get("view_count") or 0),
            "url": clip_url,
        })
    return clips


def find_audio_peak(media_path: Path, dur: float) -> Optional[float]:
    """Find the loudest 1s moment (excluding first 2s and last 1.5s) for a 1.15s flash-forward hook."""
    if dur < 6.0:
        return None
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(media_path), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
        timeout=60,
    )
    pcm = np.frombuffer(raw, dtype=np.float32)
    if len(pcm) < 16000 * 4:
        return None
    step = 8000
    win = 16000
    best_t, best_rms = None, -1.0
    start_sample = int(2.0 * 16000)
    end_sample = max(start_sample + win, int((dur - 1.6) * 16000))
    for i in range(start_sample, min(len(pcm) - win, end_sample), step):
        rms = float(np.sqrt(np.mean(pcm[i:i + win] ** 2)))
        if rms > best_rms:
            best_rms = rms
            best_t = i / 16000.0
    return round(best_t, 2) if best_t is not None else None


def render_viral_short(
    clip: Dict,
    out_path: Path,
    layout: str,
    model: WhisperModel,
    max_duration: float = 35.0,
) -> Dict:
    """Download a Twitch clip and render a 1080x1920 viral Short with hook, pop captions, and -14 LUFS."""
    tmp = Path(tempfile.mkdtemp(prefix="v247_"))
    try:
        src = tmp / "src.mp4"
        run_cmd([
            "yt-dlp", "-q",
            "-f", "1080/720/best[height<=1080]/best",
            "--merge-output-format", "mp4",
            "-o", str(src),
            clip["url"],
        ], timeout=180)

        probe = json.loads(run_cmd([
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=width,height,codec_type",
            "-of", "json", str(src),
        ]))
        dur = float(probe["format"]["duration"])
        vstream = next(s for s in probe["streams"] if s["codec_type"] == "video")
        src_w, src_h = int(vstream["width"]), int(vstream["height"])

        if layout == "split":
            cam_w = max(2, int(round(src_w * 520 / 1920)) & ~1)
            cam_h = max(2, int(round(src_h * 340 / 1080)) & ~1)
            game_w = max(2, int(round(src_w * 1012 / 1920)) & ~1)
            game_x = max(0, min(src_w - game_w, int(round(src_w * 454 / 1920))))
            vf_base = (
                f"split=2[c][g];"
                f"[c]crop={cam_w}:{cam_h}:0:0,scale=1080:768:force_original_aspect_ratio=increase,crop=1080:768,setsar=1[t];"
                f"[g]crop={game_w}:{src_h}:{game_x}:0,scale=1080:1152:force_original_aspect_ratio=increase,crop=1080:1152,setsar=1[b];"
                f"[t][b]vstack=inputs=2,eq=contrast=1.06:saturation=1.14,unsharp=3:3:0.4[vout]"
            )
            filter_args = ["-filter_complex", vf_base, "-map", "[vout]", "-map", "0:a:0?"]
        else:
            crop_w = min(src_w, int(round(src_h * 9 / 16)) & ~1)
            crop_x = (src_w - crop_w) // 2
            vf_base = (
                f"crop={crop_w}:{src_h}:{crop_x}:0,scale=1080:1920:flags=lanczos,"
                f"setsar=1,eq=contrast=1.06:saturation=1.15,unsharp=3:3:0.45"
            )
            filter_args = ["-vf", vf_base]

        hook_at = find_audio_peak(src, dur)
        segs = []
        hook_dur = 0.0
        if hook_at is not None and 0.0 <= hook_at < dur - 1.25:
            hook_dur = 1.15
            s0 = tmp / "s0.mp4"
            run_cmd([
                "ffmpeg", "-y", "-v", "error", "-ss", f"{hook_at:.2f}", "-i", str(src),
                "-t", f"{hook_dur:.2f}", *filter_args,
                "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(s0),
            ])
            segs.append(s0)

        s1 = tmp / "s1.mp4"
        run_cmd([
            "ffmpeg", "-y", "-v", "error", "-i", str(src),
            "-t", f"{min(dur, max_duration):.2f}", *filter_args,
            "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(s1),
        ])
        segs.append(s1)

        joined = tmp / "joined.mp4"
        if len(segs) == 1:
            shutil.copy2(segs[0], joined)
        else:
            lst = tmp / "list.txt"
            lst.write_text("\n".join(f"file '{x.as_posix()}'" for x in segs) + "\n", encoding="utf-8")
            run_cmd(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])

        total = float(run_cmd([
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(joined)
        ]).strip())

        pcm = np.frombuffer(subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(joined), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            timeout=60,
        ), dtype=np.float32)

        words = []
        segs_iter, _ = model.transcribe(pcm, word_timestamps=True, vad_filter=True, language="en")
        for seg in segs_iter:
            for w in (seg.words or []):
                tok = (w.word or "").strip()
                if tok and getattr(w, "probability", 1.0) >= 0.38 and (w.end - w.start) <= 2.2 and w.start >= max(0.0, hook_dur - 0.05):
                    words.append({"w": clean_word(tok), "s": w.start, "e": min(w.end, w.start + 1.0)})

        chunks, cur = [], []
        for w in words:
            if cur and (len(cur) >= 3 or (w["s"] - cur[-1]["e"] > 0.36)):
                chunks.append(cur)
                cur = []
            cur.append(w)
        if cur:
            chunks.append(cur)

        hook_top, hook_sub = build_hook_lines(clip["channel"], clip["title"])
        credit = f"Credit: @{clip['channel']}"

        ass = tmp / "subs.ass"
        lines = [
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nScaledBorderAndShadow: yes",
            "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
            "Style: Top,Liberation Sans,66,&H00FFFFFF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,1,0,1,8,4,8,55,55,205,1",
            "Style: Sub,Liberation Sans,72,&H0000EAFF,&H0000EAFF,&H00000000,&HB0000000,-1,0,0,0,100,100,1,0,1,8,4,8,55,55,282,1",
            "Style: Cap,Liberation Sans,82,&H00FFFFFF,&H0000EAFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,8,4,2,65,65,420,1",
            "Style: Cred,Liberation Sans,34,&H26FFFFFF,&H00FFFFFF,&H33000000,&H66000000,-1,0,0,0,100,100,0.5,0,1,3,2,7,48,48,95,1",
            "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
            f"Dialogue: 1,0:00:00.00,{ass_time(total)},Cred,,0,0,0,,{esc_ass(credit)}",
            f"Dialogue: 3,0:00:00.00,{ass_time(min(3.6, total))},Top,,0,0,0,,{{\\fad(80,220)}}{esc_ass(hook_top)}",
            f"Dialogue: 3,0:00:00.00,{ass_time(min(3.6, total))},Sub,,0,0,0,,{{\\fad(80,220)}}{esc_ass(hook_sub)}",
        ]
        for ch in chunks:
            for i, w in enumerate(ch):
                end = min(total, w["s"] + 1.1, ch[i + 1]["s"] if i + 1 < len(ch) else w["e"] + 0.16)
                parts = []
                for j, item in enumerate(ch):
                    txt = esc_ass(item["w"])
                    if j == i:
                        col = "&H00303BFF&" if re.sub(r"[^A-Z']", "", item["w"]) in HYPE_WORDS else "&H0000EAFF&"
                        parts.append(f"{{\\c{col}\\fscx112\\fscy112}}{txt}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
                    else:
                        parts.append(txt)
                lines.append(f"Dialogue: 2,{ass_time(w['s'])},{ass_time(max(w['s'] + 0.06, end))},Cap,,0,0,0,,{' '.join(parts)}")
        ass.write_text("\n".join(lines) + "\n", encoding="utf-8")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        esc_p = str(ass).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        run_cmd([
            "ffmpeg", "-y", "-v", "error", "-i", str(joined),
            "-vf", f"ass='{esc_p}',drawbox=x=0:y=1910:w='iw*t/{total:.3f}':h=10:color=#FFEA00@0.92:t=fill",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-r", "30",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart",
            str(out_path),
        ], timeout=300)

        return {
            "id": clip["id"],
            "channel": clip["channel"],
            "title": clip["title"],
            "views": clip["views"],
            "source_url": clip["url"],
            "output_path": str(out_path),
            "duration": round(total, 2),
            "size_mb": round(out_path.stat().st_size / (1024 * 1024), 2),
            "hook_at": hook_at,
            "hook_top": hook_top,
            "hook_sub": hook_sub,
            "layout": layout,
            "rendered_at": datetime.now(timezone.utc).isoformat(),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def load_state(state_path: Path) -> Dict:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"seen_ids": {}, "history": []}


def save_state(state_path: Path, state: Dict) -> None:
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(state_path)


def prune_old_clips(output_dir: Path, max_keep: int) -> None:
    if max_keep <= 0:
        return
    mp4s = sorted(output_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in mp4s[max_keep:]:
        try:
            old.unlink()
            logging.info("Pruned old clip to maintain max-keep=%d: %s", max_keep, old.name)
        except OSError as exc:
            logging.warning("Could not prune %s: %s", old.name, exc)


def parse_channel_specs(raw: str, default_layout: str) -> List[Tuple[str, str]]:
    """Parse 'lacy,caseoh_:split' into [('lacy', default_layout), ('caseoh_', 'split')]."""
    specs = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            ch, lay = entry.split(":", 1)
            lay = lay.strip().lower()
            if lay not in {"crop", "split"}:
                lay = default_layout
            specs.append((ch.strip().lstrip("@"), lay))
        else:
            specs.append((entry.lstrip("@"), default_layout))
    return specs


def run_cycle(
    channel_specs: List[Tuple[str, str]],
    args: argparse.Namespace,
    model: WhisperModel,
    output_dir: Path,
    state_path: Path,
    state: Dict,
) -> int:
    rendered_this_cycle = 0
    for channel, layout in channel_specs:
        if STOP_REQUESTED:
            break
        logging.info("Polling @%s (range=%s, min_views=%d, layout=%s)...", channel, args.range, args.min_views, layout)
        try:
            clips = fetch_channel_clips(channel, time_range=args.range, limit=args.fetch_limit)
        except Exception as exc:
            logging.error("Failed to fetch clips for @%s: %s", channel, exc)
            continue

        candidates = [
            c for c in clips
            if c["id"] not in state["seen_ids"]
            and c["views"] >= args.min_views
            and args.min_duration <= (c["duration"] or 0.0) <= args.max_source_duration
        ]
        logging.info("  Found %d fetched, %d new qualifying clips for @%s", len(clips), len(candidates), channel)

        for clip in candidates:
            if STOP_REQUESTED or rendered_this_cycle >= args.max_per_cycle:
                break
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            out_file = output_dir / f"{channel}_{ts}_{slugify(clip['title'])}.mp4"
            logging.info("  Rendering [%d views, %.0fs] %s -> %s", clip["views"], clip["duration"], clip["title"], out_file.name)
            try:
                info = render_viral_short(
                    clip=clip,
                    out_path=out_file,
                    layout=layout,
                    model=model,
                    max_duration=args.max_duration,
                )
                state["seen_ids"][clip["id"]] = info["rendered_at"]
                state["history"].append(info)
                state["history"] = state["history"][-500:]
                save_state(state_path, state)
                rendered_this_cycle += 1
                logging.info("  DONE: %s (%.1fs, %.1f MB)", out_file.name, info["duration"], info["size_mb"])
            except Exception as exc:
                logging.error("  Render failed for %s (%s): %s", clip["id"], clip["url"], exc)

    prune_old_clips(output_dir, args.max_keep)
    return rendered_this_cycle


def sleep_interruptible(seconds: int) -> None:
    end = time.monotonic() + max(1, seconds)
    while not STOP_REQUESTED and time.monotonic() < end:
        time.sleep(min(2.0, end - time.monotonic()))


def main() -> int:
    parser = argparse.ArgumentParser(description="24/7 Automated Twitch Viral 9:16 Shorts Clipper Daemon.")
    parser.add_argument("--channels", default="lacy", help="Comma-separated Twitch channels, optional :crop or :split (e.g. lacy,caseoh_:split).")
    parser.add_argument("--output-dir", "-o", default="auto_clips", help="Directory to save rendered viral Shorts.")
    parser.add_argument("--interval", type=int, default=1800, help="Seconds between poll cycles (default: 1800 = 30 min).")
    parser.add_argument("--range", choices=["24hr", "7d", "30d", "all"], default="7d", help="Twitch clips timeframe (default: 7d).")
    parser.add_argument("--min-views", type=int, default=1000, help="Minimum views to auto-clip (default: 1000).")
    parser.add_argument("--min-duration", type=float, default=10.0, help="Min source clip seconds (default: 10).")
    parser.add_argument("--max-source-duration", type=float, default=65.0, help="Max source clip seconds (default: 65).")
    parser.add_argument("--max-duration", type=float, default=35.0, help="Max rendered clip seconds (default: 35).")
    parser.add_argument("--max-per-cycle", type=int, default=2, help="Max new Shorts to render per poll cycle (default: 2).")
    parser.add_argument("--fetch-limit", type=int, default=12, help="Top clips to inspect per channel each cycle (default: 12).")
    parser.add_argument("--layout", choices=["crop", "split"], default="crop", help="Default 9:16 layout (default: crop).")
    parser.add_argument("--model", default="base.en", help="faster-whisper model (default: base.en).")
    parser.add_argument("--max-keep", type=int, default=100, help="Keep latest N .mp4 files on disk; 0 = unlimited (default: 100).")
    parser.add_argument("--once", action="store_true", help="Run a single poll+render cycle and exit (useful for cron/testing).")
    args = parser.parse_args()

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    state_path = output_dir / "state.json"
    log_path = output_dir / "auto_clipper.log"
    setup_logging(log_path)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    channel_specs = parse_channel_specs(args.channels, args.layout)
    if not channel_specs:
        logging.error("No valid channels specified.")
        return 1

    logging.info("==================================================")
    logging.info("Starting 24/7 Twitch Viral Clipper Daemon")
    logging.info("Channels: %s | Range: %s | Interval: %ds | Out: %s", channel_specs, args.range, args.interval, output_dir)
    logging.info("Loading faster-whisper model '%s'...", args.model)
    model = WhisperModel(args.model, device="cpu", compute_type="int8", cpu_threads=min(4, os.cpu_count() or 4))
    state = load_state(state_path)
    logging.info("Model ready. Previously processed clips: %d", len(state.get("seen_ids", {})))

    cycle_num = 0
    while not STOP_REQUESTED:
        cycle_num += 1
        logging.info("--- Cycle #%d starting ---", cycle_num)
        try:
            count = run_cycle(channel_specs, args, model, output_dir, state_path, state)
            logging.info("--- Cycle #%d complete: rendered %d new Short(s) ---", cycle_num, count)
        except Exception as exc:
            logging.exception("Unexpected error in cycle #%d: %s", cycle_num, exc)

        if args.once or STOP_REQUESTED:
            break
        logging.info("Sleeping %d seconds until next check...", args.interval)
        sleep_interruptible(args.interval)

    logging.info("Daemon stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
