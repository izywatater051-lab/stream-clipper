# stream-clipper

Automated 9:16 vertical Shorts/Reels highlight clipper for livestreams and VODs (local `.mp4` files or YouTube URLs).

## Setup

```bash
sudo apt install ffmpeg   # macOS: brew install ffmpeg | Windows: winget install Gyan.FFmpeg
pip install -r /home/antigravity/stream-clipper/requirements.txt
```

## Usage

### Gaming stream (split-screen with facecam)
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

### IRL stream from YouTube URL (full-frame smart 9:16 crop)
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
- `crop` / `full`: Full-frame 9:16 vertical crop with smooth OpenCV face-tracking pan (best for IRL streams).
- `split`: Top 40% cropped from `--facecam` corner (`top-left`, `top-right`, `bottom-left`, `bottom-right`), bottom 60% main gameplay.
- `blur`: Full 16:9 frame centered over a blurred 9:16 background.
