import os
import sys
import subprocess
import requests
import logging
import signal
import threading
import glob as globmod
import time
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import urllib.parse

from apscheduler.schedulers.background import BackgroundScheduler
from PIL import Image, ImageDraw, ImageFont

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# --- Config ---
RTSP_URL = os.environ["RTSP_URL"]
WEATHER_API_KEY = os.environ["WEATHER_API_KEY"]
WEATHER_CITY = os.environ.get("WEATHER_CITY", "New York")
SCHEDULE_INTERVAL_HOURS = int(os.environ.get("SCHEDULE_INTERVAL_HOURS", "2"))
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "8080"))
OUTPUT_FILE = "/tmp/camera_shot.jpg"
CLIPS_DIR = "/data/clips"
TIMELAPSE_DIR = "/data/timelapse"
PREVIEW_FILE = "/data/preview.jpg"
LIVE_FILE = "/tmp/camera_live.jpg"
SETTINGS_FILE = "/data/settings.json"

os.makedirs(CLIPS_DIR, exist_ok=True)
os.makedirs(TIMELAPSE_DIR, exist_ok=True)

FFMPEG_CMD = [
    "ffmpeg", "-y",
    "-rtsp_transport", "tcp",
    "-i", RTSP_URL,
    "-frames:v", "1",
    "-q:v", "2",
    "-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
    OUTPUT_FILE,
]

# --- Settings ---
DEFAULT_SETTINGS = {
    "timelapse_interval_minutes": 15,
    "timelapse_enabled": True,
    "timelapse_fps": 24,
    "clip_length_seconds": 30,
    "clip_auto_enabled": False,
    "clip_auto_interval_minutes": 60,
    "preview_refresh_seconds": 5,
    "preview_interval_minutes": 5,
}

settings_lock = threading.Lock()
settings = dict(DEFAULT_SETTINGS)


def load_settings():
    global settings
    try:
        if os.path.isfile(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r") as f:
                saved = json.load(f)
            merged = dict(DEFAULT_SETTINGS)
            merged.update(saved)
            with settings_lock:
                settings = merged
            log.info("Settings loaded from %s", SETTINGS_FILE)
    except Exception as e:
        log.warning("Failed to load settings: %s", e)


def save_settings():
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        with settings_lock:
            data = dict(settings)
        with open(SETTINGS_FILE, "w") as f:
            json.dump(data, f, indent=2)
        log.info("Settings saved to %s", SETTINGS_FILE)
    except Exception as e:
        log.warning("Failed to save settings: %s", e)


def get_settings():
    with settings_lock:
        return dict(settings)


def update_settings(new_vals):
    with settings_lock:
        settings.update(new_vals)
    save_settings()
    reschedule_jobs()


# --- Module-level scheduler ---
scheduler = None


def reschedule_jobs():
    """Reschedule scheduler jobs based on current settings."""
    global scheduler
    if scheduler is None:
        return
    s = get_settings()

    # Timelapse job
    try:
        if s["timelapse_enabled"]:
            if scheduler.get_job("timelapse"):
                scheduler.reschedule_job("timelapse", trigger="interval",
                                         minutes=s["timelapse_interval_minutes"])
            else:
                scheduler.add_job(capture_timelapse_frame, "interval",
                                  minutes=s["timelapse_interval_minutes"], id="timelapse")
        else:
            if scheduler.get_job("timelapse"):
                scheduler.remove_job("timelapse")
    except Exception as e:
        log.warning("Failed to reschedule timelapse: %s", e)

    # Preview job
    try:
        if scheduler.get_job("preview"):
            scheduler.reschedule_job("preview", trigger="interval",
                                     minutes=s["preview_interval_minutes"])
        else:
            scheduler.add_job(capture_preview, "interval",
                              minutes=s["preview_interval_minutes"], id="preview")
    except Exception as e:
        log.warning("Failed to reschedule preview: %s", e)

    # Auto clip job
    try:
        if s["clip_auto_enabled"]:
            if scheduler.get_job("auto_clip"):
                scheduler.reschedule_job("auto_clip", trigger="interval",
                                         minutes=s["clip_auto_interval_minutes"])
            else:
                scheduler.add_job(auto_record_clip, "interval",
                                  minutes=s["clip_auto_interval_minutes"], id="auto_clip")
        else:
            if scheduler.get_job("auto_clip"):
                scheduler.remove_job("auto_clip")
    except Exception as e:
        log.warning("Failed to reschedule auto_clip: %s", e)

    add_event("info", "Scheduler jobs rescheduled with new settings")


# --- Health state ---
health_state = {
    "status": "starting",
    "last_run": None,
    "last_success": None,
    "last_error": None,
    "total_runs": 0,
    "total_failures": 0,
    "consecutive_failures": 0,
    "next_retry": None,
    "camera_status": "offline",
    "instagram": None,
}

# --- Event log ---
event_log = []
event_log_lock = threading.Lock()
MAX_EVENT_LOG = 200


def add_event(event_type, message):
    """Add an event to the in-memory event log."""
    entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "type": event_type,
        "message": message,
    }
    with event_log_lock:
        event_log.append(entry)
        if len(event_log) > MAX_EVENT_LOG:
            event_log.pop(0)
    log.info("[EVENT:%s] %s", event_type, message)


# --- Clip recording state ---
clip_recording_lock = threading.Lock()
clip_recording_active = False


def record_clip():
    """Record a clip from the RTSP stream via ffmpeg."""
    global clip_recording_active
    s = get_settings()
    clip_length = s["clip_length_seconds"]

    with clip_recording_lock:
        if clip_recording_active:
            add_event("warning", "Clip recording already in progress")
            return None
        clip_recording_active = True

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"clip_{ts}.mp4"
    filepath = os.path.join(CLIPS_DIR, filename)
    cmd = [
        "ffmpeg", "-y",
        "-rtsp_transport", "tcp",
        "-i", RTSP_URL,
        "-t", str(clip_length),
        "-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
        "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        "-an",
        filepath,
    ]
    add_event("info", f"Recording {clip_length}s clip: {filename}")
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=clip_length + 30)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode()[-300:])
        add_event("info", f"Clip recorded: {filename}")
        return filename
    except Exception as e:
        add_event("error", f"Clip recording failed: {e}")
        return None
    finally:
        with clip_recording_lock:
            clip_recording_active = False


