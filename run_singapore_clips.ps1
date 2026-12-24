$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "ffmpeg not found. Installing via winget..."
    winget install Gyan.FFmpeg
}

python -m pip install -r "$ScriptDir\requirements.txt"

python "$ScriptDir\clipper.py" `
  --input "https://www.youtube.com/live/VnK2QEnDGjw" `
  --output-dir "$ScriptDir\clips" `
  --clips 5 `
  --duration 35 `
  --layout crop `
  --credit "Credit: @IShowSpeed" `
  --captions `
  --timestamps "02:18:57,01:51:45,00:53:10,00:05:01,01:29:10"
