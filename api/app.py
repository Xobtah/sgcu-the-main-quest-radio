"""Radio control REST API.

Bridges HTTP clients (Discord bot, web UI, anything else) and the
LiquidSoap telnet server. Also handles URL ingestion: Spotify/YouTube/
SoundCloud links are downloaded as audio files into /radio/requests
and then enqueued in LiquidSoap's request queue.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# -----------------------------------------------------------------------------
# Configuration (env-driven)
# -----------------------------------------------------------------------------
LS_HOST = os.environ.get("LS_HOST", "liquidsoap")
LS_PORT = int(os.environ.get("LS_PORT", "1234"))

ICECAST_URL = os.environ.get("ICECAST_URL", "http://icecast:8000")
ICECAST_ADMIN_USER = os.environ.get("ICECAST_ADMIN_USER", "admin")
ICECAST_ADMIN_PASS = os.environ.get("ICECAST_ADMIN_PASS", "adminpass")
PUBLIC_ICECAST_URL = os.environ.get("PUBLIC_ICECAST_URL", ICECAST_URL)

REQUESTS_DIR = Path(os.environ.get("REQUESTS_DIR", "/radio/requests"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "/radio/state"))
NOW_PLAYING_FILE = STATE_DIR / "now_playing.json"

REQUESTS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("radio-api")


# =============================================================================
#                   LiquidSoap telnet client
# =============================================================================
class LiquidSoapClient:
    """Thin async telnet client.

    Liquidsoap's telnet protocol is line-based: send a command, read until a line
    containing exactly 'END', then optionally 'quit'. We open one connection per
    command for simplicity and serialize them with a lock.
    """

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._lock = asyncio.Lock()

    async def command(self, cmd: str, timeout: float = 10.0) -> str:
        async with self._lock:
            return await asyncio.wait_for(self._exec(cmd), timeout=timeout)

    async def _exec(self, cmd: str) -> str:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            writer.write((cmd + "\n").encode())
            await writer.drain()
            chunks: list[bytes] = []
            while True:
                line = await reader.readline()
                if not line:
                    break
                if line.strip() == b"END":
                    break
                chunks.append(line)
            # Politely close
            writer.write(b"quit\n")
            try:
                await writer.drain()
            except Exception:
                pass
            return b"".join(chunks).decode(errors="replace").rstrip("\r\n")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


ls = LiquidSoapClient(LS_HOST, LS_PORT)


# =============================================================================
#                   URL download (yt-dlp / spotdl)
# =============================================================================
SPOTIFY_RE = re.compile(r"(?:open\.)?spotify\.com", re.IGNORECASE)
DEEZER_RE = re.compile(r"(?:www\.)?deezer\.com", re.IGNORECASE)
URL_RE = re.compile(r"^https?://", re.IGNORECASE)

AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".webm", ".aac", ".flac", ".wav"}


async def _run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    log.info("exec: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
    )
    out, err = await proc.communicate()
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


async def download_audio(url_or_query: str) -> Path:
    """Download an audio file from a URL (or yt-dlp search query like 'ytsearch1:...').

    Returns the Path of the resulting file inside REQUESTS_DIR.
    Raises HTTPException on failure.
    """
    REQUESTS_DIR.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="dl_", dir=str(REQUESTS_DIR)))

    try:
        if URL_RE.match(url_or_query) and SPOTIFY_RE.search(url_or_query):
            cmd = [
                "spotdl", "download", url_or_query,
                "--output", str(tmpdir / "{artist} - {title}.{output-ext}"),
                "--format", "mp3",
                "--bitrate", "192k",
                "--threads", "2",
            ]
        elif URL_RE.match(url_or_query) and DEEZER_RE.search(url_or_query):
            # Deezer needs an ARL token for direct downloads; instead, extract the
            # title from the page and search YouTube for it.
            title = await _deezer_extract_title(url_or_query)
            log.info("deezer -> youtube search: %s", title)
            return await download_audio(f"ytsearch1:{title}")
        else:
            # yt-dlp covers YouTube, SoundCloud, Bandcamp, generic, and ytsearch:
            cmd = [
                "yt-dlp",
                "-x",
                "--audio-format", "mp3",
                "--audio-quality", "192K",
                "--no-playlist",
                "--max-filesize", "60M",
                "--match-filter", "duration < 1200",  # skip anything over 20 min
                "-o", str(tmpdir / "%(uploader)s - %(title)s.%(ext)s"),
                url_or_query,
            ]

        rc, out, err = await _run(cmd)
        if rc != 0:
            raise HTTPException(
                status_code=400,
                detail=f"download failed (exit {rc}): {(err or out)[-500:]}",
            )

        produced = [p for p in tmpdir.iterdir() if p.suffix.lower() in AUDIO_EXTS]
        if not produced:
            raise HTTPException(status_code=500, detail="no audio file produced by downloader")

        src = produced[0]
        dst = REQUESTS_DIR / src.name
        n = 1
        while dst.exists():
            dst = REQUESTS_DIR / f"{src.stem} ({n}){src.suffix}"
            n += 1
        shutil.move(str(src), str(dst))
        return dst
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def _deezer_extract_title(url: str) -> str:
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        try:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        except Exception as e:
            raise HTTPException(400, f"deezer fetch failed: {e}") from e
    m = re.search(r'<meta property="og:title" content="([^"]+)"', r.text)
    if m:
        return m.group(1).strip()
    m = re.search(r"<title>(.*?)</title>", r.text, re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).split("|")[0].split("-")[0].strip()
    raise HTTPException(400, "could not extract Deezer track title")


# =============================================================================
#                   Models
# =============================================================================
class RequestPayload(BaseModel):
    url: str | None = Field(None, description="Spotify, Deezer, YouTube, SoundCloud, etc.")
    uri: str | None = Field(None, description="Local file path or annotate: URI")


class SearchPayload(BaseModel):
    query: str
    limit: int = 1


# =============================================================================
#                   App
# =============================================================================
@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("Radio API starting (LS=%s:%s, Icecast=%s)", LS_HOST, LS_PORT, ICECAST_URL)
    yield
    log.info("Radio API shutting down")


app = FastAPI(
    title="Radio Control API",
    description="REST control surface for the LiquidSoap web radio.",
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# -----------------------------------------------------------------------------
# Health / status
# -----------------------------------------------------------------------------
@app.get("/api/health")
async def health() -> dict[str, Any]:
    try:
        v = await ls.command("version")
    except Exception as e:
        raise HTTPException(503, f"liquidsoap unreachable: {e}") from e
    return {"status": "ok", "liquidsoap": v.strip()}


@app.get("/api/status")
async def status() -> dict[str, Any]:
    """Aggregate status: now playing + listener count + uptime."""
    out: dict[str, Any] = {}
    try:
        out["now"] = (await now_playing()).get("now")
    except Exception as e:
        out["now_error"] = str(e)
    try:
        out["listeners"] = await listeners()
    except Exception as e:
        out["listeners_error"] = str(e)
    try:
        out["uptime"] = (await ls.command("radio_uptime")).strip()
    except Exception as e:
        out["uptime_error"] = str(e)
    return out


# -----------------------------------------------------------------------------
# Now playing / history
# -----------------------------------------------------------------------------
@app.get("/api/now")
async def now_playing() -> dict[str, Any]:
    if NOW_PLAYING_FILE.exists():
        try:
            return json.loads(NOW_PLAYING_FILE.read_text())
        except Exception:
            pass
    try:
        out = await ls.command("now")
        return json.loads(out) if out.strip().startswith("{") else {"raw": out}
    except Exception:
        return {}


@app.get("/api/history")
async def history(limit: int = 50) -> dict[str, Any]:
    if NOW_PLAYING_FILE.exists():
        try:
            data = json.loads(NOW_PLAYING_FILE.read_text())
            hist = data.get("history", [])
            return {"history": hist[: max(1, min(limit, 100))]}
        except Exception:
            pass
    return {"history": []}


# -----------------------------------------------------------------------------
# Skip
# -----------------------------------------------------------------------------
@app.post("/api/skip")
async def skip() -> dict[str, str]:
    out = await ls.command("skip")
    return {"result": out.strip()}


@app.post("/api/skip/genre")
async def skip_genre() -> dict[str, str]:
    out = await ls.command("skip_genre")
    return {"result": out.strip()}


# -----------------------------------------------------------------------------
# Requests
# -----------------------------------------------------------------------------
@app.post("/api/request")
async def add_request(payload: RequestPayload, _bg: BackgroundTasks) -> dict[str, Any]:
    if not payload.url and not payload.uri:
        raise HTTPException(400, "either 'url' or 'uri' is required")

    if payload.uri:
        # Direct URI (local path or LS-style annotate)
        out = await ls.command(f"requests.push {payload.uri}")
        return {"queued": True, "request_id": out.strip(), "uri": payload.uri}

    # url path: download to /radio/requests then enqueue
    file_path = await download_audio(payload.url)
    out = await ls.command(f"requests.push {file_path}")
    return {
        "queued": True,
        "request_id": out.strip(),
        "file": str(file_path),
        "source_url": payload.url,
    }


@app.post("/api/request/search")
async def request_by_search(payload: SearchPayload) -> dict[str, Any]:
    """Search YouTube via yt-dlp (`ytsearchN:`) and queue the top result."""
    n = max(1, min(payload.limit, 5))
    file_path = await download_audio(f"ytsearch{n}:{payload.query}")
    out = await ls.command(f"requests.push {file_path}")
    return {
        "queued": True,
        "request_id": out.strip(),
        "file": str(file_path),
        "query": payload.query,
    }


@app.get("/api/queue")
async def queue() -> dict[str, Any]:
    out = await ls.command("requests.queue")
    ids = [tok for tok in out.strip().split() if tok]
    items: list[dict[str, Any]] = []
    for rid in ids:
        try:
            meta = await ls.command(f"request.metadata {rid}")
            d = _parse_kv(meta)
            d["_id"] = rid
            items.append(d)
        except Exception:
            items.append({"_id": rid})
    return {"queue": items, "count": len(items)}


@app.delete("/api/queue/{request_id}")
async def remove_from_queue(request_id: str) -> dict[str, str]:
    # `requests.consider` lets you re-prioritize; LS has no first-class "remove from queue".
    # We use `request.trash <id>` if available, else mark consumed.
    out = await ls.command(f"request.trash {request_id}")
    return {"result": out.strip() or "OK"}


# -----------------------------------------------------------------------------
# Listeners (from Icecast admin XML)
# -----------------------------------------------------------------------------
@app.get("/api/listeners")
async def listeners() -> dict[str, Any]:
    auth = (ICECAST_ADMIN_USER, ICECAST_ADMIN_PASS)
    async with httpx.AsyncClient(auth=auth, timeout=5.0) as client:
        r = await client.get(f"{ICECAST_URL}/admin/stats.xml")
    if r.status_code != 200:
        raise HTTPException(502, f"icecast stats failed: HTTP {r.status_code}")

    root = ET.fromstring(r.text)
    sources: list[dict[str, Any]] = []
    for src in root.findall("source"):
        sources.append({
            "mount": src.get("mount"),
            "listeners": int(src.findtext("listeners") or 0),
            "listener_peak": int(src.findtext("listener_peak") or 0),
            "stream_start": src.findtext("stream_start"),
            "title": src.findtext("title"),
            "bitrate": src.findtext("bitrate") or src.findtext("audio_bitrate"),
            "server_name": src.findtext("server_name"),
        })
    total = sum(s["listeners"] for s in sources)
    return {"total": total, "sources": sources}


# -----------------------------------------------------------------------------
# Streams listing (for clients to know where to tune in)
# -----------------------------------------------------------------------------
@app.get("/api/streams")
async def streams() -> dict[str, Any]:
    return {
        "streams": [
            {
                "name": "High Quality",
                "format": "mp3",
                "bitrate": 192,
                "url": f"{PUBLIC_ICECAST_URL.rstrip('/')}/radio.mp3",
                "mount": "/radio.mp3",
            },
            {
                "name": "Low Bandwidth",
                "format": "ogg",
                "bitrate": 96,
                "url": f"{PUBLIC_ICECAST_URL.rstrip('/')}/radio_low.ogg",
                "mount": "/radio_low.ogg",
            },
        ]
    }


# -----------------------------------------------------------------------------
# Reload (after dropping new files into music/jingles/ids)
# -----------------------------------------------------------------------------
@app.post("/api/reload")
async def reload_playlists() -> dict[str, Any]:
    # Each playlist with id=X auto-registers `X.reload` as a telnet server command.
    results: dict[str, str] = {}
    for pl_id in ("music", "jingles", "ids_pl"):
        try:
            results[pl_id] = (await ls.command(f"{pl_id}.reload")).strip() or "OK"
        except Exception as e:
            results[pl_id] = f"ERROR {e}"
    return {"reloaded": results}


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------
def _parse_kv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out