def auto_record_clip():
    """Auto-record a clip on schedule."""
    add_event("info", "Auto-recording clip on schedule")
    record_clip()


# --- Live frame capture ---
live_capture_lock = threading.Lock()
_last_live_capture = 0.0


def capture_live_frame():
    """Capture a fresh frame for the live feed, with a 2-second cache to avoid hammering the camera."""
    global _last_live_capture
    with live_capture_lock:
        now = time.time()
        if now - _last_live_capture < 2.0 and os.path.isfile(LIVE_FILE):
            return True
        cmd = [
            "ffmpeg", "-y",
            "-rtsp_transport", "tcp",
            "-i", RTSP_URL,
            "-frames:v", "1",
            "-q:v", "2",
            "-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
            LIVE_FILE,
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=10)
            if result.returncode != 0:
                return False
            _last_live_capture = time.time()
            health_state["camera_status"] = "online"
            return True
        except Exception:
            return False


def stream_mjpeg(wfile):
    """Stream MJPEG from RTSP directly to the client."""
    boundary = b"--frame"
    cmd = [
        "ffmpeg",
        "-rtsp_transport", "tcp",
        "-i", RTSP_URL,
        "-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
        "-f", "mjpeg",
        "-q:v", "3",
        "-r", "10",
        "-an",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        buf = b""
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            # JPEG starts with FFD8, ends with FFD9
            while True:
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2) if start != -1 else -1
                if start == -1 or end == -1:
                    break
                jpg = buf[start:end + 2]
                buf = buf[end + 2:]
                try:
                    wfile.write(boundary + b"\r\n")
                    wfile.write(b"Content-Type: image/jpeg\r\n")
                    wfile.write(f"Content-Length: {len(jpg)}\r\n\r\n".encode())
                    wfile.write(jpg)
                    wfile.write(b"\r\n")
                    wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
    finally:
        proc.kill()
        proc.wait()


def overlay_timestamp(image_path):
    """Burn a timestamp into the preview image with a semi-transparent background."""
    try:
        img = Image.open(image_path).convert("RGBA")

        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 18)
        except OSError:
            font = ImageFont.load_default()

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Create overlay for semi-transparent background
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        bbox = draw.textbbox((0, 0), timestamp, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        padding = 8
        x = img.width - text_w - padding * 2 - 10
        y = 10

        # Semi-transparent black rectangle
        draw.rectangle(
            [x, y, x + text_w + padding * 2, y + text_h + padding * 2],
            fill=(0, 0, 0, 140),
        )
        draw.text((x + padding, y + padding), timestamp, font=font, fill=(255, 255, 255, 230))

        composited = Image.alpha_composite(img, overlay)
        composited.convert("RGB").save(image_path, "JPEG", quality=90)
    except Exception as e:
        log.warning("Failed to overlay timestamp: %s", e)


def capture_preview():
    """Capture a single JPEG frame for the preview endpoint."""
    cmd = [
        "ffmpeg", "-y",
        "-rtsp_transport", "tcp",
        "-i", RTSP_URL,
        "-frames:v", "1",
        "-q:v", "2",
        "-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
        PREVIEW_FILE,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode()[-200:])
        health_state["camera_status"] = "online"
        overlay_timestamp(PREVIEW_FILE)
        return True
    except subprocess.TimeoutExpired:
        health_state["camera_status"] = "timeout"
        add_event("warning", "Preview capture timed out")
        return False
    except Exception as e:
        health_state["camera_status"] = "offline"
        add_event("error", f"Preview capture failed: {e}")
        return False


def capture_timelapse_frame():
    """Capture a frame for the daily timelapse."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    date_dir = os.path.join(TIMELAPSE_DIR, datetime.now().strftime("%Y-%m-%d"))
    os.makedirs(date_dir, exist_ok=True)
    filepath = os.path.join(date_dir, f"frame_{ts}.jpg")
    cmd = [
        "ffmpeg", "-y",
        "-rtsp_transport", "tcp",
        "-i", RTSP_URL,
        "-frames:v", "1",
        "-q:v", "3",
        "-vf", "rotate=-16*PI/180, crop=1021:770:((iw-1098)/2 - 200) + 77:((ih-816)/2) + 46",
        filepath,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode()[-200:])
        add_event("info", f"Timelapse frame saved: {os.path.basename(filepath)}")
        health_state["camera_status"] = "online"
        return True
    except subprocess.TimeoutExpired:
        health_state["camera_status"] = "timeout"
        add_event("warning", "Timelapse capture timed out")
        return False
    except Exception as e:
        health_state["camera_status"] = "offline"
        add_event("error", f"Timelapse capture failed: {e}")
        return False


def list_clips():
    """Return list of clip dicts sorted newest first."""
    clips = []
    for f in sorted(globmod.glob(os.path.join(CLIPS_DIR, "*.mp4")), reverse=True):
        stat = os.stat(f)
        clips.append({
            "filename": os.path.basename(f),
            "size": stat.st_size,
            "created": datetime.fromtimestamp(stat.st_ctime, tz=timezone.utc).isoformat(),
        })
    return clips


def get_timelapse_info():
    """Return info about today's timelapse frames."""
    today_dir = os.path.join(TIMELAPSE_DIR, datetime.now().strftime("%Y-%m-%d"))
    if not os.path.isdir(today_dir):
        return {"date": datetime.now().strftime("%Y-%m-%d"), "frames": 0, "days": []}
    frames = sorted(globmod.glob(os.path.join(today_dir, "*.jpg")))
    days = sorted([d for d in os.listdir(TIMELAPSE_DIR)
                   if os.path.isdir(os.path.join(TIMELAPSE_DIR, d))], reverse=True)
    # Check which days have compiled videos
    videos = {}
    for d in days[:14]:
        vid = os.path.join(TIMELAPSE_DIR, f"{d}.mp4")
        if os.path.isfile(vid):
            videos[d] = human_size(os.path.getsize(vid))
    return {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "frames": len(frames),
        "days": days[:14],
        "videos": videos,
    }


def compile_timelapse(date_str, fps=24):
    """Compile a day's timelapse frames into an mp4 at the given fps."""
    day_dir = os.path.join(TIMELAPSE_DIR, date_str)
    if not os.path.isdir(day_dir):
        return None, "No frames for this date"
    frames = sorted(globmod.glob(os.path.join(day_dir, "*.jpg")))
    if len(frames) < 2:
        return None, f"Only {len(frames)} frame(s), need at least 2"
    # Create a concat file listing all frames
    concat_file = os.path.join(day_dir, "frames.txt")
    with open(concat_file, "w") as f:
        for frame in frames:
            f.write(f"file '{frame}'\n")
            f.write(f"duration {1.0/fps:.6f}\n")
        # Repeat last frame to avoid cutting it short
        f.write(f"file '{frames[-1]}'\n")
    output = os.path.join(TIMELAPSE_DIR, f"{date_str}.mp4")
    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", concat_file,
        "-vf", "fps={},format=yuv420p".format(fps),
        "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        output,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120)
        os.remove(concat_file)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode()[-300:])
        add_event("info", f"Timelapse compiled: {date_str}.mp4 ({human_size(os.path.getsize(output))})")
        return output, None
    except subprocess.TimeoutExpired:
        add_event("error", f"Timelapse compile timed out for {date_str}")
        return None, "Compile timed out"
    except Exception as e:
        add_event("error", f"Timelapse compile failed: {e}")
        return None, str(e)


