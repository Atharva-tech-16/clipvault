import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field


APP_NAME = "ClipVault"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
TEMP_ROOT = Path(tempfile.gettempdir()) / "clipvault_jobs"
TEMP_ROOT.mkdir(parents=True, exist_ok=True)
JOB_TTL_SECONDS = 1800
SESSION_MAX_AGE = 60 * 60 * 24 * 7  # 7 days

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip() or secrets.token_urlsafe(32)
BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")

SERIALIZER = URLSafeTimedSerializer(SESSION_SECRET, salt="clipvault-session")
STATE_SERIALIZER = URLSafeTimedSerializer(SESSION_SECRET, salt="clipvault-oauth-state")


def _resolution_preset(label: str, height: int) -> dict[str, Any]:
    return {
        "label": label,
        "format": f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b",
        "merge_output_format": "mp4",
        "audio_only": False,
    }


QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    "mp4_best": {
        "label": "Best Possible (Max Resolution + Audio, MP4)",
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "audio_only": False,
    },
    "mp4_2160": _resolution_preset("2160p (4K Ultra HD, MP4)", 2160),
    "mp4_1440": _resolution_preset("1440p (2K QHD, MP4)", 1440),
    "mp4_1080": _resolution_preset("1080p (Full HD, MP4)", 1080),
    "mp4_720": _resolution_preset("720p (HD, MP4)", 720),
    "mp4_480": _resolution_preset("480p (SD, MP4)", 480),
    "mp4_360": _resolution_preset("360p (Data Saver, MP4)", 360),
    "mkv_best": {
        "label": "Original Master Quality (MKV)",
        "format": "bv*+ba/b",
        "merge_output_format": "mkv",
        "audio_only": False,
    },
    "mp4_compat": {
        "label": "Universal Compatible H.264 + AAC (MP4)",
        "format": "bv*[vcodec^=avc]+ba[acodec^=mp4a]/bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b",
        "merge_output_format": "mp4",
        "audio_only": False,
    },
    "mp3_best": {
        "label": "Audio Only (320kbps MP3)",
        "format": "ba/b",
        "merge_output_format": None,
        "audio_only": True,
    },
}

PRESET_OPTIONS_HTML = "\n            ".join(
    f'<option value="{key}">{cfg["label"]}</option>' for key, cfg in QUALITY_PRESETS.items()
)

app = FastAPI(title=f"{APP_NAME} — HD & 4K Video Downloader", docs_url=None, redoc_url=None)
JOBS_LOCK = threading.Lock()
JOBS: dict[str, dict[str, Any]] = {}


def find_ffmpeg_location() -> str | None:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return str(Path(system_ffmpeg).parent)
    local_static = Path(__file__).resolve().parent.parent / "node_modules" / "ffmpeg-static" / "ffmpeg.exe"
    if local_static.is_file():
        return str(local_static.parent)
    return None


def find_cookie_file() -> str | None:
    secret_cookie = Path("/etc/secrets/cookies.txt")
    if secret_cookie.is_file():
        writable_cookie = TEMP_ROOT / "cookies.txt"
        shutil.copyfile(secret_cookie, writable_cookie)
        return str(writable_cookie)
    env_cookies = os.getenv("YOUTUBE_COOKIES", "").strip()
    if env_cookies:
        cookie_path = TEMP_ROOT / "cookies.txt"
        cookie_path.write_text(env_cookies, encoding="utf-8")
        return str(cookie_path)
    return None


FFMPEG_DIR = find_ffmpeg_location()
COOKIE_FILE = find_cookie_file()
PROXY_URL = os.getenv("YOUTUBE_PROXY", "").strip()


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text).strip()


def get_base_url(request: Request) -> str:
    if BASE_URL:
        return BASE_URL
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", "localhost:8080"))
    return f"{proto}://{host}"


