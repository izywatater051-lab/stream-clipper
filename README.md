# stream-clipper

Automated 9:16 vertical Shorts/Reels highlight clipper for livestreams and VODs — supports **Twitch VODs**, **Twitch Clips**, **Twitch Channels** (auto-picks latest VOD), **YouTube Live/VODs**, and local `.mp4` files.

## Setup

```bash
sudo apt install ffmpeg   # macOS: brew install ffmpeg | Windows: winget install Gyan.FFmpeg
pip install -r /home/antigravity/stream-clipper/requirements.txt
```

## Usage

### 24/7 Twitch Viral Auto-Clipper (`auto_clipper_247.py` + `install_247.sh`)
Continuously poll one or more Twitch channels (with per-channel `:crop` or `:split` layouts), skip already-rendered clips via `state.json`, and auto-render 9:16 viral Shorts 24/7:

```bash
chmod +x auto_clipper_247.py install_247.sh

# Install dependencies + register a 24/7 systemd service (checks every 30 min)
./install_247.sh "lacy" 1800 "$HOME/auto_clips"

# Watch multiple streamers (supports per-channel :crop or :split layout!)
./install_247.sh "lacy,caseoh_:split,ishowspeed" 1800 "$HOME/auto_clips"
```

Windows (PowerShell):
```powershell
winget install Gyan.FFmpeg
pip install yt-dlp faster-whisper numpy
python auto_clipper_247.py --channels lacy --interval 1800 --output-dir auto_clips
```

### Automated Twitch Fetcher (`twitch_fetcher.py`)
Browse Twitch, grab a streamer's VOD or top viral clips automatically, and render 9:16 captioned Shorts without hunting for links:

```bash
# List a streamer's recent archived VODs
python3 /home/antigravity/stream-clipper/twitch_fetcher.py list-vods caseoh_

# List top viral clips from the last 7 days
python3 /home/antigravity/stream-clipper/twitch_fetcher.py list-clips caseoh_ --range 7d

# Discover top recent VODs or viral clips across multiple Twitch streamers
python3 /home/antigravity/stream-clipper/twitch_fetcher.py discover --mode clips --range 7d

# Auto-fetch latest VOD from Twitch and render 5 vertical captioned highlights
python3 /home/antigravity/stream-clipper/twitch_fetcher.py auto-clip caseoh_ \
  --source vod --clips 5 --duration 35 --layout split --facecam top-left --captions

# Auto-fetch top 5 viral Twitch clips (fastest!) and convert to 9:16 captioned Shorts
python3 /home/antigravity/stream-clipper/twitch_fetcher.py auto-clip caseoh_ \
  --source clips --range 7d --clips 5 --layout split --facecam top-left --captions

# Download a Twitch VOD (or a specific time range) to local vod.mp4
python3 /home/antigravity/stream-clipper/twitch_fetcher.py download-vod caseoh_ --output vod.mp4
```

### Viral Shorts Styler (`viral_clipper.py`)
Style any Twitch clip or local video into a high-retention 9:16 Short (1.2s flash-forward cold open, top hook banner, animated yellow/red word-pop captions with profanity masking, thin retention progress bar, and `-14 LUFS` mastering):

```bash
# Render the built-in famous IShowSpeed viral Shorts pack directly from Twitch
python3 /home/antigravity/stream-clipper/viral_clipper.py --preset ishowspeed-famous --output clips

# Style any custom Twitch clip URL or local mp4 with your own hook banner
python3 /home/antigravity/stream-clipper/viral_clipper.py \
  --input "https://www.twitch.tv/ishowspeed/clip/FlaccidRealChoughPRChase-sxx8aLkNwPOo1Jyv" \
  --hook-top "SPEED THOUGHT IT WAS OVER" \
  --hook-sub "TURKISH COFFEE PRANK" \
  --hook-at 2.55 \
  --credit "Credit: @IShowSpeed" \
  --output clips/custom_viral.mp4
```

### Twitch VOD or Channel directly via `clipper.py`
```bash
python3 /home/antigravity/stream-clipper/clipper.py \
  --input "https://www.twitch.tv/videos/2966444449" \
  --clips 5 \
  --duration 35 \
  --layout split \
  --facecam top-left \
  --captions
```
*(You can also pass a Twitch channel URL like `https://www.twitch.tv/caseoh_` to automatically clip their latest VOD, or any `https://clips.twitch.tv/...` clip URL to convert it directly to 9:16 with captions. `--credit` is auto-filled from the streamer's handle unless overridden.)*

### Local VOD file
```bash
python3 /home/antigravity/stream-clipper/clipper.py \
  --input vod.mp4 \
  --clips 5 \
  --duration 35 \
  --layout split \
  --facecam top-left \
  --credit "Credit: @StreamerName" \
  --captions
```

### YouTube IRL stream (full-frame smart 9:16 crop)
```bash
python3 /home/antigravity/stream-clipper/clipper.py \
  --input "https://www.youtube.com/live/VnK2QEnDGjw" \
  --clips 5 \
  --duration 35 \
  --layout crop \
  --credit "Credit: @IShowSpeed" \
  --captions
```

## Layouts
- `crop` / `full`: Full-frame 9:16 vertical crop with smooth subject tracking pan (best for IRL streams).
- `split`: Top 40% cropped from `--facecam` corner (`top-left`, `top-right`, `bottom-left`, `bottom-right`), bottom 60% main gameplay.
- `blur`: Full 16:9 frame centered over a blurred 9:16 background.