def clips_total_size():
    """Total bytes of all clips."""
    total = 0
    for f in globmod.glob(os.path.join(CLIPS_DIR, "*.mp4")):
        total += os.path.getsize(f)
    return total


def human_size(nbytes):
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < 1024:
            return f"{nbytes:.1f} {unit}"
        nbytes /= 1024
    return f"{nbytes:.1f} TB"


# --- Dashboard HTML ---
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Camera Gram</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  :root {
    --bg: #0c0e13; --surface: #14161e; --surface-2: #1c1f2a;
    --border: rgba(255,255,255,0.06); --border-hover: rgba(255,255,255,0.12);
    --text-1: #e8eaed; --text-2: #8b8fa3; --text-3: #5c6073;
    --accent: #3b82f6; --accent-dim: rgba(59,130,246,0.12);
    --green: #22c55e; --green-dim: rgba(34,197,94,0.12);
    --red: #ef4444; --red-dim: rgba(239,68,68,0.12);
    --amber: #f59e0b; --amber-dim: rgba(245,158,11,0.12);
    --radius: 12px; --radius-sm: 8px;
  }
  body { font-family: 'Inter', -apple-system, sans-serif; background: var(--bg); color: var(--text-1); min-height: 100vh; -webkit-font-smoothing: antialiased; }
  .container { max-width: 1080px; margin: 0 auto; padding: 24px 20px; }

  /* Cards */
  .panel { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
  .panel-header { display: flex; align-items: center; justify-content: space-between; padding: 14px 18px; border-bottom: 1px solid var(--border); }
  .panel-header h2 { font-size: 13px; font-weight: 600; color: var(--text-2); letter-spacing: 0.02em; text-transform: uppercase; }
  .panel-body { padding: 16px 18px; }

  /* Header */
  .topbar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 24px; }
  .topbar-brand { display: flex; align-items: center; gap: 12px; }
  .topbar-logo { width: 36px; height: 36px; border-radius: 10px; background: linear-gradient(135deg, #3b82f6 0%, #6366f1 100%); display: grid; place-items: center; }
  .topbar-logo svg { width: 18px; height: 18px; fill: #fff; }
  .topbar-title { font-size: 18px; font-weight: 700; color: var(--text-1); }
  .topbar-sub { font-size: 12px; color: var(--text-3); margin-top: 1px; }
  .topbar-actions { display: flex; align-items: center; gap: 10px; }

  /* Status pill */
  .status-pill { display: inline-flex; align-items: center; gap: 6px; padding: 5px 12px; border-radius: 20px; font-size: 12px; font-weight: 500; background: var(--surface-2); border: 1px solid var(--border); }
  .status-dot { width: 7px; height: 7px; border-radius: 50%; }

  /* Buttons */
  .btn { display: inline-flex; align-items: center; gap: 6px; padding: 7px 14px; border-radius: var(--radius-sm); font-size: 12px; font-weight: 500; border: 1px solid var(--border); background: var(--surface-2); color: var(--text-2); cursor: pointer; transition: all 0.15s; }
  .btn:hover { border-color: var(--border-hover); color: var(--text-1); background: #22253a; }
  .btn-accent { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-accent:hover { background: #2563eb; }
  .btn-danger { background: var(--red); border-color: var(--red); color: #fff; }
  .btn-danger:hover { background: #dc2626; }
  .btn:disabled { opacity: 0.4; cursor: not-allowed; }

  /* Stats row */
  .stats-row { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 20px; }
  .stat-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 14px 16px; }
  .stat-label { font-size: 11px; font-weight: 500; color: var(--text-3); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px; }
  .stat-value { font-size: 15px; font-weight: 600; color: var(--text-1); }

  /* Video area */
  .video-frame { position: relative; background: #000; border-radius: var(--radius-sm); overflow: hidden; }
  .video-frame img { width: 100%; display: block; }
  .video-overlay { position: absolute; bottom: 0; left: 0; right: 0; padding: 12px 16px; background: linear-gradient(transparent, rgba(0,0,0,0.7)); display: flex; align-items: center; justify-content: space-between; }
  .video-overlay-text { font-size: 12px; color: rgba(255,255,255,0.7); }
  .video-placeholder { display: flex; align-items: center; justify-content: center; min-height: 420px; color: var(--text-3); font-size: 13px; }

  /* Record bar */
  .record-bar { display: flex; align-items: center; gap: 16px; padding: 12px 18px; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); margin-bottom: 20px; }
  .record-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--red); flex-shrink: 0; }
  .record-bar .btn-danger { padding: 8px 18px; border-radius: var(--radius-sm); font-size: 13px; font-weight: 600; }

  /* Grid */
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 20px; }

  /* Lists */
  .list-item { display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-radius: var(--radius-sm); transition: background 0.15s; text-decoration: none; color: inherit; }
  .list-item:hover { background: var(--surface-2); }
  .list-item-icon { width: 32px; height: 32px; border-radius: var(--radius-sm); background: var(--accent-dim); display: grid; place-items: center; flex-shrink: 0; margin-right: 10px; }
  .list-item-icon svg { width: 14px; height: 14px; stroke: var(--accent); fill: none; }
  .list-item-name { font-size: 13px; color: var(--text-1); }
  .list-item-meta { font-size: 11px; color: var(--text-3); }

  /* Settings */
  .settings-section { margin-bottom: 20px; }
  .settings-section:last-child { margin-bottom: 0; }
  .settings-heading { font-size: 11px; font-weight: 600; color: var(--accent); text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 12px; padding-bottom: 8px; border-bottom: 1px solid var(--border); }
  .setting-row { display: flex; align-items: center; justify-content: space-between; padding: 8px 0; }
  .setting-label { font-size: 13px; color: var(--text-2); }
  .setting-input { background: var(--bg); border: 1px solid var(--border); color: var(--text-1); border-radius: var(--radius-sm); padding: 6px 10px; width: 72px; text-align: center; font-size: 13px; font-family: inherit; outline: none; transition: border-color 0.2s; }
  .setting-input:focus { border-color: var(--accent); }

  /* Toggle */
  .toggle { position: relative; display: inline-block; width: 40px; height: 22px; flex-shrink: 0; }
  .toggle input { opacity: 0; width: 0; height: 0; }
  .toggle-track { position: absolute; cursor: pointer; inset: 0; background: #2a2d3a; border-radius: 22px; transition: 0.2s; }
  .toggle-track:before { content: ""; position: absolute; height: 16px; width: 16px; left: 3px; bottom: 3px; background: var(--text-3); border-radius: 50%; transition: 0.2s; }
  .toggle input:checked + .toggle-track { background: var(--accent); }
  .toggle input:checked + .toggle-track:before { transform: translateX(18px); background: #fff; }

  /* Event log */
  .event-row { display: flex; gap: 8px; padding: 4px 0; font-size: 12px; font-family: 'SF Mono', 'Fira Code', monospace; line-height: 1.6; }
  .event-time { color: var(--text-3); white-space: nowrap; flex-shrink: 0; }
  .event-type { text-transform: uppercase; font-weight: 600; width: 52px; flex-shrink: 0; }
  .event-msg { color: var(--text-2); word-break: break-word; }
  .event-error { color: var(--red); }
  .event-warning { color: var(--amber); }
  .event-info { color: var(--accent); }

  /* Responsive */
  @media (max-width: 768px) {
    .stats-row { grid-template-columns: repeat(2, 1fr); }
    .grid-2 { grid-template-columns: 1fr; }
  }

  /* Weather bar */
  .weather-bar { display: flex; align-items: center; justify-content: space-between; padding: 10px 16px; border-top: 1px solid var(--border); }
  .weather-text { font-size: 13px; color: var(--text-2); }

  /* Timelapse days */
  .day-chip { display: inline-block; padding: 3px 8px; border-radius: 6px; background: var(--surface-2); color: var(--text-3); font-size: 11px; margin: 2px; }

  /* Scrollbar */
  ::-webkit-scrollbar { width: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }
  ::-webkit-scrollbar-thumb:hover { background: var(--border-hover); }
</style>
</head>
<body>
<div class="container">

  <!-- Top Bar -->
  <div class="topbar">
    <div class="topbar-brand">
      <div class="topbar-logo">
        <svg viewBox="0 0 24 24"><path d="M23 19a2 2 0 01-2 2H3a2 2 0 01-2-2V8a2 2 0 012-2h4l2-3h6l2 3h4a2 2 0 012 2z"/><circle cx="12" cy="13" r="4"/></svg>
      </div>
      <div>
        <div class="topbar-title">Camera Gram</div>
        <div class="topbar-sub">Monitoring Dashboard</div>
      </div>
    </div>
    <div class="topbar-actions">
      <span class="status-pill">
        <span id="status-dot" class="status-dot" style="background:var(--text-3)"></span>
        <span id="status-text" style="color:var(--text-2)">loading</span>
      </span>
      <button class="btn" onclick="refreshAll()">
        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M23 4v6h-6M1 20v-6h6"/><path d="M3.51 9a9 9 0 0114.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0020.49 15"/></svg>
        Refresh
      </button>
    </div>
  </div>

  <!-- Stats -->
  <div class="stats-row">
    <div class="stat-card">
      <div class="stat-label">Status</div>
      <div id="stat-status" class="stat-value">--</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Last Success</div>
      <div id="stat-last-success" class="stat-value">--</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Total Runs</div>
      <div id="stat-total-runs" class="stat-value">--</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Failures</div>
      <div id="stat-failures" class="stat-value">--</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Camera</div>
      <div id="stat-camera" class="stat-value">--</div>
    </div>
  </div>

  <!-- Camera Preview -->
  <div class="panel" style="margin-bottom:16px">
    <div class="panel-header">
      <h2>Camera Preview</h2>
      <button class="btn" onclick="refreshPreview()">
        <svg width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M23 4v6h-6M1 20v-6h6"/><path d="M3.51 9a9 9 0 0114.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0020.49 15"/></svg>
        Refresh
      </button>
    </div>
    <div class="video-frame">
      <img id="preview-img" src="/preview" alt="Preview"
           onerror="this.style.display='none';document.getElementById('preview-placeholder').style.display='flex'">
      <div id="preview-placeholder" class="video-placeholder" style="display:none">No preview available</div>
    </div>
    <div class="weather-bar">
      <span id="weather-info" class="weather-text">Loading weather...</span>
      <button class="btn" onclick="refreshWeather()" style="padding:4px 10px;font-size:11px">Refresh</button>
    </div>
  </div>

  <!-- Record Bar -->
  <div class="record-bar">
    <div class="record-dot"></div>
    <span style="font-size:13px;font-weight:500;color:var(--text-2);flex:1">Clip Recording</span>
    <span id="record-status" style="font-size:12px;color:var(--text-3)">Ready</span>
    <span id="clip-length-label" style="font-size:11px;color:var(--text-3)">30s</span>
    <button id="record-btn" class="btn-danger btn" onclick="recordClip()">
      <span id="record-btn-text">Record 30s</span>
    </button>
  </div>

  <!-- Clips + Timelapse -->
  <div class="grid-2">
    <div class="panel">
      <div class="panel-header">
        <h2>Recordings</h2>
        <span id="clips-storage" style="font-size:11px;color:var(--text-3)">--</span>
      </div>
      <div id="clips-list" class="panel-body" style="max-height:280px;overflow-y:auto">
        <span style="font-size:12px;color:var(--text-3)">Loading...</span>
      </div>
    </div>
    <div class="panel">
      <div class="panel-header">
        <h2>Timelapse</h2>
        <span style="font-size:11px;color:var(--text-3)">auto</span>
      </div>
      <div id="timelapse-info" class="panel-body">
        <span style="font-size:12px;color:var(--text-3)">Loading...</span>
      </div>
    </div>
  </div>

  <!-- Settings -->
  <div class="panel" style="margin-bottom:20px">
    <div class="panel-header">
      <h2>Settings</h2>
      <button id="save-settings-btn" class="btn btn-accent" onclick="saveSettings()">Save</button>
    </div>
    <div class="panel-body">
      <div class="settings-section">
        <div class="settings-heading">Timelapse</div>
        <div class="setting-row">
          <span class="setting-label">Enabled</span>
          <label class="toggle"><input type="checkbox" id="set-timelapse-enabled" checked><span class="toggle-track"></span></label>
        </div>
        <div class="setting-row">
          <span class="setting-label">Capture interval (min)</span>
          <input type="number" id="set-timelapse-interval" class="setting-input" value="15" min="1" max="1440">
        </div>
        <div class="setting-row">
          <span class="setting-label">Compile FPS</span>
          <input type="number" id="set-timelapse-fps" class="setting-input" value="24" min="1" max="60">
        </div>
      </div>
      <div class="settings-section">
        <div class="settings-heading">Clips</div>
        <div class="setting-row">
          <span class="setting-label">Clip length (sec)</span>
          <input type="number" id="set-clip-length" class="setting-input" value="30" min="5" max="300">
        </div>
        <div class="setting-row">
          <span class="setting-label">Auto-record</span>
          <label class="toggle"><input type="checkbox" id="set-clip-auto-enabled"><span class="toggle-track"></span></label>
        </div>
        <div class="setting-row">
          <span class="setting-label">Auto interval (min)</span>
          <input type="number" id="set-clip-auto-interval" class="setting-input" value="60" min="5" max="1440">
        </div>
      </div>
      <div class="settings-section">
        <div class="settings-heading">Preview</div>
        <div class="setting-row">
          <span class="setting-label">Dashboard refresh (sec)</span>
          <input type="number" id="set-preview-refresh" class="setting-input" value="5" min="1" max="120">
        </div>
        <div class="setting-row">
          <span class="setting-label">Server capture interval (min)</span>
          <input type="number" id="set-preview-interval" class="setting-input" value="5" min="1" max="60">
        </div>
      </div>
    </div>
    <div id="settings-status" style="padding:0 18px 12px;font-size:12px;color:var(--text-3)"></div>
  </div>

  <!-- Event Log -->
  <div class="panel">
    <div class="panel-header">
      <h2>Event Log</h2>
      <span id="event-count" style="font-size:11px;color:var(--text-3)">0 events</span>
    </div>
    <div id="event-log" class="panel-body" style="max-height:320px;overflow-y:auto">
      <span style="font-size:12px;color:var(--text-3)">Loading...</span>
    </div>
  </div>

</div>

<script>
let currentSettings = {};

function fmt(iso) {
  if (!iso) return '--';
  return new Date(iso).toLocaleString(undefined, {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'});
}

const statusStyles = {
  healthy: {bg:'var(--green-dim)',color:'var(--green)',dot:'var(--green)'},
  failing: {bg:'var(--red-dim)',color:'var(--red)',dot:'var(--red)'},
  retrying:{bg:'var(--amber-dim)',color:'var(--amber)',dot:'var(--amber)'},
  starting:{bg:'var(--accent-dim)',color:'var(--accent)',dot:'var(--accent)'},
};

function cameraColorCSS(s) {
  return {online:'var(--green)',offline:'var(--red)',retrying:'var(--amber)',timeout:'var(--amber)'}[s] || 'var(--text-3)';
}

async function loadHealth() {
  try {
    const d = await (await fetch('/health')).json();
    const ss = statusStyles[d.status] || statusStyles.starting;
    const dot = document.getElementById('status-dot');
    const txt = document.getElementById('status-text');
    dot.style.background = ss.dot;
    txt.textContent = d.status;
    txt.style.color = ss.color;
    const st = document.getElementById('stat-status');
    st.textContent = d.status;
    st.style.color = ss.color;
    document.getElementById('stat-last-success').textContent = fmt(d.last_success);
    document.getElementById('stat-total-runs').textContent = d.total_runs;
    const f = document.getElementById('stat-failures');
    f.textContent = d.total_failures;
    f.style.color = d.total_failures > 0 ? 'var(--red)' : 'var(--text-1)';
    const cam = document.getElementById('stat-camera');
    cam.textContent = d.camera_status || 'unknown';
    cam.style.color = cameraColorCSS(d.camera_status);
  } catch(e) {}
}

async function loadEvents() {
  try {
    const events = await (await fetch('/events')).json();
    const el = document.getElementById('event-log');
    document.getElementById('event-count').textContent = events.length + ' events';
    if (!events.length) { el.innerHTML = '<span style="color:var(--text-3);font-size:12px">No events yet</span>'; return; }
    el.innerHTML = events.slice().reverse().map(e => {
      const tc = {error:'event-error',warning:'event-warning',info:'event-info'}[e.type]||'';
      return `<div class="event-row"><span class="event-time">${fmt(e.time)}</span><span class="event-type ${tc}">${e.type}</span><span class="event-msg">${e.message}</span></div>`;
    }).join('');
  } catch(e) {}
}

async function loadClips() {
  try {
    const data = await (await fetch('/clips')).json();
    const el = document.getElementById('clips-list');
    document.getElementById('clips-storage').textContent = data.total_size_human;
    if (!data.clips.length) { el.innerHTML = '<span style="font-size:12px;color:var(--text-3)">No recordings yet</span>'; return; }
    el.innerHTML = data.clips.map(c =>
      `<a href="/clips/${c.filename}" target="_blank" class="list-item">
        <div style="display:flex;align-items:center">
          <div class="list-item-icon"><svg viewBox="0 0 24 24" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg></div>
          <span class="list-item-name">${c.filename}</span>
        </div>
        <span class="list-item-meta">${(c.size/1024/1024).toFixed(1)} MB</span>
      </a>`
    ).join('');
  } catch(e) {}
}

async function loadTimelapse() {
  try {
    const d = await (await fetch('/timelapse')).json();
    const el = document.getElementById('timelapse-info');
    let h = `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
      <span style="font-size:13px;color:var(--text-2)">Today: <strong style="color:var(--text-1)">${d.frames}</strong> frames</span>
      <span style="font-size:11px;color:var(--text-3)">${d.date}</span></div>`;
    if (d.days.length) {
      h += '<div style="font-size:11px;color:var(--text-3);margin-bottom:8px">Days:</div>';
      d.days.forEach(day => {
        const hasVid = d.videos && d.videos[day];
        h += `<div style="display:flex;align-items:center;justify-content:space-between;padding:4px 0">`;
        h += `<span class="day-chip">${day}</span>`;
        h += `<div style="display:flex;gap:6px">`;
        if (hasVid) {
          h += `<a href="/timelapse/${day}.mp4" target="_blank" class="btn" style="padding:3px 8px;font-size:11px">Play</a>`;
          h += `<span style="font-size:10px;color:var(--text-3);align-self:center">${d.videos[day]}</span>`;
        }
        h += `<button class="btn" style="padding:3px 8px;font-size:11px" onclick="compileTimelapse('${day}')">${hasVid ? 'Recompile' : 'Compile'}</button>`;
        h += `</div></div>`;
      });
    }
    el.innerHTML = h;
  } catch(e) {}
}

async function compileTimelapse(date) {
  const el = document.getElementById('timelapse-info');
  const orig = el.innerHTML;
  const fps = currentSettings.timelapse_fps || 24;
  el.innerHTML = `<div style="font-size:12px;color:var(--amber)">Compiling ${date} at ${fps}fps...</div>`;
  try {
    const r = await fetch('/timelapse/compile', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({date}),
    });
    const d = await r.json();
    if (d.ok) {
      loadTimelapse();
    } else {
      el.innerHTML = `<div style="font-size:12px;color:var(--red)">${d.error}</div>`;
      setTimeout(loadTimelapse, 3000);
    }
  } catch(e) {
    el.innerHTML = `<div style="font-size:12px;color:var(--red)">Compile failed</div>`;
    setTimeout(loadTimelapse, 3000);
  }
}

function refreshPreview() {
  const img = document.getElementById('preview-img');
  img.style.display = '';
  document.getElementById('preview-placeholder').style.display = 'none';
  img.src = '/preview?t=' + Date.now();
}

async function recordClip() {
  const btn = document.getElementById('record-btn');
  const status = document.getElementById('record-status');
  btn.disabled = true;
  status.textContent = 'Recording...';
  status.style.color = 'var(--amber)';
  try {
    const d = await (await fetch('/record', { method: 'POST' })).json();
    if (d.ok) {
      status.textContent = d.filename;
      status.style.color = 'var(--green)';
      loadClips();
    } else {
      status.textContent = d.error || 'Failed';
      status.style.color = 'var(--red)';
    }
  } catch(e) {
    status.textContent = 'Error';
    status.style.color = 'var(--red)';
  }
  btn.disabled = false;
}

async function refreshWeather() {
  try {
    const d = await (await fetch('/weather')).json();
    document.getElementById('weather-info').textContent = d.weather || d.error || '--';
  } catch(e) {
    document.getElementById('weather-info').textContent = 'Unavailable';
  }
}

async function loadSettings() {
  try {
    const s = await (await fetch('/settings')).json();
    currentSettings = s;
    document.getElementById('set-timelapse-enabled').checked = s.timelapse_enabled;
    document.getElementById('set-timelapse-interval').value = s.timelapse_interval_minutes;
    document.getElementById('set-timelapse-fps').value = s.timelapse_fps;
    document.getElementById('set-clip-length').value = s.clip_length_seconds;
    document.getElementById('set-clip-auto-enabled').checked = s.clip_auto_enabled;
    document.getElementById('set-clip-auto-interval').value = s.clip_auto_interval_minutes;
    document.getElementById('set-preview-refresh').value = s.preview_refresh_seconds;
    document.getElementById('set-preview-interval').value = s.preview_interval_minutes;
    document.getElementById('record-btn-text').textContent = 'Record ' + s.clip_length_seconds + 's';
    document.getElementById('clip-length-label').textContent = s.clip_length_seconds + 's';
  } catch(e) {}
}

async function saveSettings() {
  const btn = document.getElementById('save-settings-btn');
  const status = document.getElementById('settings-status');
  const ns = {
    timelapse_enabled: document.getElementById('set-timelapse-enabled').checked,
    timelapse_interval_minutes: parseInt(document.getElementById('set-timelapse-interval').value) || 15,
    timelapse_fps: parseInt(document.getElementById('set-timelapse-fps').value) || 24,
    clip_length_seconds: parseInt(document.getElementById('set-clip-length').value) || 30,
    clip_auto_enabled: document.getElementById('set-clip-auto-enabled').checked,
    clip_auto_interval_minutes: parseInt(document.getElementById('set-clip-auto-interval').value) || 60,
    preview_refresh_seconds: parseInt(document.getElementById('set-preview-refresh').value) || 5,
    preview_interval_minutes: parseInt(document.getElementById('set-preview-interval').value) || 5,
  };
  btn.disabled = true;
  try {
    const r = await fetch('/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(ns),
    });
    const d = await r.json();
    if (d.ok) {
      status.textContent = 'Saved';
      status.style.color = 'var(--green)';
      currentSettings = d.settings;
      document.getElementById('record-btn-text').textContent = 'Record ' + ns.clip_length_seconds + 's';
      document.getElementById('clip-length-label').textContent = ns.clip_length_seconds + 's';
      setupAutoRefresh();
    } else {
      status.textContent = d.error || 'Failed';
      status.style.color = 'var(--red)';
    }
  } catch(e) {
    status.textContent = 'Error';
    status.style.color = 'var(--red)';
  }
  btn.disabled = false;
  setTimeout(() => { status.textContent = ''; }, 3000);
}

function refreshAll() {
  loadHealth();
  loadEvents();
  loadClips();
  loadTimelapse();
  refreshPreview();
  refreshWeather();
  loadSettings();
}

let previewTimer = null;

function setupAutoRefresh() {
  if (previewTimer) clearInterval(previewTimer);
  const sec = (currentSettings.preview_refresh_seconds || 5) * 1000;
  previewTimer = setInterval(refreshPreview, sec);
}

// Initial load
refreshAll();
// Auto-refresh health/events every 30s, clips every 60s
setInterval(() => { loadHealth(); loadEvents(); }, 30000);
setInterval(loadClips, 60000);
setupAutoRefresh();
</script>
</body>
</html>"""


# --- Healthcheck HTTP server ---
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/":
            self._serve_dashboard()
        elif path == "/health":
            self._serve_json(health_state, healthy_check=True)
        elif path == "/events":
            with event_log_lock:
                self._serve_json(list(event_log))
        elif path == "/preview":
            self._serve_preview()
        elif path == "/live":
            self._serve_live()
        elif path == "/stream":
            self._serve_stream()
        elif path == "/clips":
            clips = list_clips()
            total = clips_total_size()
            self._serve_json({
                "clips": clips,
                "total_size": total,
                "total_size_human": human_size(total),
            })
        elif path.startswith("/clips/"):
            self._serve_clip(path[7:])
        elif path == "/timelapse":
            self._serve_json(get_timelapse_info())
        elif path.startswith("/timelapse/") and path.endswith(".mp4"):
            self._serve_timelapse_video(path[len("/timelapse/"):])
        elif path == "/weather":
            self._serve_weather()
        elif path == "/settings":
            self._serve_json(get_settings())
        else:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "not found"}).encode())

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/record":
            self._handle_record()
        elif path == "/settings":
            self._handle_settings()
        elif path == "/timelapse/compile":
            self._handle_timelapse_compile()
        else:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "not found"}).encode())

    def _serve_dashboard(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(DASHBOARD_HTML.encode())

    def _serve_json(self, data, healthy_check=False):
        if healthy_check:
            healthy = health_state["status"] != "failing"
            code = 200 if healthy else 503
        else:
            code = 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data, default=str).encode())

    def _serve_preview(self):
        if not os.path.isfile(PREVIEW_FILE):
            capture_preview()
        if os.path.isfile(PREVIEW_FILE):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with open(PREVIEW_FILE, "rb") as f:
                self.wfile.write(f.read())
        else:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "no preview available"}).encode())

    def _serve_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=--frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        stream_mjpeg(self.wfile)

    def _serve_live(self):
        capture_live_frame()
        if os.path.isfile(LIVE_FILE):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            with open(LIVE_FILE, "rb") as f:
                self.wfile.write(f.read())
        else:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "live frame unavailable"}).encode())

    def _serve_clip(self, filename):
        filename = os.path.basename(filename)
        filepath = os.path.join(CLIPS_DIR, filename)
        if not os.path.isfile(filepath):
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "clip not found"}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        stat = os.stat(filepath)
        self.send_header("Content-Length", str(stat.st_size))
        self.end_headers()
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _serve_weather(self):
        try:
            weather_text = get_weather()
            self._serve_json({"weather": weather_text})
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode())

    def _serve_timelapse_video(self, filename):
        filename = os.path.basename(filename)
        filepath = os.path.join(TIMELAPSE_DIR, filename)
        if not os.path.isfile(filepath):
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "timelapse video not found"}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        stat = os.stat(filepath)
        self.send_header("Content-Length", str(stat.st_size))
        self.end_headers()
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _handle_timelapse_compile(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            data = json.loads(body) if body else {}
            date_str = data.get("date", datetime.now().strftime("%Y-%m-%d"))
            # Validate date format
            if not all(c in "0123456789-" for c in date_str) or len(date_str) != 10:
                raise ValueError("Invalid date format")
            s = get_settings()
            output, err = compile_timelapse(date_str, fps=s["timelapse_fps"])
            if err:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": err}).encode())
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "file": f"{date_str}.mp4",
                    "size": human_size(os.path.getsize(output)),
                }).encode())
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": str(e)}).encode())

    def _handle_record(self):
        result = {"ok": False, "error": "unknown"}

        def do_record():
            nonlocal result
            fn = record_clip()
            if fn:
                result = {"ok": True, "filename": fn}
            else:
                result = {"ok": False, "error": "recording failed or already in progress"}

        s = get_settings()
        t = threading.Thread(target=do_record)
        t.start()
        t.join(timeout=s["clip_length_seconds"] + 35)
        self.send_response(200 if result.get("ok") else 500)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

    def _handle_settings(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            new_vals = json.loads(body)

            # Validate: only allow known keys
            valid_keys = set(DEFAULT_SETTINGS.keys())
            filtered = {k: v for k, v in new_vals.items() if k in valid_keys}

            update_settings(filtered)

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "settings": get_settings()}).encode())
        except Exception as e:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": str(e)}).encode())

    def log_message(self, format, *args):
        pass


from http.server import ThreadingHTTPServer


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", HEALTH_PORT), HealthHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    log.info("Dashboard & health server listening on port %d", HEALTH_PORT)
    add_event("info", f"Server started on port {HEALTH_PORT}")


# --- Core logic ---
def capture_frame():
    result = subprocess.run(FFMPEG_CMD, capture_output=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()}")
    health_state["camera_status"] = "online"
    # Also copy to preview
    try:
        import shutil
        shutil.copy2(OUTPUT_FILE, PREVIEW_FILE)
        overlay_timestamp(PREVIEW_FILE)
    except Exception:
        pass
    log.info("Frame captured.")


def get_weather():
    url = "https://api.openweathermap.org/data/2.5/weather"
    r = requests.get(url, params={
        "q": WEATHER_CITY,
        "appid": WEATHER_API_KEY,
        "units": "imperial",
    }, timeout=10)
    r.raise_for_status()
    data = r.json()
    temp_f = round(data["main"]["temp"])
    temp_c = round((temp_f - 32) * 5 / 9)
    desc_en = data["weather"][0]["description"].title()
    condition = data["weather"][0]["main"]
    humidity = data["main"]["humidity"]
    # Fetch Lithuanian description
    try:
        r_lt = requests.get(url, params={
            "q": WEATHER_CITY,
            "appid": WEATHER_API_KEY,
            "units": "imperial",
            "lang": "lt",
        }, timeout=10)
        r_lt.raise_for_status()
        desc_lt = r_lt.json()["weather"][0]["description"].title()
    except Exception:
        desc_lt = None
    condition_emojis = {
        "Clear": "\u2600\ufe0f",
        "Clouds": "\u2601\ufe0f",
        "Rain": "\U0001f327\ufe0f",
        "Drizzle": "\U0001f326\ufe0f",
        "Thunderstorm": "\u26c8\ufe0f",
        "Snow": "\U0001f328\ufe0f",
        "Mist": "\U0001f32b\ufe0f",
        "Fog": "\U0001f32b\ufe0f",
        "Haze": "\U0001f32b\ufe0f",
        "Smoke": "\U0001f32b\ufe0f",
        "Dust": "\U0001f32c\ufe0f",
        "Tornado": "\U0001f32a\ufe0f",
    }
    emoji = condition_emojis.get(condition, "\U0001f321\ufe0f")
    desc_part = f"{emoji} {desc_en} / {desc_lt}" if desc_lt else f"{emoji} {desc_en}"
    return f"{WEATHER_CITY} | {temp_f}\u00b0F / {temp_c}\u00b0C | {desc_part} | \U0001f4a7{humidity}%"


def overlay_weather(image_path, weather_text):
    img = Image.open(image_path).convert("RGB")
    draw = ImageDraw.Draw(img)

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 32)
        small_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
    except OSError:
        font = ImageFont.load_default()
        small_font = font

    timestamp = datetime.now().strftime("%B %d, %Y  %I:%M %p")

    banner_height = 80
    banner = Image.new("RGBA", (img.width, banner_height), (0, 0, 0, 160))
    img.paste(banner, (0, img.height - banner_height), banner)

    draw.text((20, img.height - banner_height + 10), weather_text, font=font, fill="white")
    draw.text((20, img.height - banner_height + 48), timestamp, font=small_font, fill=(200, 200, 200))

    img.save(image_path, "JPEG", quality=90)
    log.info("Weather overlay applied.")


def run_job():
    """Single capture-and-overlay cycle."""
    now = datetime.now(timezone.utc).isoformat()
    health_state["last_run"] = now
    health_state["total_runs"] += 1

    try:
        capture_frame()
        weather = get_weather()
        overlay_weather(OUTPUT_FILE, weather)
        health_state["status"] = "healthy"
        health_state["last_success"] = now
        health_state["last_error"] = None
        health_state["consecutive_failures"] = 0
        health_state["next_retry"] = None
        add_event("info", "Run completed successfully")
        log.info("Run completed successfully.")

        # Capture timelapse frame on successful run
        s = get_settings()
        if s["timelapse_enabled"]:
            capture_timelapse_frame()
    except Exception as e:
        health_state["status"] = "failing"
        health_state["last_error"] = str(e)
        health_state["total_failures"] += 1
        health_state["consecutive_failures"] += 1
        retry_minutes = min(30 * health_state["consecutive_failures"], 120)
        health_state["next_retry"] = f"{retry_minutes}m"
        add_event("error", f"Run failed: {e}")
        log.exception("Run failed")


def main():
    global scheduler

    load_settings()
    start_health_server()

    s = get_settings()

    scheduler = BackgroundScheduler()
    scheduler.add_job(run_job, "interval", hours=SCHEDULE_INTERVAL_HOURS,
                      next_run_time=datetime.now(), id="main_job")

    # Timelapse captures
    if s["timelapse_enabled"]:
        scheduler.add_job(capture_timelapse_frame, "interval",
                          minutes=s["timelapse_interval_minutes"], id="timelapse")

    # Refresh preview
    scheduler.add_job(capture_preview, "interval",
                      minutes=s["preview_interval_minutes"], id="preview")

    # Auto clip recording
    if s["clip_auto_enabled"]:
        scheduler.add_job(auto_record_clip, "interval",
                          minutes=s["clip_auto_interval_minutes"], id="auto_clip")

    # Compile yesterday's timelapse at midnight
    def midnight_compile():
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        add_event("info", f"Auto-compiling timelapse for {yesterday}")
        s = get_settings()
        compile_timelapse(yesterday, fps=s["timelapse_fps"])

    scheduler.add_job(midnight_compile, "cron", hour=0, minute=0, id="timelapse_compile")

    scheduler.start()

    log.info("Scheduler started -- capturing every %d hour(s).", SCHEDULE_INTERVAL_HOURS)
    add_event("info", f"Scheduler started, interval={SCHEDULE_INTERVAL_HOURS}h")

    # Graceful shutdown on SIGTERM (docker stop)
    def handle_signal(signum, frame):
        log.info("Shutting down...")
        add_event("info", "Shutdown signal received")
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # Keep main thread alive
    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    main()