def get_current_user(request: Request) -> dict[str, str] | None:
    if os.getenv("DEV_BYPASS_AUTH", "").lower() == "true":
        return {"email": "local@clipvault", "name": "Local User", "picture": ""}
    token = request.cookies.get("cv_session")
    if not token:
        return None
    try:
        data = SERIALIZER.loads(token, max_age=SESSION_MAX_AGE)
        if isinstance(data, dict) and data.get("email"):
            return data
    except (BadSignature, SignatureExpired):
        return None
    return None


def require_user(request: Request) -> dict[str, str]:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in with Google to download videos.")
    return user


def cleanup_old_jobs() -> None:
    now = time.time()
    with JOBS_LOCK:
        expired = [jid for jid, job in JOBS.items() if now - job.get("updated_at", now) > JOB_TTL_SECONDS]
        for jid in expired:
            shutil.rmtree(Path(JOBS[jid]["dir"]), ignore_errors=True)
            del JOBS[jid]


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)
    preset: str = Field(default="mp4_best")


def run_download_job(job_id: str, url: str, preset_key: str) -> None:
    preset = QUALITY_PRESETS[preset_key]
    job_dir = Path(JOBS[job_id]["dir"])

    def update_job(**kwargs: Any) -> None:
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(kwargs)
                JOBS[job_id]["updated_at"] = time.time()

    def progress_hook(data: dict[str, Any]) -> None:
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            pct = (downloaded / total * 100.0) if total > 0 else 0.0
            update_job(
                status="downloading",
                pct=round(min(max(pct, 0.0), 100.0), 1),
                downloaded_bytes=downloaded,
                total_bytes=total,
                speed=data.get("speed") or 0,
                eta=data.get("eta"),
            )
        elif status == "finished":
            update_job(status="processing", pct=100.0)

    ydl_opts: dict[str, Any] = {
        "format": preset["format"],
        "outtmpl": str(job_dir / "%(title)s [%(id)s].%(ext)s"),
        "noplaylist": True,
        "retries": 5,
        "fragment_retries": 5,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [progress_hook],
    }
    if FFMPEG_DIR:
        ydl_opts["ffmpeg_location"] = FFMPEG_DIR
    if COOKIE_FILE:
        ydl_opts["cookiefile"] = COOKIE_FILE
    if PROXY_URL:
        ydl_opts["proxy"] = PROXY_URL
    if preset["merge_output_format"]:
        ydl_opts["merge_output_format"] = preset["merge_output_format"]
    if preset["audio_only"]:
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        ]

    try:
        update_job(status="fetching", pct=0.0)
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info:
                resolution = info.get("resolution") or (
                    f"{info.get('width')}x{info.get('height')}"
                    if info.get("width") and info.get("height")
                    else "Best available"
                )
                update_job(
                    title=info.get("title") or "Untitled video",
                    uploader=info.get("uploader") or info.get("channel") or "",
                    duration=info.get("duration"),
                    resolution=resolution,
                )
            ydl.download([url])

        files = [f for f in job_dir.iterdir() if f.is_file() and not f.name.endswith(".part")]
        if not files:
            raise RuntimeError("Could not process this video. Please try another link or quality.")
        output_file = max(files, key=lambda p: p.stat().st_size)
        update_job(
            status="ready",
            pct=100.0,
            file_path=str(output_file),
            filename=output_file.name,
            file_size=output_file.stat().st_size,
        )
    except Exception as exc:
        msg = strip_ansi(str(exc))
        if "not a bot" in msg.lower() or "sign in to confirm" in msg.lower():
            msg = "This video is temporarily blocked by YouTube's bot check on the server. Please try again later or contact the site owner to refresh server cookies."
        else:
            msg = re.sub(r"yt-dlp", APP_NAME, msg, flags=re.IGNORECASE)
        update_job(status="error", error=msg)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt(request: Request) -> str:
    base = get_base_url(request)
    return f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /auth/\nSitemap: {base}/sitemap.xml\n"


@app.get("/sitemap.xml")
def sitemap_xml(request: Request) -> Response:
    base = get_base_url(request)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{base}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
        "</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/icon.svg")
