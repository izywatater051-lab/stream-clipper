#!/usr/bin/env python3
"""
stream-clipper: Automated vertical highlight clipper for livestreams and VODs.

Supports both local video files (e.g. vod.mp4) and YouTube Live/VOD URLs.
Automatically detects top high-energy highlight moments, crops to 9:16 vertical
format (smart face-tracking full-frame crop, gaming split-screen with facecam,
or blurred background), burns animated word-highlighted Shorts captions via
faster-whisper, adds a credit watermark, and normalizes audio to -14 LUFS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
from scipy.ndimage import gaussian_filter1d, median_filter

# Excitement / viral cue words for optional transcript boost
EXCITEMENT_WORDS = {
    "bro", "bruh", "yo", "what", "wait", "no", "way", "omg", "god", "crazy",
    "insane", "hell", "damn", "wtf", "stop", "look", "run", "fast", "backflip",
    "flip", "ronaldo", "siu", "sui", "bark", "scream", "laugh", "singapore",
    "durian", "eat", "spicy", "police", "security", "fan", "fans", "chat",
    "chill", "relax", "ayo", "hold", "woah", "whoa", "nah", "fire", "lit",
    "dead", "cooked", "real", "fake", "jump", "fall", "careful", "watch",
}


@dataclass
class Highlight:
    index: int
    start: float
    end: float
    duration: float
    score: float
    peak_time: float
    preview_text: str = ""
    source_url_at_time: str = ""
    output_path: str = ""


def is_url(value: str) -> bool:
    return value.startswith("http://") or value.startswith("https://")


def fmt_hms(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_timestamp(ts: str) -> float:
    ts = ts.strip()
    if re.fullmatch(r"\d+(\.\d+)?", ts):
        return float(ts)
    parts = [float(p) for p in ts.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError(f"Invalid timestamp: {ts}")


def run_cmd(cmd: List[str], capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    if capture:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    else:
        res = subprocess.run(cmd)
    if check and res.returncode != 0:
        err = res.stderr[-1500:] if capture and res.stderr else ""
        raise RuntimeError(f"Command failed (exit {res.returncode}): {' '.join(cmd)}\n{err}")
    return res


def detect_js_runtime_args() -> List[str]:
    if shutil.which("deno"):
        return ["--js-runtimes", "deno"]
    if shutil.which("node"):
        return ["--js-runtimes", "node"]
    return []


def probe_video(path: str) -> dict:
    res = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=width,height,r_frame_rate,codec_type",
            "-of", "json", path,
        ],
        capture=True,
    )
    data = json.loads(res.stdout)
    duration = float(data.get("format", {}).get("duration", 0.0))
    width, height, fps = 1920, 1080, 30.0
    for st in data.get("streams", []):
        if st.get("codec_type") == "video":
            width = int(st.get("width", 1920))
            height = int(st.get("height", 1080))
            rate = st.get("r_frame_rate", "30/1")
            if "/" in rate:
                num, den = rate.split("/", 1)
                fps = float(num) / max(1.0, float(den))
            else:
                fps = float(rate)
            break
    return {"duration": duration, "width": width, "height": height, "fps": fps}


def detect_platform(url: str) -> str:
    low = url.lower()
    if "twitch.tv" in low:
        return "twitch"
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    return "other"


def format_source_timestamp_url(source_url: Optional[str], start_sec: float) -> str:
    if not source_url:
        return ""
    base = source_url.split("?")[0]
    t = max(0, int(start_sec))
    platform = detect_platform(source_url)
    if platform == "twitch":
        if "/videos/" in base:
            h = t // 3600
            m = (t % 3600) // 60
            s = t % 60
            return f"{base}?t={h:02d}h{m:02d}m{s:02d}s"
        return base
    if platform == "youtube":
        return f"{base}?t={t}"
    return base


def resolve_input_url(url: str) -> str:
    """Resolve a Twitch channel URL (e.g. twitch.tv/channel or /videos) to its latest archived VOD."""
    platform = detect_platform(url)
    if platform != "twitch":
        return url
    clean = url.split("?")[0].rstrip("/")
    # Already a specific VOD or Clip URL
    if "/videos/" in clean or "/clip/" in clean or "clips.twitch.tv" in clean.lower():
        return url
    # Channel page or /videos listing -> pick the most recent archived VOD
    m = re.match(r"^https?://(?:www\.|m\.)?twitch\.tv/([^/]+)(?:/videos)?$", clean, re.IGNORECASE)
    if not m:
        return url
    channel = m.group(1)
    archive_url = f"https://www.twitch.tv/{channel}/videos?filter=archives"
    print(f"[0/5] Resolving latest Twitch VOD for channel @{channel}...")
    res = run_cmd(
        ["yt-dlp", "--flat-playlist", "--playlist-end", "1", "--print", "%(url)s", archive_url],
        capture=True,
    )
    resolved = res.stdout.strip().splitlines()
    if not resolved or not is_url(resolved[0].strip()):
        raise RuntimeError(f"Could not find any archived VODs for Twitch channel @{channel}.")
    vod_url = resolved[0].strip()
    print(f"      Latest VOD: {vod_url}")
    return vod_url


def fetch_remote_metadata(url: str, cache_dir: Path) -> dict:
    meta_path = cache_dir / "metadata.json"
    if meta_path.exists():
        return json.loads(meta_path.read_text(encoding="utf-8"))
    platform = detect_platform(url).capitalize()
    print(f"[1/5] Fetching {platform} metadata...")
    extra = detect_js_runtime_args() if platform == "Youtube" else []
    cmd = ["yt-dlp", *extra, "--skip-download", "--dump-json", "--no-playlist", url]
    res = run_cmd(cmd, capture=True)
    meta = json.loads(res.stdout)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta


def download_remote_analysis_assets(url: str, cache_dir: Path) -> Tuple[Path, Optional[Path]]:
    """Download low-bitrate audio and optional English auto-captions for fast highlight scanning."""
    platform = detect_platform(url)
    audio_candidates = list(cache_dir.glob("analysis_audio.*"))
    audio_path = audio_candidates[0] if audio_candidates else None

    if audio_path is None:
        print(f"[2/5] Downloading audio track ({platform}) for full-VOD highlight scan...")
        out_tmpl = str(cache_dir / "analysis_audio.%(ext)s")
        if platform == "twitch":
            fmt = "Audio_Only/worstaudio/worst"
            extra = ["--concurrent-fragments", "8"]
        else:
            fmt = "249/139/250/worstaudio[ext=webm]/worstaudio[ext=m4a]/worstaudio"
            extra = detect_js_runtime_args()
        cmd = [
            "yt-dlp", *extra,
            "-f", fmt,
            "-o", out_tmpl,
            "--no-playlist",
            url,
        ]
        run_cmd(cmd)
        audio_candidates = list(cache_dir.glob("analysis_audio.*"))
        if not audio_candidates:
            raise RuntimeError("Failed to download audio track for analysis.")
        audio_path = audio_candidates[0]
    else:
        print(f"[2/5] Using cached analysis audio: {audio_path.name}")

    sub_path = None
    if platform == "youtube":
        sub_candidates = list(cache_dir.glob("analysis_subs*.json3"))
        sub_path = sub_candidates[0] if sub_candidates else None
        if sub_path is None:
            print("      Fetching English auto-captions (if available)...")
            sub_tmpl = str(cache_dir / "analysis_subs.%(ext)s")
            cmd = [
                "yt-dlp", *detect_js_runtime_args(),
                "--skip-download",
                "--write-auto-subs",
                "--write-subs",
                "--sub-langs", "en.*,en",
                "--sub-format", "json3",
                "-o", sub_tmpl,
                "--no-playlist",
                url,
            ]
            try:
                run_cmd(cmd, capture=True, check=False)
            except Exception:
                pass
            sub_candidates = list(cache_dir.glob("analysis_subs*.json3"))
            sub_path = sub_candidates[0] if sub_candidates else None
    return audio_path, sub_path


def parse_json3_captions(sub_path: Optional[Path]) -> List[Tuple[float, str]]:
    """Return list of (timestamp_sec, word_or_text) from YouTube json3 captions."""
    if not sub_path or not sub_path.exists():
        return []
    try:
        data = json.loads(sub_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    items: List[Tuple[float, str]] = []
    for ev in data.get("events", []):
        t_ms = ev.get("tStartMs")
        segs = ev.get("segs")
        if t_ms is None or not segs:
            continue
        for seg in segs:
            text = (seg.get("utf8") or "").strip()
            if not text or text == "\n":
                continue
            off_ms = seg.get("tOffsetMs", 0)
            t_sec = (t_ms + off_ms) / 1000.0
            items.append((t_sec, text))
    return items


def extract_pcm_16k_mono(media_path: Path) -> np.ndarray:
    """Decode audio from any video/audio file to 16kHz mono float32 numpy array."""
    cmd = [
        "ffmpeg", "-v", "error",
        "-i", str(media_path),
        "-vn", "-ac", "1", "-ar", "16000",
        "-f", "f32le", "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg audio decode failed: {proc.stderr.decode(errors='ignore')[-500:]}")
    return np.frombuffer(proc.stdout, dtype=np.float32)


def robust_zscore(arr: np.ndarray) -> np.ndarray:
    med = np.median(arr)
    mad = np.median(np.abs(arr - med)) + 1e-6
    z = (arr - med) / (1.4826 * mad)
    return np.clip(z, -2.0, 6.0)


def detect_highlights(
    audio_path: Path,
    total_duration: float,
    num_clips: int,
    clip_duration: int,
    sub_path: Optional[Path] = None,
    min_gap: Optional[float] = None,
    source_url: Optional[str] = None,
) -> List[Highlight]:
    print("[3/5] Analyzing audio energy & speech dynamics to find top highlights...")
    pcm = extract_pcm_16k_mono(audio_path)
    sr = 16000
    n_sec = int(len(pcm) // sr)
    if n_sec < clip_duration + 2:
        raise RuntimeError(f"Video duration ({n_sec}s) is shorter than requested clip duration ({clip_duration}s).")

    # Compute 100ms sub-frames (10 per second)
    sub_size = sr // 10  # 1600 samples
    n_sub = n_sec * 10
    frames = pcm[: n_sub * sub_size].reshape(n_sec, 10, sub_size)
    sub_rms = np.sqrt(np.mean(frames ** 2, axis=2) + 1e-10)  # (n_sec, 10)
    sub_db = 20.0 * np.log10(sub_rms + 1e-7)

    # Per-second features
    rms_sec = np.mean(sub_db, axis=1)
    peak_sec = np.max(sub_db, axis=1)
    dyn_sec = np.std(sub_db, axis=1)  # dynamic variation separates live speech/shouting from flat music/wind

    # Local rolling median (61s) to detect genuine energy spikes above ambient level
    local_med = median_filter(rms_sec, size=min(61, max(5, (n_sec // 4) | 1)))
    burst_sec = np.maximum(0.0, peak_sec - local_med)

    z_rms = robust_zscore(rms_sec)
    z_burst = robust_zscore(burst_sec)
    z_dyn = robust_zscore(dyn_sec)

    # Active audio mask (suppresses muted/dead-air sections)
    silence_thresh = np.percentile(rms_sec, 15)
    active_mask = (rms_sec > silence_thresh + 2.0).astype(np.float32)

    # Caption features (speech density & excitement cues)
    cap_items = parse_json3_captions(sub_path)
    word_counts = np.zeros(n_sec, dtype=np.float32)
    excite_counts = np.zeros(n_sec, dtype=np.float32)
    sec_texts: List[List[str]] = [[] for _ in range(n_sec)]

    if cap_items:
        for t_sec, txt in cap_items:
            idx = int(t_sec)
            if 0 <= idx < n_sec:
                sec_texts[idx].append(txt)
                tokens = re.findall(r"[a-zA-Z']+", txt.lower())
                word_counts[idx] += len(tokens)
                for tok in tokens:
                    if tok in EXCITEMENT_WORDS:
                        excite_counts[idx] += 1.0

    # Per-second composite excitement score
    per_sec_score = (
        0.38 * z_rms
        + 0.34 * z_burst
        + 0.18 * z_dyn
        + 0.10 * active_mask
    )

    if cap_items:
        z_words = robust_zscore(gaussian_filter1d(word_counts, sigma=2.0))
        z_excite = robust_zscore(gaussian_filter1d(excite_counts, sigma=2.0))
        # Reward lively speech + hype reactions, penalize totally silent/music-only stretches
        speech_active = (gaussian_filter1d(word_counts, sigma=5.0) > 0.35).astype(np.float32)
        per_sec_score = (
            0.72 * per_sec_score
            + 0.16 * z_words
            + 0.12 * z_excite
            + 0.35 * speech_active
        )

    # Sliding window score over `clip_duration` seconds
    # Combine sustained energy (mean) + peak climax (90th percentile / max burst)
    kernel = np.ones(clip_duration, dtype=np.float32) / clip_duration
    win_mean = np.convolve(per_sec_score, kernel, mode="valid")  # length = n_sec - clip_duration + 1

    # Also reward having a strong climax peak in the first 70% of the window (hook + payoff)
    n_win = len(win_mean)
    win_peak = np.zeros(n_win, dtype=np.float32)
    win_active_ratio = np.convolve(active_mask, kernel, mode="valid")
    hook_end_offset = max(5, int(clip_duration * 0.72))
    for i in range(n_win):
        seg = per_sec_score[i : i + hook_end_offset]
        win_peak[i] = float(np.percentile(seg, 90))

    win_score = 0.60 * win_mean + 0.40 * win_peak
    # Penalize windows with too much silence (<65% active audio)
    win_score = np.where(win_active_ratio < 0.65, win_score - 3.0, win_score)

    # Skip stream intro/outro on long VODs (> 15 min)
    edge_skip = 180 if n_sec > 900 else min(10, n_sec // 10)
    if n_win > edge_skip * 2 + clip_duration:
        win_score[:edge_skip] = -999.0
        win_score[-edge_skip:] = -999.0

    # Determine minimum spacing between clips so highlights cover the full stream
    if min_gap is None:
        if n_sec > 3600:
            min_gap = max(clip_duration * 2, min(900, n_sec / (num_clips * 1.8)))
        else:
            min_gap = max(clip_duration * 1.2, n_sec / (num_clips * 2.2))

    # Greedy peak selection with non-maximum suppression
    order = np.argsort(win_score)[::-1]
    selected_starts: List[int] = []
    for idx in order:
        if win_score[idx] <= -100:
            break
        if all(abs(idx - s) >= min_gap for s in selected_starts):
            selected_starts.append(int(idx))
            if len(selected_starts) >= num_clips:
                break

    # Fallback if min_gap was too strict
    if len(selected_starts) < num_clips:
        for idx in order:
            if win_score[idx] <= -100:
                break
            if all(abs(idx - s) >= clip_duration for s in selected_starts):
                selected_starts.append(int(idx))
                if len(selected_starts) >= num_clips:
                    break

    # Sort selected highlights by score descending (best clip first)
    selected_starts.sort(key=lambda s: float(win_score[s]), reverse=True)

    highlights: List[Highlight] = []
    for rank, raw_start in enumerate(selected_starts, start=1):
        # Find climax second inside this window
        sub_scores = per_sec_score[raw_start : raw_start + clip_duration]
        peak_offset = int(np.argmax(sub_scores))
        peak_time = float(raw_start + peak_offset)

        # Beat alignment: aim for the main climax to land ~6-14s in (fast hook + setup)
        desired_start = raw_start
        if peak_offset > 16:
            desired_start = int(max(edge_skip, min(n_sec - clip_duration - 1, peak_time - 10)))
        elif peak_offset < 3:
            desired_start = int(max(edge_skip, peak_time - 5))

        # Snap start to nearest caption phrase boundary within +/-2.0s if captions exist
        final_start = float(desired_start)
        if cap_items:
            best_cap = None
            best_dist = 2.2
            for t_sec, txt in cap_items:
                dist = abs(t_sec - desired_start)
                if dist < best_dist and len(txt.strip()) >= 2:
                    best_dist = dist
                    best_cap = t_sec
            if best_cap is not None:
                final_start = max(0.0, min(total_duration - clip_duration - 1.0, best_cap - 0.2))

        final_end = min(total_duration, final_start + clip_duration)
        final_start = max(0.0, final_end - clip_duration)

        # Build transcript snippet preview
        s_i = int(final_start)
        e_i = min(n_sec, int(math.ceil(final_end)))
        words_preview = " ".join(" ".join(sec_texts[k]) for k in range(s_i, e_i)).strip()
        words_preview = re.sub(r"\s+", " ", words_preview)
        if len(words_preview) > 160:
            words_preview = words_preview[:157] + "..."

        ts_link = format_source_timestamp_url(source_url, final_start)

        highlights.append(
            Highlight(
                index=rank,
                start=round(final_start, 2),
                end=round(final_end, 2),
                duration=float(clip_duration),
                score=round(float(win_score[raw_start]), 3),
                peak_time=round(peak_time, 1),
                preview_text=words_preview,
                source_url_at_time=ts_link,
            )
        )

    return highlights


def download_remote_clip_segment(
    url: str,
    start: float,
    duration: float,
    dest_path: Path,
    total_duration: float = 0.0,
) -> Path:
    """Download a 1080p clip section (Twitch VOD/Clip, YouTube VOD, etc.) with padding, then trim cleanly."""
    platform = detect_platform(url)
    full_clip_mode = (total_duration > 0.0) and (start <= 0.5) and (duration >= total_duration - 1.5)

    pad_pre = 0.0 if full_clip_mode else min(2.0, start)
    pad_post = 0.0 if full_clip_mode else 2.5
    dl_start = max(0.0, start - pad_pre)
    dl_end = start + duration + pad_post

    raw_base = dest_path.with_suffix("")
    raw_tmpl = str(raw_base) + "_raw.%(ext)s"

    if platform == "twitch":
        fmt = "1080/720/best[height<=1080]/bestvideo[height<=1080]+bestaudio/best"
        extra = ["--concurrent-fragments", "8"]
    else:
        fmt = "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[ext=m4a]/bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best"
        extra = detect_js_runtime_args()

    cmd = [
        "yt-dlp", *extra,
        "-f", fmt,
        "--merge-output-format", "mp4",
        "-o", raw_tmpl,
        "--no-playlist",
    ]
    if not full_clip_mode:
        section_spec = f"*{dl_start:.2f}-{dl_end:.2f}"
        cmd.extend(["--download-sections", section_spec, "--force-keyframes-at-cuts"])
    cmd.append(url)
    run_cmd(cmd, capture=True)

    raw_files = sorted(dest_path.parent.glob(f"{raw_base.name}_raw.*"))
    if not raw_files:
        raise RuntimeError(f"yt-dlp failed to download clip from {url}")
    raw_file = raw_files[0]

    # Trim accurately to exact duration, accounting for pad_pre
    info = probe_video(str(raw_file))
    actual_dur = info["duration"]
    if full_clip_mode:
        trim_ss = 0.0
        trim_dur = min(duration, actual_dur)
    else:
        trim_ss = pad_pre if actual_dur >= duration + pad_pre - 0.5 else max(0.0, actual_dur - duration)
        trim_dur = min(duration, max(1.0, actual_dur - trim_ss))

    run_cmd(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{trim_ss:.3f}",
            "-i", str(raw_file),
            "-t", f"{trim_dur:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            str(dest_path),
        ],
        capture=True,
    )
    raw_file.unlink(missing_ok=True)
    return dest_path


def extract_local_clip_segment(src_path: Path, start: float, duration: float, dest_path: Path) -> Path:
    run_cmd(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{start:.3f}",
            "-i", str(src_path),
            "-t", f"{duration:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            str(dest_path),
        ],
        capture=True,
    )
    return dest_path


def compute_smart_crop_expression(clip_path: Path, src_w: int, src_h: int, duration: float) -> Tuple[int, int, str]:
    """
    Track the primary speaker/face horizontally across the clip using OpenCV Haar cascades
    and build a smooth piecewise-linear ffmpeg crop X expression for 9:16 vertical framing.
    """
    import cv2

    crop_h = src_h
    crop_w = int(round(src_h * 9 / 16))
    crop_w = crop_w - (crop_w % 2)
    crop_w = min(crop_w, src_w)
    max_x = max(0, src_w - crop_w)
    default_x = max_x / 2.0

    if max_x <= 4:
        return crop_w, crop_h, str(int(default_x))

    has_haar = hasattr(cv2, "CascadeClassifier") and hasattr(cv2, "data")
    frontal = None
    profile = None
    if has_haar:
        cascade_dir = cv2.data.haarcascades
        frontal = cv2.CascadeClassifier(os.path.join(cascade_dir, "haarcascade_frontalface_default.xml"))
        profile = cv2.CascadeClassifier(os.path.join(cascade_dir, "haarcascade_profileface.xml"))

    cap = cv2.VideoCapture(str(clip_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or (duration * fps))

    step_sec = 0.5
    times = np.arange(0.0, duration + 0.01, step_sec)
    raw_cx = np.full(len(times), np.nan, dtype=np.float64)

    # Downscale width for super-fast tracking
    scale = 480.0 / src_w
    prev_gray = None

    for i, t in enumerate(times):
        f_idx = min(total_frames - 1, max(0, int(round(t * fps))))
        cap.set(cv2.CAP_PROP_POS_FRAMES, f_idx)
        ok, frame = cap.read()
        if not ok or frame is None:
            continue
        small = cv2.resize(frame, (0, 0), fx=scale, fy=scale)
        h_s, w_s = small.shape[:2]
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        if has_haar and frontal is not None and not frontal.empty():
            eq = cv2.equalizeHist(gray)
            faces = frontal.detectMultiScale(eq, scaleFactor=1.15, minNeighbors=5, minSize=(24, 24))
            if len(faces) == 0 and profile is not None and not profile.empty():
                faces = profile.detectMultiScale(eq, scaleFactor=1.15, minNeighbors=5, minSize=(24, 24))
            if len(faces) > 0:
                best_cx = None
                best_weight = -1.0
                for (fx, fy, fw, fh) in faces:
                    area = fw * fh
                    cx_small = fx + fw * 0.5
                    center_bias = 1.0 - 0.25 * abs((cx_small / w_s) - 0.5)
                    w = area * center_bias
                    if w > best_weight:
                        best_weight = w
                        best_cx = cx_small / scale
                if best_cx is not None:
                    raw_cx[i] = best_cx
                    prev_gray = gray
                    continue

        # OpenCV 5+ / non-frontal fallback: upper-frame skin-tone + motion salience tracker
        ycrcb = cv2.cvtColor(small[: int(h_s * 0.72), :], cv2.COLOR_BGR2YCrCb)
        skin_mask = cv2.inRange(ycrcb, (40, 133, 77), (245, 173, 127)).astype(np.float32) / 255.0
        col_score = np.sum(skin_mask, axis=0)

        if prev_gray is not None and prev_gray.shape == gray.shape:
            diff = cv2.absdiff(gray[: int(h_s * 0.72), :], prev_gray[: int(h_s * 0.72), :]).astype(np.float32)
            diff = np.where(diff > 18.0, diff / 255.0, 0.0)
            col_score = col_score + 0.8 * np.sum(diff, axis=0)

        prev_gray = gray
        if np.max(col_score) > 3.0:
            # Soft center prior so edge distractions don't pull the camera off-subject
            xs = np.linspace(-1.0, 1.0, w_s)
            prior = np.exp(-0.65 * (xs ** 2))
            weighted = col_score * prior
            total_w = float(np.sum(weighted))
            if total_w > 1e-3:
                cx_small = float(np.sum(np.arange(w_s) * weighted) / total_w)
                raw_cx[i] = cx_small / scale

    cap.release()

    # Fill missing samples: hold last known face briefly, then ease gently toward center
    target_x = np.full(len(times), default_x, dtype=np.float64)
    last_x = default_x
    miss_count = 0
    for i in range(len(times)):
        if not np.isnan(raw_cx[i]):
            x = np.clip(raw_cx[i] - crop_w / 2.0, 0.0, float(max_x))
            target_x[i] = x
            last_x = x
            miss_count = 0
        else:
            miss_count += 1
            if miss_count <= 4:
                target_x[i] = last_x
            else:
                # Ease gradually back to center
                alpha = min(1.0, (miss_count - 4) * 0.12)
                target_x[i] = last_x * (1.0 - alpha) + default_x * alpha

    # Smooth strongly to eliminate any jitter (gimbal-like glide)
    if len(target_x) >= 5:
        smooth_x = median_filter(target_x, size=3)
        smooth_x = gaussian_filter1d(smooth_x, sigma=2.2)
    else:
        smooth_x = target_x

    # Clamp max pan speed (px per step)
    max_delta = 70.0  # 140 px/sec max pan speed
    clamped = np.copy(smooth_x)
    for i in range(1, len(clamped)):
        diff = clamped[i] - clamped[i - 1]
        if abs(diff) > max_delta:
            clamped[i] = clamped[i - 1] + math.copysign(max_delta, diff)
        clamped[i] = np.clip(clamped[i], 0.0, float(max_x))

    # Subsample to 1.0s knots for a clean, compact ffmpeg piecewise-linear expression
    knot_step = 2  # every 2 * 0.5s = 1.0s
    knot_t = times[::knot_step]
    knot_x = clamped[::knot_step]
    if knot_t[-1] < times[-1]:
        knot_t = np.append(knot_t, times[-1])
        knot_x = np.append(knot_x, clamped[-1])

    # Build a balanced binary tree of if(lt(t, split_t), left, right) so FFmpeg eval depth is O(log N)
    segments = []
    for i in range(len(knot_t) - 1):
        t0, t1 = float(knot_t[i]), float(knot_t[i + 1])
        x0, x1 = float(knot_x[i]), float(knot_x[i + 1])
        dt = max(0.001, t1 - t0)
        slope = (x1 - x0) / dt
        seg_expr = f"{x0:.1f}+{slope:.2f}*(t-{t0:.2f})" if abs(slope) >= 0.05 else f"{x0:.1f}"
        segments.append((t1, seg_expr))
    segments.append((float("inf"), f"{float(knot_x[-1]):.1f}"))

    def build_tree(lo: int, hi: int) -> str:
        if lo == hi:
            return segments[lo][1]
        mid = (lo + hi) // 2
        split_t = segments[mid][0]
        return f"if(lt(t,{split_t:.2f}),{build_tree(lo, mid)},{build_tree(mid + 1, hi)})"

    expr = build_tree(0, len(segments) - 1)

    return crop_w, crop_h, expr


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


def transcribe_words(clip_path: Path, model_obj) -> List[dict]:
    """Return list of {word, start, end} using faster-whisper on ffmpeg-decoded 16kHz PCM."""
    audio_np = extract_pcm_16k_mono(clip_path)
    segments, _ = model_obj.transcribe(
        audio_np,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
        language="en",
    )
    words: List[dict] = []
    for seg in segments:
        if not seg.words:
            continue
        for w in seg.words:
            tok = (w.word or "").strip()
            if not tok:
                continue
            words.append({"word": tok, "start": float(w.start), "end": float(w.end)})
    return words


def build_ass_subtitles(
    ass_path: Path,
    duration: float,
    words: List[dict],
    credit: Optional[str] = None,
    enable_captions: bool = True,
) -> None:
    """
    Create a 1080x1920 ASS subtitle file with:
      - Viral Shorts-style bold uppercase word-highlighted captions (yellow active word pop)
      - Optional crisp credit watermark in the safe top-left zone
    """
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,Liberation Sans,76,&H00FFFFFF,&H0000EAFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,7,3,2,70,70,410,1
Style: Credit,Liberation Sans,34,&H26FFFFFF,&H00FFFFFF,&H33000000,&H66000000,-1,0,0,0,100,100,0.5,0,1,3,2,7,48,48,110,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: List[str] = []

    # Persistent credit watermark in safe top-left area
    if credit:
        safe_credit = escape_ass(credit.strip())
        events.append(
            f"Dialogue: 1,{ass_time(0.0)},{ass_time(duration)},Credit,,0,0,0,,{safe_credit}"
        )

    if enable_captions and words:
        # Group words into punchy 2-4 word Shorts chunks
        chunks: List[List[dict]] = []
        cur: List[dict] = []
        cur_chars = 0
        for w in words:
            w_text = w["word"].upper()
            gap = (w["start"] - cur[-1]["end"]) if cur else 0.0
            too_long = (len(cur) >= 4) or (cur_chars + len(w_text) + 1 > 20 and len(cur) >= 2)
            pause_break = gap > 0.42 and len(cur) >= 1
            punct_break = cur and cur[-1]["word"][-1:] in ".!?" and len(cur) >= 2
            if cur and (too_long or pause_break or punct_break):
                chunks.append(cur)
                cur = []
                cur_chars = 0
            cur.append(w)
            cur_chars += len(w_text) + 1
        if cur:
            chunks.append(cur)

        # Render each word in each chunk with active yellow highlight + subtle pop
        for chunk in chunks:
            for active_idx, active_w in enumerate(chunk):
                ev_start = active_w["start"]
                if active_idx + 1 < len(chunk):
                    ev_end = max(active_w["end"], chunk[active_idx + 1]["start"])
                else:
                    ev_end = active_w["end"] + 0.14
                ev_end = min(duration, max(ev_start + 0.06, ev_end))

                parts = []
                for j, w in enumerate(chunk):
                    txt = escape_ass(w["word"].upper())
                    if j == active_idx:
                        # Highlight active word in vibrant yellow (#FFEA00 -> &H0000EAFF&) with slight scale pop
                        parts.append(r"{\c&H0000EAFF&\fscx108\fscy108}" + txt + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                    else:
                        parts.append(txt)
                line_text = " ".join(parts)
                events.append(
                    f"Dialogue: 2,{ass_time(ev_start)},{ass_time(ev_end)},Caption,,0,0,0,,{line_text}"
                )

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def build_layout_filter(
    layout: str,
    facecam: str,
    src_w: int,
    src_h: int,
    clip_path: Path,
    duration: float,
    smart_crop: bool,
) -> str:
    """Return ffmpeg filter_complex string producing labeled [vout] at 1080x1920."""
    layout = layout.lower()
    if layout in ("crop", "full"):
        if smart_crop:
            cw, ch, x_expr = compute_smart_crop_expression(clip_path, src_w, src_h, duration)
            crop_str = f"crop={cw}:{ch}:x='{x_expr}':y=0"
        else:
            cw = int(round(src_h * 9 / 16))
            cw -= cw % 2
            crop_str = f"crop={cw}:{src_h}:(iw-{cw})/2:0"
        return (
            f"[0:v]{crop_str},"
            f"scale=1080:1920:flags=lanczos,"
            f"unsharp=3:3:0.35:3:3:0.0[vout]"
        )

    if layout == "split":
        # Top 40% (1080x768) = facecam corner; Bottom 60% (1080x1152) = gameplay center
        cam_w = int(round(src_w * 0.28))
        cam_h = int(round(src_h * 0.34))
        cam_w -= cam_w % 2
        cam_h -= cam_h % 2

        pos_map = {
            "top-left": (0, 0),
            "top-right": (src_w - cam_w, 0),
            "bottom-left": (0, src_h - cam_h),
            "bottom-right": (src_w - cam_w, src_h - cam_h),
        }
        cx, cy = pos_map.get(facecam, (0, 0))

        # Gameplay aspect ratio for 1080x1152 is 15:16
        game_w = int(round(src_h * (1080 / 1152)))
        game_w = min(src_w, game_w - (game_w % 2))
        game_x = (src_w - game_w) // 2

        return (
            f"[0:v]split=2[vcam][vgame];"
            f"[vcam]crop={cam_w}:{cam_h}:{cx}:{cy},"
            f"scale=1080:768:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop=1080:768[top];"
            f"[vgame]crop={game_w}:{src_h}:{game_x}:0,"
            f"scale=1080:1152:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop=1080:1152[bot];"
            f"[top][bot]vstack=inputs=2[vout]"
        )

    if layout == "blur":
        return (
            f"[0:v]split=2[vbg][vfg];"
            f"[vbg]scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,gblur=sigma=32,eq=brightness=-0.12[bg];"
            f"[vfg]scale=1080:-2:flags=lanczos[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[vout]"
        )

    raise ValueError(f"Unsupported layout: {layout}. Choose from: crop, full, split, blur.")


def render_vertical_clip(
    raw_clip: Path,
    out_path: Path,
    layout: str,
    facecam: str,
    smart_crop: bool,
    credit: Optional[str],
    enable_captions: bool,
    whisper_model,
    target_fps: int,
    work_dir: Path,
) -> str:
    info = probe_video(str(raw_clip))
    src_w, src_h, dur = info["width"], info["height"], info["duration"]

    words: List[dict] = []
    if enable_captions and whisper_model is not None:
        words = transcribe_words(raw_clip, whisper_model)

    ass_path = work_dir / f"{out_path.stem}.ass"
    needs_overlay = bool(credit) or (enable_captions and len(words) > 0)
    if needs_overlay:
        build_ass_subtitles(
            ass_path=ass_path,
            duration=dur,
            words=words,
            credit=credit,
            enable_captions=enable_captions,
        )

    vfilter = build_layout_filter(
        layout=layout,
        facecam=facecam,
        src_w=src_w,
        src_h=src_h,
        clip_path=raw_clip,
        duration=dur,
        smart_crop=smart_crop,
    )

    if needs_overlay:
        # Escape path for ffmpeg ass filter
        esc_ass = str(ass_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        vfilter = f"{vfilter};[vout]ass='{esc_ass}'[vfinal]"
        vmap = "[vfinal]"
    else:
        vmap = "[vout]"

    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", str(raw_clip),
        "-filter_complex", vfilter,
        "-map", vmap,
        "-map", "0:a:0?",
        "-r", str(target_fps),
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart",
        str(out_path),
    ]
    run_cmd(cmd, capture=True)

    transcript_text = " ".join(w["word"] for w in words).strip()
    return transcript_text


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Automated 9:16 vertical highlight clipper for livestreams and VODs."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Local video file (e.g. vod.mp4), Twitch VOD/Clip/Channel URL, or YouTube URL.",
    )
    parser.add_argument("--output-dir", "-o", default="clips", help="Directory to save rendered clips (default: clips).")
    parser.add_argument("--clips", type=int, default=5, help="Number of highlight clips to generate (default: 5).")
    parser.add_argument("--duration", type=int, default=35, help="Clip length in seconds (default: 35).")
    parser.add_argument(
        "--layout",
        choices=["crop", "full", "split", "blur"],
        default="crop",
        help="Vertical 9:16 layout: crop/full (smart 9:16), split (facecam+gameplay), or blur.",
    )
    parser.add_argument(
        "--facecam",
        choices=["top-left", "top-right", "bottom-left", "bottom-right"],
        default="top-left",
        help="Facecam corner when using --layout split (default: top-left).",
    )
    parser.add_argument("--no-smart-crop", action="store_true", help="Disable face-tracking pan for crop/full layout.")
    parser.add_argument("--credit", default=None, help='Credit watermark text, e.g. "Credit: @StreamerName".')
    parser.add_argument("--no-credit", action="store_true", help="Disable automatic credit watermark.")
    parser.add_argument("--captions", action="store_true", help="Generate & burn animated Shorts captions via Whisper.")
    parser.add_argument("--whisper-model", default="base.en", help="faster-whisper model (default: base.en).")
    parser.add_argument("--min-gap", type=float, default=None, help="Minimum gap in seconds between highlights.")
    parser.add_argument("--timestamps", default=None, help="Optional comma-separated manual start timestamps (e.g. 12:30,45:10).")
    parser.add_argument("--fps", type=int, default=30, help="Output FPS (default: 30).")
    args = parser.parse_args()

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    url_mode = is_url(args.input)
    resolved_input = resolve_input_url(args.input) if url_mode else args.input
    source_url = resolved_input if url_mode else None
    credit = None if args.no_credit else args.credit

    cache_root = Path(__file__).resolve().parent / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)

    if url_mode:
        vid_hash = hashlib.sha1(resolved_input.encode()).hexdigest()[:12]
        cache_dir = cache_root / vid_hash
        cache_dir.mkdir(parents=True, exist_ok=True)
        meta = fetch_remote_metadata(resolved_input, cache_dir)
        total_duration = float(meta.get("duration") or 0.0)
        title = meta.get("title", "stream")
        uploader_id = meta.get("uploader_id") or meta.get("channel") or meta.get("uploader") or ""
        if credit is None and not args.no_credit and uploader_id:
            handle = uploader_id if uploader_id.startswith("@") else f"@{uploader_id}"
            credit = f"Credit: {handle}"
        print(f"      Source: {title} ({fmt_hms(total_duration)}) | Credit: {credit or 'none'}")
    else:
        src_path = Path(args.input).resolve()
        if not src_path.exists():
            print(f"Error: Input file not found: {src_path}", file=sys.stderr)
            return 1
        info = probe_video(str(src_path))
        total_duration = info["duration"]
        print(f"[1/5] Local input: {src_path.name} ({info['width']}x{info['height']}, {fmt_hms(total_duration)})")

    # Determine highlights (manual timestamps, short clip passthrough, or automatic full-VOD detection)
    if args.timestamps:
        starts = [parse_timestamp(t) for t in args.timestamps.split(",") if t.strip()]
        highlights = []
        for idx, st in enumerate(starts[: args.clips], start=1):
            clip_len = min(float(args.duration), total_duration) if total_duration > 0 else float(args.duration)
            st = max(0.0, min(max(0.0, total_duration - clip_len), st)) if total_duration > 0 else max(0.0, st)
            highlights.append(
                Highlight(
                    index=idx,
                    start=round(st, 2),
                    end=round(st + clip_len, 2),
                    duration=clip_len,
                    score=1.0,
                    peak_time=round(st + clip_len / 2.0, 1),
                    source_url_at_time=format_source_timestamp_url(source_url, st),
                )
            )
    elif total_duration > 0 and total_duration <= args.duration + 3.0:
        # Already a short clip (e.g. a Twitch Clip) — render directly without full-VOD scanning
        print(f"[2/5] Input is already a short clip ({total_duration:.1f}s) — converting directly to 9:16...")
        highlights = [
            Highlight(
                index=1,
                start=0.0,
                end=round(total_duration, 2),
                duration=round(total_duration, 2),
                score=1.0,
                peak_time=round(total_duration / 2.0, 1),
                source_url_at_time=format_source_timestamp_url(source_url, 0.0),
            )
        ]
    else:
        if url_mode:
            audio_path, sub_path = download_remote_analysis_assets(resolved_input, cache_dir)
        else:
            audio_path, sub_path = Path(args.input).resolve(), None

        highlights = detect_highlights(
            audio_path=audio_path,
            total_duration=total_duration,
            num_clips=args.clips,
            clip_duration=args.duration,
            sub_path=sub_path,
            min_gap=args.min_gap,
            source_url=source_url,
        )

    if not highlights:
        print("Error: Could not detect any highlight segments.", file=sys.stderr)
        return 1

    print(f"\nSelected top {len(highlights)} highlight moments:")
    for h in highlights:
        print(f"  Clip {h.index}: {fmt_hms(h.start)} -> {fmt_hms(h.end)} (score {h.score:.2f}) | {h.preview_text[:90]}")

    # Load faster-whisper once if captions are requested
    whisper_model = None
    if args.captions:
        print(f"\n[4/5] Loading faster-whisper ({args.whisper_model}) for word-level captions...")
        from faster_whisper import WhisperModel
        cpu_threads = min(4, os.cpu_count() or 4)
        whisper_model = WhisperModel(args.whisper_model, device="cpu", compute_type="int8", cpu_threads=cpu_threads)
    else:
        print("\n[4/5] Rendering vertical clips (captions disabled)...")

    work_dir = Path(tempfile.mkdtemp(prefix="stream_clipper_"))
    try:
        for h in highlights:
            ts_tag = fmt_hms(h.start).replace(":", "-")
            out_name = f"clip_{h.index:02d}_{ts_tag}.mp4"
            out_path = out_dir / out_name
            raw_clip = work_dir / f"raw_{h.index:02d}.mp4"

            print(f"\n  -> Processing Clip {h.index}/{len(highlights)} [{fmt_hms(h.start)} - {fmt_hms(h.end)}]...")
            if url_mode:
                print("     Downloading 1080p segment via yt-dlp...")
                download_remote_clip_segment(
                    resolved_input, h.start, h.duration, raw_clip, total_duration=total_duration
                )
            else:
                extract_local_clip_segment(Path(args.input).resolve(), h.start, h.duration, raw_clip)

            print(f"     Rendering 9:16 ({args.layout}) + {'captions + ' if args.captions else ''}audio normalization...")
            transcript = render_vertical_clip(
                raw_clip=raw_clip,
                out_path=out_path,
                layout=args.layout,
                facecam=args.facecam,
                smart_crop=not args.no_smart_crop,
                credit=credit,
                enable_captions=args.captions,
                whisper_model=whisper_model,
                target_fps=args.fps,
                work_dir=work_dir,
            )
            if transcript:
                h.preview_text = transcript
            h.output_path = str(out_path)
            size_mb = out_path.stat().st_size / (1024 * 1024)
            print(f"     Saved {out_path} ({size_mb:.1f} MB)")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    # Save manifest JSON
    manifest_path = out_dir / "highlights.json"
    manifest_path.write_text(json.dumps([asdict(h) for h in highlights], indent=2), encoding="utf-8")
    print(f"\n[5/5] Done! {len(highlights)} vertical clips saved to: {out_dir}")
    print(f"      Manifest: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
