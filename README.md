# stream-clipper

Automated 9:16 vertical Shorts/Reels highlight clipper for livestreams and VODs — supports **Twitch VODs**, **Twitch Clips**, **Twitch Channels** (auto-picks latest VOD), **YouTube Live/VODs**, and local `.mp4` files.

## Setup

```bash
sudo apt install ffmpeg   # macOS: brew install ffmpeg | Windows: winget install Gyan.FFmpeg
pip install -r /home/antigravity/stream-clipper/requirements.txt
```

## Usage

### Twitch VOD or Channel (gaming split-screen with facecam)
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