def pwa_icon() -> Response:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#3b82f6"/><stop offset="100%" stop-color="#06b6d4"/>'
        '</linearGradient></defs>'
        '<rect width="512" height="512" rx="112" fill="url(#g)"/>'
        '<text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle" '
        'fill="#ffffff" font-family="system-ui,sans-serif" font-weight="900" font-size="220">CV</text>'
        "</svg>"
    )
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/manifest.webmanifest")
def pwa_manifest() -> Response:
    manifest = {
        "name": f"{APP_NAME} — HD & 4K Video Downloader",
        "short_name": APP_NAME,
        "description": "Download YouTube videos in 4K, 1080p, 720p, or MP3.",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#070b14",
        "theme_color": "#070b14",
        "orientation": "portrait-primary",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
        ],
    }
    return Response(content=json.dumps(manifest), media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker() -> Response:
    js = (
        "self.addEventListener('install', () => self.skipWaiting());\n"
        "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
        "self.addEventListener('fetch', (e) => {\n"
        "  const url = new URL(e.request.url);\n"
        "  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/auth/')) return;\n"
        "  e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));\n"
        "});\n"
    )
    return Response(content=js, media_type="application/javascript")


@app.get("/auth/login")
def auth_login(request: Request) -> Response:
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Google Sign-In is not configured yet. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.",
        )
    base = get_base_url(request)
    redirect_uri = f"{base}/auth/callback"
    state = secrets.token_urlsafe(24)
    signed_state = STATE_SERIALIZER.dumps(state)
    params = urlencode(
        {
            "client_id": GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
    )
    resp = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}", status_code=302)
    resp.set_cookie(
        "cv_oauth_state",
        signed_state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=base.startswith("https://"),
    )
    return resp


@app.get("/auth/callback")
async def auth_callback(request: Request, code: str = "", state: str = "", error: str = "") -> Response:
    if error:
        return RedirectResponse("/?auth_error=" + urlencode({"e": error})[2:], status_code=302)

    signed_state = request.cookies.get("cv_oauth_state", "")
    try:
        expected_state = STATE_SERIALIZER.loads(signed_state, max_age=600)
    except (BadSignature, SignatureExpired):
        raise HTTPException(status_code=400, detail="Invalid or expired sign-in state. Please try again.")

    if not code or state != expected_state:
        raise HTTPException(status_code=400, detail="Invalid OAuth callback parameters.")

    base = get_base_url(request)
    redirect_uri = f"{base}/auth/callback"

    async with httpx.AsyncClient(timeout=15.0) as client:
        token_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if token_res.status_code != 200:
            raise HTTPException(status_code=401, detail="Failed to authenticate with Google.")
        access_token = token_res.json().get("access_token")
        if not access_token:
            raise HTTPException(status_code=401, detail="Missing access token from Google.")

        user_res = await client.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if user_res.status_code != 200:
            raise HTTPException(status_code=401, detail="Failed to fetch Google user profile.")
        profile = user_res.json()

    user_payload = {
        "email": profile.get("email", ""),
        "name": profile.get("name") or profile.get("email", "User"),
        "picture": profile.get("picture", ""),
    }
    session_token = SERIALIZER.dumps(user_payload)
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie("cv_oauth_state")
    resp.set_cookie(
        "cv_session",
        session_token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=base.startswith("https://"),
    )
    return resp


@app.get("/auth/logout")
def auth_logout() -> Response:
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie("cv_session")
    return resp


@app.get("/api/me")
def api_me(request: Request) -> dict[str, Any]:
    user = get_current_user(request)
    oauth_configured = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
    return {"authenticated": bool(user), "user": user, "oauth_configured": oauth_configured}


@app.post("/api/download")
def start_download(req: DownloadRequest, request: Request) -> dict[str, str]:
    user = require_user(request)
    cleanup_old_jobs()
    url = req.url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Please enter a valid http:// or https:// URL.")
    if req.preset not in QUALITY_PRESETS:
        raise HTTPException(status_code=400, detail="Invalid quality preset.")

    job_id = uuid.uuid4().hex
    job_dir = TEMP_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "user_email": user["email"],
            "dir": str(job_dir),
            "status": "queued",
            "pct": 0.0,
            "title": "Fetching video info...",
            "uploader": "",
            "duration": None,
            "resolution": "",
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "speed": 0,
            "eta": None,
            "filename": None,
            "file_path": None,
            "file_size": 0,
            "error": None,
            "updated_at": time.time(),
        }

    thread = threading.Thread(target=run_download_job, args=(job_id, url, req.preset), daemon=True)
    thread.start()
    return {"job_id": job_id}


