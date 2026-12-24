#!/usr/bin/env python3
"""
viral_clipper.py: High-retention viral Shorts/Reels styler for stream clips.

Applies proven Shorts retention engineering (3,098-Shorts study):
  1. 1.2s Flash-Forward Visual Hook at Frame 1 (passes the Silent First-Frame Test)
  2. Tight story-length editing (jump-cuts dead air & trims slow tails)
  3. Smooth tracked / keyframed 9:16 vertical crop (1080x1920)
  4. Bold top Hook Title banner (first 3.5s) + clean Credit watermark
  5. Animated word-by-word pop captions (yellow active word, red hype-word accent,
     auto profanity masking for algorithm safety) via faster-whisper
  6. Punchy color/contrast polish, micro-zoom emphasis, thin retention progress bar,
     and -14 LUFS broadcast loudness mastering
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

# Words accented in fiery red (#FF3B30) when spoken for extra emotional punch
HYPE_WORDS = {
    "AHHH", "AHH", "NO", "WAIT", "STOP", "OMG", "GOD", "FIRE", "BRO",
    "WHAT", "CRAZY", "HEART", "DROPPED", "PLAYING", "JOKE", "DON'T", "NEVER",
    "HELP", "RUN", "DEAD", "SCARED", "INSANE", "WHOA", "WOAH",
}

# Light algorithm-safe caption masking (keeps meaning 100% clear without demonetization triggers)
PROFANITY_MAP = {
    "fuck": "F***",
    "fucking": "F***ING",
    "fucked": "F***ED",
    "motherfucker": "M*****F***ER",
    "shit": "SH*T",
    "shitting": "SH*TTING",
    "bitch": "B*TCH",
    "ass": "A**",
    "asshole": "A**HOLE",
}


def run_cmd(cmd: List[str], capture: bool = False) -> subprocess.CompletedProcess:
    if capture:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    else:
        res = subprocess.run(cmd)
    if res.returncode != 0:
        err = res.stderr[-1500:] if capture and res.stderr else ""
        raise RuntimeError(f"Command failed (exit {res.returncode}): {' '.join(cmd)}\n{err}")
    return res


def probe_media(path: Path) -> Dict:
    res = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=width,height,codec_type",
            "-of", "json", str(path),
        ],
        capture=True,
    )
    data = json.loads(res.stdout)
    dur = float(data.get("format", {}).get("duration", 0.0))
    w, h = 1920, 1080
    for st in data.get("streams", []):
        if st.get("codec_type") == "video":
            w, h = int(st.get("width", 1920)), int(st.get("height", 1080))
            break
    return {"duration": dur, "width": w, "height": h}


def decode_pcm_16k(path: Path) -> np.ndarray:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32)


def ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int(round((seconds - math.floor(seconds)) * 100))
    if cs >= 100:
        cs = 0
        s += 1
        if s >= 60:
            s = 0
            m += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def mask_word(word: str) -> str:
    prefix = ""
    suffix = ""
    core = word
    m = re.match(r"^([^a-zA-Z0-9']*)([a-zA-Z0-9']+)([^a-zA-Z0-9']*)$", word)
    if m:
        prefix, core, suffix = m.group(1), m.group(2), m.group(3)
    low = core.lower()
    if low in PROFANITY_MAP:
        return f"{prefix}{PROFANITY_MAP[low]}{suffix}"
    return word.upper()


def build_keyframe_crop_expr(knots: List[Tuple[float, float]], max_x: float) -> str:
    """Build a balanced binary tree piecewise-linear FFmpeg crop X expression from (time, x) knots."""
    if not knots:
        return f"{max_x / 2.0:.1f}"
    clamped = [(t, max(0.0, min(max_x, x))) for t, x in sorted(knots, key=lambda kv: kv[0])]
    if len(clamped) == 1:
        return f"{clamped[0][1]:.1f}"

    segments: List[Tuple[float, str]] = []
    for i in range(len(clamped) - 1):
        t0, x0 = clamped[i]
        t1, x1 = clamped[i + 1]
        dt = max(0.01, t1 - t0)
        slope = (x1 - x0) / dt
        seg = f"{x0:.1f}+{slope:.2f}*(t-{t0:.2f})" if abs(slope) >= 0.05 else f"{x0:.1f}"
        segments.append((t1, seg))
    segments.append((float("inf"), f"{clamped[-1][1]:.1f}"))

    def build_tree(lo: int, hi: int) -> str:
        if lo == hi:
            return segments[lo][1]
        mid = (lo + hi) // 2
        return f"if(lt(t,{segments[mid][0]:.2f}),{build_tree(lo, mid)},{build_tree(mid + 1, hi)})"

    return build_tree(0, len(segments) - 1)


def render_segment_vertical(
    src_path: Path,
    start: float,
    end: float,
    out_path: Path,
    crop_knots: List[Tuple[float, float]],
    zoom: float = 1.0,
    fps: int = 30,
    hook_punch: bool = False,
) -> None:
    """Cut [start, end] from src_path, apply keyframed 9:16 crop + polish, output 1080x1920."""
    info = probe_media(src_path)
    src_w, src_h = info["width"], info["height"]
    dur = max(0.2, end - start)

    # Shift knot timestamps into segment-local time
    local_knots = [(max(0.0, t - start), x) for t, x in crop_knots]
    crop_h = int(round(src_h / zoom))
    crop_h -= crop_h % 2
    crop_w = int(round(crop_h * 9 / 16))
    crop_w -= crop_w % 2
    crop_w = min(crop_w, src_w)
    max_x = float(max(0, src_w - crop_w))
    y_off = (src_h - crop_h) // 2

    # Adjust knots from base 608-wide crop center into zoomed crop width
    base_cw = int(round(src_h * 9 / 16))
    delta_x = (base_cw - crop_w) / 2.0
    adj_knots = [(t, x + delta_x) for t, x in local_knots] if local_knots else [(0.0, max_x / 2.0)]
    x_expr = build_keyframe_crop_expr(adj_knots, max_x)

    vf_parts = [
        f"crop={crop_w}:{crop_h}:x='{x_expr}':y={y_off}",
        "scale=1080:1920:flags=lanczos",
        "setsar=1",
        "eq=contrast=1.06:saturation=1.15:brightness=0.01",
        "unsharp=3:3:0.45:3:3:0.0",
    ]
    if hook_punch:
        # Crisp flash-frame micro-boost on the 1s cold-open hook
        vf_parts.append("vignette=PI/5")

    af = "highpass=f=65,aresample=48000"
    if hook_punch:
        # Clean short fade-out at end of 1.2s teaser so the jump to the main clip hits crisp
        fade_st = max(0.0, dur - 0.08)
        af += f",afade=t=out:st={fade_st:.3f}:d=0.08"

    run_cmd(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{start:.3f}",
            "-i", str(src_path),
            "-t", f"{dur:.3f}",
            "-vf", ",".join(vf_parts),
            "-af", af,
            "-r", str(fps),
            "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            str(out_path),
        ],
        capture=True,
    )


def transcribe_words(media_path: Path, model_name: str = "base.en") -> List[Dict]:
    from faster_whisper import WhisperModel
    pcm = decode_pcm_16k(media_path)
    model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=min(4, os.cpu_count() or 4))
    segs, _ = model.transcribe(
        pcm,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 220},
        language="en",
    )
    words: List[Dict] = []
    for seg in segs:
        if not seg.words:
            continue
        for w in seg.words:
            tok = (w.word or "").strip()
            prob = float(getattr(w, "probability", 1.0) or 1.0)
            dur = float(w.end) - float(w.start)
            # Drop Whisper hallucinations over screams/crowd noise (low confidence or stretched > 2.2s)
            if not tok or prob < 0.38 or dur > 2.2:
                continue
            words.append({
                "word": tok,
                "start": float(w.start),
                "end": min(float(w.end), float(w.start) + 1.0),
                "prob": prob,
            })
    return words


def build_viral_ass(
    ass_path: Path,
    total_duration: float,
    words: List[Dict],
    hook_line1: str,
    hook_line2: str,
    credit: str,
    hook_duration: float = 3.8,
    skip_captions_before: float = 0.0,
) -> None:
    """Build viral 1080x1920 ASS overlay: top Hook Banner + Credit + animated word-by-word captions."""
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: HookTop,Liberation Sans,66,&H00FFFFFF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,1,0,1,8,4,8,55,55,205,1
Style: HookSub,Liberation Sans,72,&H0000EAFF,&H0000EAFF,&H00000000,&HB0000000,-1,0,0,0,100,100,1,0,1,8,4,8,55,55,282,1
Style: Caption,Liberation Sans,82,&H00FFFFFF,&H0000EAFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,8,4,2,65,65,420,1
Style: Credit,Liberation Sans,34,&H26FFFFFF,&H00FFFFFF,&H33000000,&H66000000,-1,0,0,0,100,100,0.5,0,1,3,2,7,48,48,95,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: List[str] = []

    if credit:
        events.append(
            f"Dialogue: 1,{ass_time(0.0)},{ass_time(total_duration)},Credit,,0,0,0,,{escape_ass(credit)}"
        )

    # Top Viral Hook Banner (pop-in at Frame 1, crisp fade-out at hook_duration)
    hd = min(hook_duration, total_duration)
    if hook_line1:
        t1 = escape_ass(hook_line1.upper())
        anim = r"{\fad(80,220)\fscx92\fscy92\t(0,120,\fscx103\fscy103)\t(120,200,\fscx100\fscy100)}"
        events.append(f"Dialogue: 3,{ass_time(0.0)},{ass_time(hd)},HookTop,,0,0,0,,{anim}{t1}")
    if hook_line2:
        t2 = escape_ass(hook_line2.upper())
        anim = r"{\fad(80,220)\fscx92\fscy92\t(0,120,\fscx104\fscy104)\t(120,200,\fscx100\fscy100)}"
        events.append(f"Dialogue: 3,{ass_time(0.0)},{ass_time(hd)},HookSub,,0,0,0,,{anim}{t2}")

    # Filter words after cold-open flash-forward (if desired) and group into 2-3 word punchy beats
    usable_words = [w for w in words if w["start"] >= skip_captions_before]
    chunks: List[List[Dict]] = []
    cur: List[Dict] = []
    cur_chars = 0
    for w in usable_words:
        masked = mask_word(w["word"])
        gap = (w["start"] - cur[-1]["end"]) if cur else 0.0
        too_long = (len(cur) >= 3) or (cur_chars + len(masked) + 1 > 17 and len(cur) >= 2)
        pause_break = gap > 0.36 and len(cur) >= 1
        punct_break = cur and cur[-1]["word"][-1:] in ".!?" and len(cur) >= 2
        if cur and (too_long or pause_break or punct_break):
            chunks.append(cur)
            cur = []
            cur_chars = 0
        cur.append({**w, "display": masked})
        cur_chars += len(masked) + 1
    if cur:
        chunks.append(cur)

    for chunk in chunks:
        for active_idx, active_w in enumerate(chunk):
            ev_start = active_w["start"]
            if active_idx + 1 < len(chunk):
                ev_end = min(ev_start + 1.1, max(active_w["end"], chunk[active_idx + 1]["start"]))
            else:
                ev_end = min(ev_start + 1.1, active_w["end"] + 0.16)
            ev_end = min(total_duration, max(ev_start + 0.06, ev_end))

            parts = []
            for j, w in enumerate(chunk):
                disp = escape_ass(w["display"])
                clean_alpha = re.sub(r"[^A-Z']", "", w["display"])
                if j == active_idx:
                    # Fiery red (#FF3B30 -> &H00303BFF&) for hype words, vibrant yellow (#FFEA00 -> &H0000EAFF&) otherwise
                    col = "&H00303BFF&" if clean_alpha in HYPE_WORDS else "&H0000EAFF&"
                    parts.append(r"{\c" + col + r"\fscx112\fscy112}" + disp + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(disp)
            events.append(
                f"Dialogue: 2,{ass_time(ev_start)},{ass_time(ev_end)},Caption,,0,0,0,,{' '.join(parts)}"
            )

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def assemble_viral_short(
    src_path: Path,
    out_path: Path,
    segments: List[Dict],
    hook_line1: str,
    hook_line2: str,
    credit: str = "Credit: @IShowSpeed",
    whisper_model: str = "base.en",
    fps: int = 30,
) -> Dict:
    """
    Assemble multi-segment viral Short (e.g. 1.2s flash-forward hook + tight story cuts),
    run Whisper on the assembled timeline, burn ASS graphics + retention progress bar,
    and master audio to -14 LUFS.
    """
    work_dir = Path(tempfile.mkdtemp(prefix="viral_short_"))
    try:
        seg_files: List[Path] = []
        cold_open_dur = 0.0

        for idx, seg in enumerate(segments):
            seg_mp4 = work_dir / f"seg_{idx:02d}.mp4"
            render_segment_vertical(
                src_path=src_path,
                start=seg["start"],
                end=seg["end"],
                out_path=seg_mp4,
                crop_knots=seg.get("crop_knots", []),
                zoom=seg.get("zoom", 1.0),
                fps=fps,
                hook_punch=seg.get("hook_punch", False),
            )
            seg_files.append(seg_mp4)
            if idx == 0 and seg.get("hook_punch"):
                cold_open_dur = seg["end"] - seg["start"]

        # Concatenate identically-encoded segments via concat demuxer (fast, zero quality loss)
        concat_mp4 = work_dir / "assembled.mp4"
        if len(seg_files) == 1:
            shutil.copy2(seg_files[0], concat_mp4)
        else:
            list_txt = work_dir / "concat.txt"
            list_txt.write_text(
                "\n".join(f"file '{sf.as_posix()}'" for sf in seg_files) + "\n",
                encoding="utf-8",
            )
            run_cmd(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "concat", "-safe", "0",
                    "-i", str(list_txt),
                    "-c", "copy",
                    str(concat_mp4),
                ],
                capture=True,
            )

        assembled_info = probe_media(concat_mp4)
        total_dur = assembled_info["duration"]

        # Transcribe assembled audio so captions align to the millisecond
        words = transcribe_words(concat_mp4, model_name=whisper_model)
        ass_path = work_dir / "viral.ass"
        build_viral_ass(
            ass_path=ass_path,
            total_duration=total_dur,
            words=words,
            hook_line1=hook_line1,
            hook_line2=hook_line2,
            credit=credit,
            hook_duration=3.8,
            skip_captions_before=max(0.0, cold_open_dur - 0.05),
        )

        # Final master render: ASS captions + Hook banner + subtle yellow retention progress bar + -14 LUFS
        esc_ass = str(ass_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        vf = (
            f"ass='{esc_ass}',"
            f"drawbox=x=0:y=1910:w='iw*t/{total_dur:.3f}':h=10:color=#FFEA00@0.92:t=fill"
        )
        run_cmd(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(concat_mp4),
                "-vf", vf,
                "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
                "-r", str(fps),
                "-c:v", "libx264", "-preset", "fast", "-crf", "19", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                "-movflags", "+faststart",
                str(out_path),
            ],
            capture=True,
        )

        return {
            "output": str(out_path),
            "duration": round(total_dur, 2),
            "size_mb": round(out_path.stat().st_size / (1024 * 1024), 2),
            "word_count": len(words),
            "transcript": " ".join(w["word"] for w in words).strip(),
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def render_ishowspeed_famous_pack(work_dir: Path, out_dir: Path) -> List[Dict]:
    """Render two famous viral-styled IShowSpeed Shorts from his top Twitch clips."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []

    # 1. ICONIC MOMENT #1: Speed gets jump scared by Turkish coffee (241K+ Twitch views)
    coffee_src = work_dir / "turkish_coffee_raw.mp4"
    if not coffee_src.exists():
        run_cmd([
            "yt-dlp", "-f", "1080/720/best", "-o", str(coffee_src),
            "https://www.twitch.tv/ishowspeed/clip/FlaccidRealChoughPRChase-sxx8aLkNwPOo1Jyv",
        ])

    coffee_knots = [
        (0.0, 180.0),   # Speed sitting left-center + host pouring behind him
        (2.1, 240.0),
        (2.8, 360.0),   # Speed launches mid-air over chair + prankster tray visible
        (4.5, 620.0),   # Speed standing shocked center
        (7.0, 620.0),
        (12.2, 460.0),  # Wide reaction: Speed left + prankster center
        (16.0, 660.0),  # Both side-by-side showing empty teapot
        (21.2, 660.0),
        (22.4, 430.0),  # Close-up on Speed: "Oh my god, my heart dropped!"
        (27.8, 460.0),
    ]
    coffee_segments = [
        # 1.15s flash-forward cold-open hook: Speed literally recoiling & launching over the chair!
        {"start": 2.55, "end": 3.70, "crop_knots": [(2.55, 320.0), (3.70, 380.0)], "zoom": 1.05, "hook_punch": True},
        # Setup + full jumpscare + immediate shocked freeze
        {"start": 0.00, "end": 7.10, "crop_knots": coffee_knots, "zoom": 1.0},
        # Jump-cut dead walking gap -> prank reveal ("Turkish joke!") + Speed's legendary reaction
        {"start": 13.40, "end": 27.60, "crop_knots": coffee_knots, "zoom": 1.03},
    ]
    print("[1/2] Rendering viral Short #1: IShowSpeed Turkish Coffee Jumpscare...")
    r1 = assemble_viral_short(
        src_path=coffee_src,
        out_path=out_dir / "ishowspeed_turkish_coffee_viral.mp4",
        segments=coffee_segments,
        hook_line1="SPEED THOUGHT IT WAS OVER",
        hook_line2="TURKISH COFFEE PRANK",
        credit="Credit: @IShowSpeed",
    )
    r1["title"] = "Speed Gets Jump Scared By Turkish Coffee"
    r1["source_clip"] = "https://www.twitch.tv/ishowspeed/clip/FlaccidRealChoughPRChase-sxx8aLkNwPOo1Jyv"
    r1["suggested_short_title"] = "IShowSpeed really thought he was cooked 💀 #ishowspeed #shorts #twitch"
    results.append(r1)
    print(f"      Saved {r1['output']} ({r1['duration']}s, {r1['size_mb']} MB)")

    # 2. ICONIC MOMENT #2: Speed gets lit on fire (114K+ Twitch views)
    fire_src = work_dir / "lit_on_fire_raw.mp4"
    if not fire_src.exists():
        run_cmd([
            "yt-dlp", "-f", "1080/720/best", "-o", str(fire_src),
            "https://www.twitch.tv/ishowspeed/clip/SoftLightSnakeVoteNay-TA_pDmJ2uGMOwIbS",
        ])

    fire_knots = [(0.0, 656.0), (45.0, 656.0)]  # Dead center on Speed in the fire stunt suit
    fire_segments = [
        # 1.2s flash-forward cold-open hook: Speed completely engulfed in flames screaming!
        {"start": 15.00, "end": 16.20, "crop_knots": fire_knots, "zoom": 1.08, "hook_punch": True},
        # Famous last words: "I'm not gonna get on fire. Simple as that."
        {"start": 0.15, "end": 5.50, "crop_knots": fire_knots, "zoom": 1.04},
        # Instant jump-cut to ignition + full fireball scream climax!
        {"start": 10.60, "end": 26.80, "crop_knots": fire_knots, "zoom": 1.08},
    ]
    print("[2/2] Rendering viral Short #2: IShowSpeed Lit On Fire...")
    r2 = assemble_viral_short(
        src_path=fire_src,
        out_path=out_dir / "ishowspeed_lit_on_fire_viral.mp4",
        segments=fire_segments,
        hook_line1="HE REALLY SAID",
        hook_line2='"I\'M NOT GONNA GET ON FIRE"',
        credit="Credit: @IShowSpeed",
    )
    r2["title"] = "IShowSpeed Gets Lit On Fire (Famous Last Words)"
    r2["source_clip"] = "https://www.twitch.tv/ishowspeed/clip/SoftLightSnakeVoteNay-TA_pDmJ2uGMOwIbS"
    r2["suggested_short_title"] = "IShowSpeed famous last words 💀🔥 #ishowspeed #shorts #viral"
    results.append(r2)
    print(f"      Saved {r2['output']} ({r2['duration']}s, {r2['size_mb']} MB)")

    manifest_path = out_dir / "viral_manifest.json"
    manifest_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Render viral-styled 9:16 Shorts from stream clips.")
    parser.add_argument("--preset", choices=["ishowspeed-famous"], default=None, help="Run built-in famous IShowSpeed viral pack.")
    parser.add_argument("--input", default=None, help="Local video or Twitch clip URL for custom viral styling.")
    parser.add_argument("--output", "-o", default="clips/viral_short.mp4", help="Output path (file for --input, dir for --preset).")
    parser.add_argument("--hook-top", default="WAIT FOR THE ENDING", help="Top hook banner line 1 (first 3.8s).")
    parser.add_argument("--hook-sub", default="NO WAY THIS HAPPENED", help="Top hook banner line 2 (yellow accent).")
    parser.add_argument("--credit", default="Credit: @IShowSpeed", help="Credit watermark text.")
    parser.add_argument("--hook-at", type=float, default=None, help="Optional timestamp (sec) for 1.2s flash-forward cold open.")
    args = parser.parse_args()

    if args.preset == "ishowspeed-famous":
        work_dir = Path(__file__).resolve().parent / "viral_work"
        work_dir.mkdir(parents=True, exist_ok=True)
        out_dir = Path(args.output).resolve()
        if out_dir.suffix.lower() == ".mp4":
            out_dir = out_dir.parent
        render_ishowspeed_famous_pack(work_dir, out_dir)
        return 0

    if not args.input:
        parser.error("Specify either --preset ishowspeed-famous or --input <file_or_url>.")

    work_dir = Path(tempfile.mkdtemp(prefix="viral_custom_"))
    try:
        if args.input.startswith("http://") or args.input.startswith("https://"):
            src = work_dir / "source.mp4"
            run_cmd(["yt-dlp", "-f", "1080/720/best", "-o", str(src), args.input])
        else:
            src = Path(args.input).resolve()

        info = probe_media(src)
        dur = info["duration"]
        segments = []
        if args.hook_at is not None and 0.0 <= args.hook_at < dur - 1.2:
            segments.append({"start": args.hook_at, "end": args.hook_at + 1.2, "zoom": 1.06, "hook_punch": True})
        segments.append({"start": 0.0, "end": min(dur, 45.0), "zoom": 1.02})

        res = assemble_viral_short(
            src_path=src,
            out_path=Path(args.output).resolve(),
            segments=segments,
            hook_line1=args.hook_top,
            hook_line2=args.hook_sub,
            credit=args.credit,
        )
        print(json.dumps(res, indent=2))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
