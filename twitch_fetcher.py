#!/usr/bin/env python3
"""
twitch_fetcher.py: Automated Twitch VOD & Clip discovery, fetching, and auto-clipping.

Lets you browse Twitch channels for archived VODs and top viral clips without
manually hunting for URLs, download full VODs or sections, or pipe straight
into clipper.py to produce 9:16 vertical captioned Shorts.

Works out of the box with zero API keys via yt-dlp on public Twitch channels.
Optionally uses the official Twitch Helix API if TWITCH_CLIENT_ID and
TWITCH_CLIENT_SECRET environment variables are set (enables --category search).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
CLIPPER_PY = SCRIPT_DIR / "clipper.py"

DEFAULT_DISCOVER_CHANNELS = [
    "caseoh_",
    "kaicenat",
    "jynxzi",
    "xqc",
    "plaqueboymax",
    "jasontheween",
    "extraemily",
    "tarik",
    "shroud",
    "cinna",
]


def fmt_hms(seconds: Optional[float]) -> str:
    if not seconds:
        return "00:00"
    s = max(0, int(round(seconds)))
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    return f"{h:02d}:{m:02d}:{sec:02d}" if h > 0 else f"{m:02d}:{sec:02d}"


def clean_channel_name(raw: str) -> str:
    val = raw.strip().lstrip("@")
    if "twitch.tv/" in val.lower():
        val = val.split("twitch.tv/", 1)[1].split("?", 1)[0].split("/", 1)[0]
    return val.strip("/")


def run_ytdlp_flat(url: str, limit: int = 10) -> List[Dict]:
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--playlist-end", str(limit),
        "--dump-json",
        url,
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 and not res.stdout.strip():
        raise RuntimeError(f"Twitch fetch failed for {url}:\n{res.stderr[-800:]}")
    entries: List[Dict] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def get_channel_vods(channel: str, limit: int = 10) -> List[Dict]:
    ch = clean_channel_name(channel)
    url = f"https://www.twitch.tv/{ch}/videos?filter=archives"
    raw = run_ytdlp_flat(url, limit=limit)
    vods = []
    for idx, item in enumerate(raw, start=1):
        vods.append({
            "index": idx,
            "channel": ch,
            "id": item.get("id", ""),
            "title": item.get("title", "Untitled VOD"),
            "duration": float(item.get("duration") or 0.0),
            "duration_hms": fmt_hms(item.get("duration")),
            "views": int(item.get("view_count") or 0),
            "upload_date": item.get("upload_date") or "",
            "url": item.get("url") or item.get("webpage_url") or "",
        })
    return vods


def get_channel_clips(channel: str, time_range: str = "7d", limit: int = 10) -> List[Dict]:
    ch = clean_channel_name(channel)
    valid_ranges = {"24hr", "7d", "30d", "all"}
    rng = time_range if time_range in valid_ranges else "7d"
    url = f"https://www.twitch.tv/{ch}/clips?filter=clips&range={rng}"
    raw = run_ytdlp_flat(url, limit=limit)
    clips = []
    for idx, item in enumerate(raw, start=1):
        clips.append({
            "index": idx,
            "channel": ch,
            "id": item.get("id", ""),
            "title": item.get("title", "Untitled Clip"),
            "duration": float(item.get("duration") or 0.0),
            "views": int(item.get("view_count") or 0),
            "url": item.get("url") or item.get("webpage_url") or "",
        })
    return clips


def helix_get_app_token(client_id: str, client_secret: str) -> str:
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials",
    }).encode("utf-8")
    req = urllib.request.Request("https://id.twitch.tv/oauth2/token", data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))["access_token"]


def helix_api_get(path: str, params: Dict[str, str], client_id: str, token: str) -> Dict:
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"https://api.twitch.tv/helix/{path}?{qs}",
        headers={"Client-Id": client_id, "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def discover_channels_by_category(category: str, limit: int = 10) -> List[str]:
    client_id = os.environ.get("TWITCH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise RuntimeError(
            "Category discovery requires official Twitch Helix credentials: "
            "set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET env vars, or pass --channels <ch1,ch2>."
        )
    token = helix_get_app_token(client_id, client_secret)
    games = helix_api_get("games", {"name": category}, client_id, token).get("data", [])
    if not games:
        raise RuntimeError(f"Twitch category not found: {category}")
    game_id = games[0]["id"]
    streams = helix_api_get(
        "streams", {"game_id": game_id, "first": str(limit)}, client_id, token
    ).get("data", [])
    return [s["user_login"] for s in streams if s.get("user_login")]


def cmd_list_vods(args: argparse.Namespace) -> int:
    vods = get_channel_vods(args.channel, limit=args.limit)
    if args.json:
        print(json.dumps(vods, indent=2))
        return 0
    if not vods:
        print(f"No archived VODs found for @{clean_channel_name(args.channel)}.")
        return 1
    print(f"Recent Twitch VODs for @{clean_channel_name(args.channel)}:")
    for v in vods:
        print(f"  [{v['index']}] {v['duration_hms']:>8} | {v['views']:>7} views | {v['title'][:55]} -> {v['url']}")
    return 0


def cmd_list_clips(args: argparse.Namespace) -> int:
    clips = get_channel_clips(args.channel, time_range=args.range, limit=args.limit)
    if args.json:
        print(json.dumps(clips, indent=2))
        return 0
    if not clips:
        print(f"No clips found for @{clean_channel_name(args.channel)} (range={args.range}).")
        return 1
    print(f"Top Twitch Clips for @{clean_channel_name(args.channel)} (range={args.range}):")
    for c in clips:
        print(f"  [{c['index']}] {c['duration']:>4.0f}s | {c['views']:>7} views | {c['title'][:55]} -> {c['url']}")
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    if args.category:
        channels = discover_channels_by_category(args.category, limit=args.limit)
    elif args.channels:
        channels = [clean_channel_name(c) for c in args.channels.split(",") if c.strip()]
    else:
        channels = DEFAULT_DISCOVER_CHANNELS

    results = []
    for ch in channels:
        try:
            if args.mode == "clips":
                items = get_channel_clips(ch, time_range=args.range, limit=args.per_channel)
            else:
                items = get_channel_vods(ch, limit=args.per_channel)
            results.extend(items)
        except Exception as exc:
            print(f"  (skipping @{ch}: {exc})", file=sys.stderr)

    results.sort(key=lambda x: x.get("views", 0), reverse=True)
    top = results[: args.limit]
    if args.json:
        print(json.dumps(top, indent=2))
        return 0
    print(f"Top Twitch {args.mode.upper()} across {len(channels)} channels:")
    for i, item in enumerate(top, start=1):
        dur = item.get("duration_hms") or f"{item.get('duration', 0):.0f}s"
        print(f"  #{i:<2} @{item['channel']:<14} | {dur:>8} | {item['views']:>7} views | {item['title'][:45]} -> {item['url']}")
    return 0


def cmd_download_vod(args: argparse.Namespace) -> int:
    ch = clean_channel_name(args.channel)
    vods = get_channel_vods(ch, limit=max(args.vod_index, 5))
    if len(vods) < args.vod_index:
        print(f"Error: Only found {len(vods)} VODs for @{ch}.", file=sys.stderr)
        return 1
    target = vods[args.vod_index - 1]
    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading Twitch VOD [{target['duration_hms']}] {target['title']} -> {out_path}")

    fmt = f"best[height<={args.max_height}]/bestvideo[height<={args.max_height}]+bestaudio/best"
    cmd = [
        "yt-dlp",
        "--concurrent-fragments", "8",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "-o", str(out_path),
    ]
    if args.section:
        cmd.extend(["--download-sections", f"*{args.section}", "--force-keyframes-at-cuts"])
    cmd.append(target["url"])
    return subprocess.run(cmd).returncode


def cmd_auto_clip(args: argparse.Namespace) -> int:
    ch = clean_channel_name(args.channel)
    credit = args.credit or f"Credit: @{ch}"
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.source == "vod":
        vods = get_channel_vods(ch, limit=max(args.vod_index, 5))
        if len(vods) < args.vod_index:
            print(f"Error: Only found {len(vods)} archived VODs for @{ch}.", file=sys.stderr)
            return 1
        target = vods[args.vod_index - 1]
        print(f"Selected Twitch VOD for @{ch}: {target['title']} ({target['duration_hms']})")
        print(f"URL: {target['url']}\n")

        cmd = [
            sys.executable, str(CLIPPER_PY),
            "--input", target["url"],
            "--output-dir", str(out_dir),
            "--clips", str(args.clips),
            "--duration", str(args.duration),
            "--layout", args.layout,
            "--facecam", args.facecam,
            "--credit", credit,
            "--whisper-model", args.whisper_model,
        ]
        if args.captions:
            cmd.append("--captions")
        if args.timestamps:
            cmd.extend(["--timestamps", args.timestamps])
        return subprocess.run(cmd).returncode

    # source == "clips": grab the top N viral Twitch Clips directly and convert each to 9:16!
    clips = get_channel_clips(ch, time_range=args.range, limit=max(args.clips * 2, 10))
    if not clips:
        print(f"Error: No Twitch clips found for @{ch} (range={args.range}).", file=sys.stderr)
        return 1

    picked = clips[: args.clips]
    print(f"Fetched top {len(picked)} viral Twitch clips for @{ch} (range={args.range}):")
    manifest = []
    for i, c in enumerate(picked, start=1):
        print(f"\n[{i}/{len(picked)}] Clip: {c['title']} ({c['views']} views, {c['duration']:.0f}s)")
        sub_out = out_dir / f"clip_{i:02d}_tmp"
        clip_dur = int(max(10, min(65, c["duration"] or args.duration)))
        cmd = [
            sys.executable, str(CLIPPER_PY),
            "--input", c["url"],
            "--output-dir", str(sub_out),
            "--clips", "1",
            "--duration", str(clip_dur),
            "--layout", args.layout,
            "--facecam", args.facecam,
            "--credit", credit,
            "--whisper-model", args.whisper_model,
        ]
        if args.captions:
            cmd.append("--captions")
        rc = subprocess.run(cmd).returncode
        if rc != 0:
            print(f"  Warning: failed to render clip {c['url']}", file=sys.stderr)
            continue
        rendered = sorted(sub_out.glob("*.mp4"))
        if rendered:
            final_mp4 = out_dir / f"twitch_{ch}_clip_{i:02d}.mp4"
            rendered[0].replace(final_mp4)
            c["output_path"] = str(final_mp4)
            manifest.append(c)
        # Clean up temporary per-clip folder
        for leftover in sub_out.glob("*"):
            leftover.unlink(missing_ok=True)
        sub_out.rmdir()

    manifest_path = out_dir / f"twitch_{ch}_clips.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"\nDone! {len(manifest)} vertical Twitch clips saved to: {out_dir}")
    print(f"Manifest: {manifest_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Browse Twitch channels, fetch archived VODs or viral clips, and auto-clip into 9:16 Shorts."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_vods = sub.add_parser("list-vods", help="List recent archived VODs for a Twitch channel.")
    p_vods.add_argument("channel", help="Twitch username or channel URL (e.g. caseoh_).")
    p_vods.add_argument("--limit", type=int, default=10, help="Max VODs to list (default: 10).")
    p_vods.add_argument("--json", action="store_true", help="Output JSON.")
    p_vods.set_defaults(func=cmd_list_vods)

    p_clips = sub.add_parser("list-clips", help="List top viral clips for a Twitch channel.")
    p_clips.add_argument("channel", help="Twitch username or channel URL.")
    p_clips.add_argument("--range", choices=["24hr", "7d", "30d", "all"], default="7d", help="Clip time range.")
    p_clips.add_argument("--limit", type=int, default=10, help="Max clips to list (default: 10).")
    p_clips.add_argument("--json", action="store_true", help="Output JSON.")
    p_clips.set_defaults(func=cmd_list_clips)

    p_disc = sub.add_parser("discover", help="Discover top VODs or viral clips across Twitch channels.")
    p_disc.add_argument("--mode", choices=["vods", "clips"], default="vods", help="Discover VODs or clips.")
    p_disc.add_argument("--channels", default=None, help="Comma-separated Twitch usernames (defaults to top streamer roster).")
    p_disc.add_argument("--category", default=None, help="Twitch category name (uses Helix API if TWITCH_CLIENT_ID/SECRET set).")
    p_disc.add_argument("--range", choices=["24hr", "7d", "30d", "all"], default="7d", help="Clip time range.")
    p_disc.add_argument("--per-channel", type=int, default=2, help="Items to check per channel (default: 2).")
    p_disc.add_argument("--limit", type=int, default=10, help="Total results to return (default: 10).")
    p_disc.add_argument("--json", action="store_true", help="Output JSON.")
    p_disc.set_defaults(func=cmd_discover)

    p_dl = sub.add_parser("download-vod", help="Download a Twitch channel's archived VOD (or time range) to mp4.")
    p_dl.add_argument("channel", help="Twitch username or channel URL.")
    p_dl.add_argument("--vod-index", type=int, default=1, help="1 = latest VOD, 2 = second latest, etc.")
    p_dl.add_argument("--output", "-o", default="vod.mp4", help="Output mp4 file path (default: vod.mp4).")
    p_dl.add_argument("--max-height", type=int, default=1080, help="Max video height (default: 1080).")
    p_dl.add_argument("--section", default=None, help="Optional time section to download (e.g. 00:10:00-00:25:00).")
    p_dl.set_defaults(func=cmd_download_vod)

    p_auto = sub.add_parser("auto-clip", help="Fetch a Twitch VOD or top clips and automatically render 9:16 Shorts.")
    p_auto.add_argument("channel", help="Twitch username or channel URL (e.g. caseoh_).")
    p_auto.add_argument("--source", choices=["vod", "clips"], default="vod", help="Clip from latest VOD or top viral Twitch clips.")
    p_auto.add_argument("--vod-index", type=int, default=1, help="Which VOD to clip when --source vod (1 = latest).")
    p_auto.add_argument("--range", choices=["24hr", "7d", "30d", "all"], default="7d", help="Range when --source clips.")
    p_auto.add_argument("--output-dir", "-o", default="clips", help="Output directory (default: clips).")
    p_auto.add_argument("--clips", type=int, default=5, help="Number of clips to generate (default: 5).")
    p_auto.add_argument("--duration", type=int, default=35, help="Target clip duration in seconds (default: 35).")
    p_auto.add_argument("--layout", choices=["crop", "full", "split", "blur"], default="split", help="9:16 vertical layout.")
    p_auto.add_argument("--facecam", choices=["top-left", "top-right", "bottom-left", "bottom-right"], default="top-left")
    p_auto.add_argument("--credit", default=None, help="Custom credit watermark (defaults to Credit: @<channel>).")
    p_auto.add_argument("--captions", action="store_true", help="Burn animated Whisper captions.")
    p_auto.add_argument("--whisper-model", default="base.en", help="faster-whisper model (default: base.en).")
    p_auto.add_argument("--timestamps", default=None, help="Optional comma-separated start timestamps (only for --source vod).")
    p_auto.set_defaults(func=cmd_auto_clip)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