@app.get("/api/progress/{job_id}")
def get_progress(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.get("user_email") != user["email"]:
            raise HTTPException(status_code=404, detail="Job not found or expired.")
        return {k: v for k, v in job.items() if k not in ("dir", "file_path", "user_email")}


@app.get("/api/file/{job_id}")
def download_file(job_id: str, request: Request, background_tasks: BackgroundTasks) -> FileResponse:
    user = require_user(request)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.get("user_email") != user["email"] or job.get("status") != "ready" or not job.get("file_path"):
            raise HTTPException(status_code=404, detail="File not ready.")
        file_path = Path(job["file_path"])
        filename = job["filename"] or file_path.name
        job_dir = Path(job["dir"])

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File no longer exists.")

    def _cleanup() -> None:
        shutil.rmtree(job_dir, ignore_errors=True)
        with JOBS_LOCK:
            JOBS.pop(job_id, None)

    background_tasks.add_task(_cleanup)
    return FileResponse(path=str(file_path), filename=filename, media_type="application/octet-stream")


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ClipVault — Fast 4K &amp; HD YouTube Video Downloader</title>
  <meta name="description" content="Download YouTube videos in 4K, 1440p, 1080p Full HD, 720p, or crisp 320kbps MP3 audio in seconds. Sign in with Google and save high-quality videos fast." />
  <meta name="keywords" content="youtube video downloader, 4k video downloader, 1080p mp4 downloader, youtube to mp3, hd video saver" />
  <meta name="robots" content="index, follow" />
  <meta name="theme-color" content="#070b14" />
  <meta name="mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <link rel="icon" href="/icon.svg" type="image/svg+xml" />
  <link rel="apple-touch-icon" href="/icon.svg" />
  <link rel="canonical" href="__BASE_URL__/" />
  <meta property="og:title" content="ClipVault — Fast 4K &amp; HD YouTube Video Downloader" />
  <meta property="og:description" content="Paste any YouTube link, choose 4K, 1080p, 720p, or MP3, and download instantly with Google Sign-In." />
  <meta property="og:type" content="website" />
  <meta property="og:url" content="__BASE_URL__/" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="ClipVault — Fast 4K &amp; HD YouTube Video Downloader" />
  <meta name="twitter:description" content="Download YouTube videos in up to 4K Ultra HD MP4 or 320kbps MP3." />
  <script type="application/ld+json">__JSON_LD__</script>
  <style>
    :root {
      --bg: #070b14;
      --bg-glow: radial-gradient(circle at 50% -10%, rgba(59, 130, 246, 0.22), transparent 55%);
      --card: rgba(17, 24, 39, 0.84);
      --input: #0b1120;
      --border: rgba(148, 163, 184, 0.16);
      --fg: #f8fafc;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --accent-h: #2563eb;
      --ok: #22c55e;
      --err: #f87171;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      background: var(--bg);
      background-image: var(--bg-glow);
      color: var(--fg);
      font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      line-height: 1.55;
    }
    .container { max-width: 960px; margin: 0 auto; padding: 0 20px; }
    nav {
      display: flex; align-items: center; justify-content: space-between;
      padding: 18px 0; border-bottom: 1px solid var(--border);
    }
    .brand {
      display: flex; align-items: center; gap: 10px;
      font-weight: 800; font-size: 1.2rem; letter-spacing: -0.02em; text-decoration: none; color: var(--fg);
    }
    .logo-badge {
      width: 32px; height: 32px; border-radius: 9px;
      background: linear-gradient(135deg, #3b82f6, #06b6d4);
      display: grid; place-items: center; font-weight: 900; color: #fff; font-size: 0.95rem;
    }
    .user-pill {
      display: flex; align-items: center; gap: 10px;
      background: rgba(30, 41, 59, 0.7); border: 1px solid var(--border);
      padding: 6px 12px; border-radius: 999px; font-size: 0.88rem;
    }
    .user-pill img { width: 24px; height: 24px; border-radius: 50%; object-fit: cover; }
    .btn-google {
      display: inline-flex; align-items: center; gap: 10px;
      background: #ffffff; color: #0f172a; font-weight: 600; font-size: 0.92rem;
      padding: 9px 16px; border-radius: 9px; text-decoration: none; border: 0; cursor: pointer;
      transition: transform 0.12s, opacity 0.12s;
    }
    .btn-google:hover { opacity: 0.94; transform: translateY(-1px); }
    .btn-ghost {
      color: var(--muted); text-decoration: none; font-size: 0.85rem; margin-left: 6px;
    }
    .btn-ghost:hover { color: var(--fg); }

    .hero { text-align: center; padding: 54px 0 28px; }
    .pill-tag {
      display: inline-block; font-size: 0.78rem; font-weight: 600; color: #60a5fa;
      background: rgba(59, 130, 246, 0.12); border: 1px solid rgba(59, 130, 246, 0.28);
      padding: 4px 12px; border-radius: 999px; margin-bottom: 14px;
    }
    h1 {
      margin: 0 auto 12px; max-width: 680px;
      font-size: clamp(2rem, 4.4vw, 3rem); line-height: 1.12; letter-spacing: -0.03em;
    }
    .hero p { margin: 0 auto; max-width: 580px; color: var(--muted); font-size: 1.05rem; }

    .app-card {
      max-width: 720px; margin: 28px auto 0;
      background: var(--card); backdrop-filter: blur(14px);
      border: 1px solid var(--border); border-radius: 18px; padding: 24px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
    }
    label { display: block; font-size: 0.88rem; font-weight: 600; margin-bottom: 6px; color: #cbd5e1; }
    .row { display: flex; gap: 10px; margin-bottom: 16px; }
    input[type="url"], select {
      width: 100%; background: var(--input); color: var(--fg);
      border: 1px solid var(--border); border-radius: 10px;
      padding: 12px 14px; font-size: 0.98rem; outline: none;
    }
    input[type="url"]:focus, select:focus { border-color: var(--accent); }
    .btn-sec {
      background: #1e293b; color: var(--fg); border: 1px solid var(--border);
      border-radius: 10px; padding: 0 16px; font-weight: 600; cursor: pointer; white-space: nowrap;
    }
    .btn-sec:hover { background: #334155; }
    .btn-primary {
      width: 100%; margin-top: 14px; border: 0; border-radius: 10px;
      padding: 13px 18px; font-size: 1rem; font-weight: 700; cursor: pointer;
      background: linear-gradient(135deg, var(--accent), #2563eb); color: #fff;
      transition: opacity 0.15s;
    }
    .btn-primary:hover:not(:disabled) { opacity: 0.93; }
    .btn-primary:disabled { opacity: 0.55; cursor: not-allowed; }

    .signin-gate {
      text-align: center; padding: 14px 10px 4px;
      border-top: 1px solid var(--border); margin-top: 16px;
    }
    .signin-gate p { color: var(--muted); font-size: 0.92rem; margin: 0 0 12px; }

    .progress-wrap { display: none; margin-top: 18px; padding-top: 18px; border-top: 1px solid var(--border); }
    .progress-wrap.active { display: block; }
    .bar-bg {
      width: 100%; height: 11px; background: var(--input);
      border-radius: 999px; overflow: hidden; margin: 10px 0 8px; border: 1px solid var(--border);
    }
    .bar-fill { height: 100%; width: 0%; background: linear-gradient(90deg, #3b82f6, #06b6d4); transition: width 0.25s; }
    .meta { color: var(--muted); font-size: 0.86rem; overflow-wrap: anywhere; word-break: break-word; }
    .stats { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: 0.86rem; color: var(--muted); }
    .error { color: var(--err); margin-top: 10px; font-size: 0.9rem; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; }
    #vidTitle { overflow-wrap: anywhere; word-break: break-word; }
    .save-link {
      display: none; margin-top: 12px; text-align: center; text-decoration: none;
      background: var(--ok); color: #052e16; font-weight: 700; padding: 11px 16px; border-radius: 10px;
    }

    .features {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 16px; margin: 56px 0 40px;
    }
    .feat {
      background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 20px;
    }
    .feat h3 { margin: 0 0 6px; font-size: 1.02rem; }
    .feat p { margin: 0; color: var(--muted); font-size: 0.9rem; }

    .faq { max-width: 720px; margin: 0 auto 56px; }
    .faq h2 { text-align: center; font-size: 1.5rem; margin-bottom: 18px; }
    .faq details {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 14px 18px; margin-bottom: 10px;
    }
    .faq summary { cursor: pointer; font-weight: 600; }
    .faq p { color: var(--muted); font-size: 0.92rem; margin: 8px 0 0; }

    footer {
      border-top: 1px solid var(--border); padding: 22px 0 34px;
      text-align: center; color: var(--muted); font-size: 0.85rem;
    }
    @media (max-width: 600px) {
      .container { padding: 0 14px; }
      nav { flex-wrap: wrap; gap: 10px; padding: 14px 0; }
      .user-pill { max-width: 100%; font-size: 0.82rem; padding: 5px 10px; }
      .hero { padding: 24px 0 16px; }
      .hero p { font-size: 0.95rem; }
      .app-card { padding: 16px 14px; margin-top: 20px; border-radius: 14px; }
      .row { flex-direction: column; gap: 8px; }
      input[type="url"], select, .btn-primary, .btn-sec { font-size: 16px; min-height: 46px; }
      .btn-sec { padding: 10px 16px; width: 100%; }
      .features { margin: 36px 0 28px; }
    }
  </style>
</head>
<body>
  <div class="container">
    <nav>
      <a class="brand" href="/">
        <span class="logo-badge">CV</span>
        <span>ClipVault</span>
      </a>
      <div style="display:flex;align-items:center;gap:10px;">
        <button id="installBtn" class="btn-sec" type="button" style="display:none;padding:8px 12px;font-size:0.85rem;" onclick="installApp()">Install App</button>
        <div id="navAuth">__NAV_AUTH__</div>
      </div>
    </nav>

    <main>
      <section class="hero">
        <span class="pill-tag">4K • 1440p • 1080p • MP3</span>
        <h1>Download YouTube Videos in Crystal-Clear Quality</h1>
        <p>Paste a YouTube link, pick your exact resolution up to 4K Ultra HD, and save straight to your device.</p>

        <div class="app-card">
          <label for="url">YouTube Video Link</label>
          <div class="row">
            <input id="url" type="url" placeholder="https://www.youtube.com/watch?v=..." autocomplete="off" />
            <button class="btn-sec" type="button" onclick="pasteUrl()">Paste</button>
          </div>

          <label for="preset">Download Quality</label>
          <select id="preset">
            __PRESET_OPTIONS__
          </select>

          <div id="actionArea">__ACTION_AREA__</div>
          <div id="errBox" class="error"></div>

          <div id="progCard" class="progress-wrap">
            <div id="vidTitle" style="font-weight:700;">Preparing...</div>
            <div id="vidMeta" class="meta"></div>
            <div class="bar-bg"><div id="barFill" class="bar-fill"></div></div>
            <div class="stats">
              <span id="statusText">Starting...</span>
              <span id="statsText"></span>
            </div>
            <a id="saveLink" class="save-link" href="#">Save File</a>
          </div>
        </div>
      </section>

      <section class="features" aria-label="Features">
        <article class="feat">
          <h3>Up to 4K Ultra HD</h3>
          <p>Choose Best Available, 2160p, 1440p, 1080p Full HD, 720p, 480p, or 360p MP4 with synchronized audio.</p>
        </article>
        <article class="feat">
          <h3>320kbps MP3 Audio</h3>
          <p>Extract clean, high-bitrate MP3 audio tracks from music videos, podcasts, and lectures in one click.</p>
        </article>
        <article class="feat">
          <h3>Google Sign-In Protected</h3>
          <p>Fast one-tap Google authentication keeps downloads private, abuse-free, and reliable for real users.</p>
        </article>
      </section>

      <section class="faq" aria-label="Frequently Asked Questions">
        <h2>Frequently Asked Questions</h2>
        <details>
          <summary>What video resolutions are supported?</summary>
          <p>ClipVault supports 4K (2160p), 2K (1440p), Full HD (1080p), HD (720p), 480p, 360p MP4, original MKV, and 320kbps MP3 audio.</p>
        </details>
        <details>
          <summary>Why do I need to sign in with Google?</summary>
          <p>Google Sign-In prevents automated bot abuse so real users get fast, reliable downloads without captchas.</p>
        </details>
        <details>
          <summary>Are my downloaded files stored on the server?</summary>
          <p>No. Files are processed temporarily for your active download and automatically deleted immediately after delivery.</p>
        </details>
      </section>
    </main>

    <footer>
      &copy; 2026 ClipVault. For personal and authorized content use only.
    </footer>
  </div>

  <script>
    let deferredPrompt = null;
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      deferredPrompt = e;
      const btn = document.getElementById("installBtn");
      if (btn) btn.style.display = "inline-block";
    });
    async function installApp() {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      await deferredPrompt.userChoice;
      deferredPrompt = null;
      document.getElementById("installBtn").style.display = "none";
    }
    let pollTimer = null;
    function fmtBytes(n) {
      if (!n || n <= 0) return "—";
      const u = ["B", "KB", "MB", "GB"];
      let v = n, i = 0;
      while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
      return v.toFixed(1) + " " + u[i];
    }
    async function pasteUrl() {
      try {
        const text = await navigator.clipboard.readText();
        if (text) document.getElementById("url").value = text.trim();
      } catch (_) {}
    }
    async function startDownload() {
      const url = document.getElementById("url").value.trim();
      const preset = document.getElementById("preset").value;
      const errBox = document.getElementById("errBox");
      const btn = document.getElementById("goBtn");
      const saveLink = document.getElementById("saveLink");
      errBox.textContent = "";
      saveLink.style.display = "none";
      if (!url) { errBox.textContent = "Please paste a video URL first."; return; }

      btn.disabled = true;
      document.getElementById("progCard").classList.add("active");
      document.getElementById("vidTitle").textContent = "Fetching video info...";
      document.getElementById("vidMeta").textContent = url;
      document.getElementById("barFill").style.width = "0%";
      document.getElementById("statusText").textContent = "Starting...";
      document.getElementById("statsText").textContent = "";

      try {
        const res = await fetch("/api/download", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, preset }),
        });
        const data = await res.json();
        if (res.status === 401) {
          window.location.href = "/auth/login";
          return;
        }
        if (!res.ok) throw new Error(data.detail || "Failed to start download.");
        pollProgress(data.job_id);
      } catch (e) {
        errBox.textContent = e.message;
        btn.disabled = false;
      }
    }
    function pollProgress(jobId) {
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        try {
          const res = await fetch(`/api/progress/${jobId}`);
          const job = await res.json();
          if (!res.ok) throw new Error(job.detail || "Status check failed.");

          if (job.title) document.getElementById("vidTitle").textContent = job.title;
          const metaParts = [job.uploader, job.resolution].filter(Boolean);
          if (metaParts.length) document.getElementById("vidMeta").textContent = metaParts.join("  •  ");

          document.getElementById("barFill").style.width = `${job.pct || 0}%`;

          if (job.status === "downloading") {
            document.getElementById("statusText").textContent = `Downloading... ${job.pct}%`;
            const spd = job.speed ? `${fmtBytes(job.speed)}/s` : "—";
            const eta = job.eta != null ? `ETA ${job.eta}s` : "";
            document.getElementById("statsText").textContent =
              `${fmtBytes(job.downloaded_bytes)} / ${fmtBytes(job.total_bytes)}  •  ${spd}  ${eta}`;
          } else if (job.status === "processing") {
            document.getElementById("statusText").textContent = "Merging video & audio...";
          } else if (job.status === "ready") {
            clearInterval(pollTimer);
            document.getElementById("statusText").textContent = "Ready! Starting browser download...";
            document.getElementById("statsText").textContent = fmtBytes(job.file_size);
            const saveLink = document.getElementById("saveLink");
            saveLink.href = `/api/file/${jobId}`;
            saveLink.textContent = `Download ${job.filename || "Video"}`;
            saveLink.style.display = "block";
            document.getElementById("goBtn").disabled = false;
            window.location.href = `/api/file/${jobId}`;
          } else if (job.status === "error") {
            clearInterval(pollTimer);
            document.getElementById("statusText").textContent = "Failed";
            document.getElementById("errBox").textContent = job.error || "Download failed.";
            document.getElementById("goBtn").disabled = false;
          }
        } catch (e) {
          clearInterval(pollTimer);
          document.getElementById("errBox").textContent = e.message;
          document.getElementById("goBtn").disabled = false;
        }
      }, 500);
    }
  </script>
