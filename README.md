# camera-gram

A Docker-based RTSP camera monitor with a web dashboard. Works with any camera that exposes an RTSP stream -- IP cameras, Wyze cameras (with the recent native RTSP firmware), Reolink, Amcrest, Hikvision, or anything else that speaks RTSP. Captures frames, overlays weather data and timestamps, records video clips, and generates daily timelapses.

## Features

- **Any RTSP camera** -- works with any camera that provides an RTSP stream on your network
- **Live view** -- MJPEG stream and snapshot preview
- **Clip recording** -- on-demand and scheduled video clip capture
- **Timelapse** -- automatic daily frame collection with one-click compilation
- **Weather overlay** -- current conditions from OpenWeatherMap burned into captures
- **Web dashboard** -- dark-themed UI for monitoring, recording, and settings (port 8080)
- **Health checks** -- Docker-native health endpoint at `/health`
- **Dynamic settings** -- adjust intervals, FPS, clip length, etc. from the dashboard without restarting

## Quick Start

### 1. Clone and configure

```bash
git clone https://github.com/YOUR_USERNAME/camera-gram.git
cd camera-gram
cp config.env.example config.env
```

Edit `config.env` with your values:

```env
# Your RTSP camera URL
RTSP_URL=rtsp://user:password@192.168.1.100:554/stream0

# Free API key from https://openweathermap.org/api
WEATHER_API_KEY=your_api_key_here

# City for weather overlay
WEATHER_CITY=New York

# Main capture interval (hours)
SCHEDULE_INTERVAL_HOURS=2

# Dashboard port
HEALTH_PORT=8080
```

### 2. Set your timezone

In `docker-compose.yml`, change the `TZ` environment variable to your timezone:

```yaml
environment:
  - TZ=America/New_York
```

### 3. (Optional) External backup volumes

To sync clips and timelapse frames to an external directory (e.g. Dropbox, NAS), uncomment and edit the volume mounts in `docker-compose.yml`:

```yaml
volumes:
  - ./data:/data
  - /path/to/your/clips:/data/clips
  - /path/to/your/timelapse:/data/timelapse
```

### 4. Build and run

```bash
docker compose up -d
```

The dashboard will be available at `http://localhost:8080`.

### 5. (Optional) Run without Docker

```bash
pip install -r requirements.txt
# Make sure ffmpeg and fonts-dejavu are installed
cp config.env.example config.env
# Edit config.env with your values
./run.sh
```

## Camera Setup Notes

The FFmpeg capture command in `post.py` includes rotation and crop filters tuned for a specific camera mounting angle. You will likely need to adjust or remove this line to match your setup:

```python
"-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
```

To disable transforms, change it to:

```python
"-vf", "scale=-1:-1",
```

Or remove the `-vf` flag and its argument entirely.

## Dashboard Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Web dashboard |
| GET | `/health` | Health status (JSON) |
| GET | `/events` | Event log (JSON) |
| GET | `/preview` | Latest preview frame (JPEG) |
| GET | `/live` | Live frame capture (JPEG) |
| GET | `/stream` | MJPEG live stream |
| GET | `/clips` | List recorded clips (JSON) |
| GET | `/clips/<file>` | Download a clip |
| GET | `/timelapse` | Timelapse info and available days |
| GET | `/timelapse/<date>.mp4` | Download compiled timelapse |
| GET | `/weather` | Current weather (JSON) |
| GET | `/settings` | Current settings (JSON) |
| POST | `/record` | Trigger manual clip recording |
| POST | `/settings` | Update settings |
| POST | `/timelapse/compile` | Compile timelapse for a date |

## Compatible Cameras

Any camera with RTSP support will work, including:

- **Wyze Cam v3/v3 Pro** -- enable the native RTSP stream in firmware settings (no bridge needed on recent firmware)
- **Reolink** -- most models expose RTSP at `rtsp://user:pass@IP:554/h264Preview_01_main`
- **Amcrest / Dahua** -- typically `rtsp://user:pass@IP:554/cam/realmonitor?channel=1&subtype=0`
- **Hikvision** -- typically `rtsp://user:pass@IP:554/Streaming/Channels/101`
- **Generic IP cameras** -- check your camera's documentation for the RTSP URL format

## Requirements

- Docker (recommended) or Python 3.11+ with FFmpeg
- An RTSP-capable camera on your network
- An OpenWeatherMap API key (free tier works fine)

## License

MIT