</body>
</html>
"""

GOOGLE_SVG = (
    '<svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true">'
    '<path fill="#4285F4" d="M23.7 12.3c0-.8-.1-1.6-.2-2.3H12v4.5h6.6c-.3 1.5-1.1 2.8-2.4 3.6v3h3.9c2.3-2.1 3.6-5.2 3.6-8.8z"/>'
    '<path fill="#34A853" d="M12 24c3.2 0 6-1.1 8-3l-3.9-3c-1.1.7-2.5 1.2-4.1 1.2-3.1 0-5.8-2.1-6.7-5H1.3v3.1C3.3 21.3 7.3 24 12 24z"/>'
    '<path fill="#FBBC05" d="M5.3 14.2c-.2-.7-.4-1.5-.4-2.2s.1-1.5.4-2.2V6.7H1.3C.5 8.3 0 10.1 0 12s.5 3.7 1.3 5.3l4-3.1z"/>'
    '<path fill="#EA4335" d="M12 4.8c1.8 0 3.4.6 4.6 1.8l3.5-3.5C18 1.1 15.2 0 12 0 7.3 0 3.3 2.7 1.3 6.7l4 3.1c.9-2.9 3.6-5 6.7-5z"/>'
    "</svg>"
)


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> str:
    user = get_current_user(request)
    base = get_base_url(request)
    json_ld = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "WebApplication",
            "name": APP_NAME,
            "url": base + "/",
            "applicationCategory": "MultimediaApplication",
            "operatingSystem": "All",
            "description": "Download YouTube videos in 4K, 1440p, 1080p, 720p, or MP3.",
        }
    )

    if user:
        avatar = f'<img src="{user["picture"]}" alt="" />' if user.get("picture") else ""
        nav_auth = (
            f'<div class="user-pill">{avatar}<span>{user["name"]}</span>'
            '<a class="btn-ghost" href="/auth/logout">Sign out</a></div>'
        )
        action_area = (
            '<button id="goBtn" class="btn-primary" type="button" onclick="startDownload()">'
            "Download Video</button>"
        )
    else:
        nav_auth = f'<a class="btn-google" href="/auth/login">{GOOGLE_SVG}<span>Sign in with Google</span></a>'
        action_area = (
            '<div class="signin-gate">'
            "<p>Sign in with your Google account to unlock instant 4K &amp; HD downloads.</p>"
            f'<a class="btn-google" href="/auth/login">{GOOGLE_SVG}<span>Continue with Google</span></a>'
            "</div>"
        )

    return (
        HTML_TEMPLATE.replace("__BASE_URL__", base)
        .replace("__JSON_LD__", json_ld)
        .replace("__NAV_AUTH__", nav_auth)
        .replace("__PRESET_OPTIONS__", PRESET_OPTIONS_HTML)
        .replace("__ACTION_AREA__", action_area)
    )
