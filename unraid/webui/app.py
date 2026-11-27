"""Skyscraper Web UI: a small status and control page around the Skyscraper CLI.

It never changes Skyscraper itself; it runs the stock binary per system and parses its output:
  1. gather:   Skyscraper -s screenscraper (only the files that still lack a cover, by default)
  2. generate: Skyscraper -f esde (from the cache; no ScreenScraper requests)

Layout inside the container (set by the Unraid template):
  /roms/<system>/      ROM folders, ES-DE names (read-only)
  /media/<system>/     ES-DE downloaded_media output (covers, screenshots, marquees, ...)
  /config              HOME: .skyscraper/ (cache, artwork.xml), gamelists/<system>/, webui/ (history)

The ScreenScraper login is kept in this process's memory only. For each run it is written to a
0600 file under /dev/shm (RAM), passed with -c, and deleted when the run ends.
"""
import asyncio
import json
import os
import re
import shutil
import time
from collections import deque
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROMS = Path(os.environ.get("ROMS_DIR", "/roms"))
MEDIA = Path(os.environ.get("MEDIA_DIR", "/media"))
HOME = Path(os.environ.get("HOME", "/config"))
SKYDIR = HOME / ".skyscraper"
GAMELISTS = HOME / "gamelists"
STATE_DIR = HOME / "webui"
RUN_DIR = Path(os.environ.get("RUN_DIR", "/dev/shm/skyscraper"))
ETC = Path(os.environ.get("SKYSCRAPER_ETC", "/usr/local/etc/skyscraper"))
THREADS = os.environ.get("SKYSCRAPER_THREADS", "6")
STATIC = Path(__file__).with_name("static")

# ES-DE system folder -> Skyscraper platform, where the names differ. Extend in /config/webui/systems.json.
ALIASES = {
    "genesis": "megadrive", "megadrivejp": "megadrive", "genesiswide": "megadrive",
    "sfc": "snes", "snesna": "snes", "sneshd": "snes", "famicom": "nes",
    "gamecube": "gc", "n3ds": "3ds", "tg16": "pcengine", "tg-cd": "pcenginecd",
    "megacd": "segacd", "megacdjp": "segacd", "sega32xjp": "sega32x", "sega32xna": "sega32x",
    "saturnjp": "saturn", "neogeocdjp": "neogeocd", "fbneo": "fba", "cdimono1": "cdi",
    "colecovision": "coleco", "odyssey2": "videopac", "wonderswan": "wonderswan",
}
# Extra extensions a system's folder holds that Skyscraper's peas.json does not list.
EXTRA_EXT = {"switch": ["*.nsz", "*.xcz"]}
SKIP_SUFFIX = {".txt", ".xml", ".cfg", ".ini", ".db", ".json"}
ESDE_ARTWORK = """<?xml version="1.0" encoding="UTF-8"?>
<!-- ES-DE: raw media only; ES-DE builds its own miximages. Written by the web UI. -->
<artwork>
  <output type="cover" resource="cover"/>
  <output type="screenshot" resource="screenshot"/>
  <output type="marquee" resource="wheel"/>
  <output type="backcover" resource="backcover"/>
  <output type="fanart" resource="fanart"/>
</artwork>
"""
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Creds(BaseModel):
    username: str
    password: str


class ScrapeReq(BaseModel):
    systems: list[str]
    mode: str = "missing"  # missing | all


app = FastAPI(title="Skyscraper Web UI")
state = {
    "creds": None,           # (user, password), memory only
    "quota": None,           # {"remaining": int, "at": ts}
    "anonymous_warning": False,
    "job": None,
    "queue": [],
    "log": deque(maxlen=3000),
    "proc": None,
    "stop": False,
}
_systems_cache = {"at": 0.0, "data": []}
_lock = asyncio.Lock()


def log(line: str):
    state["log"].append(f"{time.strftime('%H:%M:%S')} {line}")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def peas():
    return load_json(SKYDIR / "peas.json", None) or load_json(ETC / "peas.json", {})


def platform_for(system: str, platforms: dict) -> str | None:
    custom = load_json(STATE_DIR / "systems.json", {})
    p = custom.get(system) or ALIASES.get(system) or system
    return p if p in platforms else None


def game_files(system: str, platform: str, platforms: dict) -> list[str]:
    exts = {f.lower().lstrip("*") for f in platforms[platform].get("formats", [])}
    exts |= {".zip", ".7z", ".m3u"} | {e.lstrip("*") for e in EXTRA_EXT.get(system, [])}
    out = []
    try:
        entries = list(os.scandir(ROMS / system))
    except OSError:
        return out
    for e in entries:
        if not e.is_file(follow_symlinks=False):
            continue
        suffix = os.path.splitext(e.name)[1].lower()
        if suffix in SKIP_SUFFIX or suffix not in exts:
            continue
        if system == "switch":  # only base games: TitleID ending in 000 (updates end 800, DLC otherwise)
            m = re.search(r"\[([0-9A-Fa-f]{16})\]", e.name)
            if m and not m.group(1).upper().endswith("000"):
                continue
        out.append(e.name)
    return sorted(out)


def stems_in(folder: Path) -> set[str]:
    try:
        return {os.path.splitext(n)[0] for n in os.listdir(folder)}
    except OSError:
        return set()


def scan_systems() -> list[dict]:
    platforms = peas()
    notfound = load_json(STATE_DIR / "notfound.json", {})
    last = load_json(STATE_DIR / "last_run.json", {})
    rows = []
    for d in sorted(p for p in ROMS.iterdir() if p.is_dir() and not p.is_symlink()):
        system = d.name
        platform = platform_for(system, platforms)
        if not platform:
            continue
        files = game_files(system, platform, platforms)
        if not files:
            continue
        covers = stems_in(MEDIA / system / "covers")
        shots = stems_in(MEDIA / system / "screenshots")
        have = sum(1 for f in files if os.path.splitext(f)[0] in covers)
        rows.append({
            "system": system,
            "platform": platform,
            "games": len(files),
            "covers": have,
            "screenshots": sum(1 for f in files if os.path.splitext(f)[0] in shots),
            "missing": len(files) - have,
            "not_found": len(notfound.get(system, [])),
            "last_run": last.get(system),
        })
    return rows


def systems(refresh=False) -> list[dict]:
    if refresh or time.time() - _systems_cache["at"] > 60:
        _systems_cache["data"] = scan_systems()
        _systems_cache["at"] = time.time()
    return _systems_cache["data"]


def ensure_artwork():
    SKYDIR.mkdir(parents=True, exist_ok=True)
    art = SKYDIR / "artwork.xml"
    if not art.exists() or "Written by the web UI" not in art.read_text(encoding="utf-8", errors="ignore"):
        if art.exists():
            shutil.copy2(art, SKYDIR / "artwork.xml.before-webui")
        art.write_text(ESDE_ARTWORK, encoding="utf-8")


async def run_skyscraper(args: list[str], job: dict) -> int:
    cmd = ["stdbuf", "-oL", "-eL", "Skyscraper", *args]
    log("$ " + " ".join(a if not a.startswith(str(RUN_DIR)) else "<run-config>" for a in cmd[3:]))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    state["proc"] = proc
    async for raw in proc.stdout:
        line = ANSI.sub("", raw.decode("utf-8", errors="replace")).rstrip()
        if not line.strip():
            continue
        parse(line, job)
        if not line.startswith(("Title:", "Platform:", "Release Date:", "Developer:", "Publisher:",
                                "Players:", "Ages:", "Tags:", "Rating", "Cover:", "Screenshot:",
                                "Wheel:", "Marquee:", "Texture:", "Manual:", "Fanart:", "Backcover:",
                                "Video:", "Scraper:", "Description", "'", "Elapsed", "Est.")):
            log(line)
    rc = await proc.wait()
    state["proc"] = None
    return rc


def parse(line: str, job: dict):
    if m := re.match(r"#(\d+)/(\d+)", line):
        job["done"], job["total"] = int(m.group(1)), int(m.group(2))
    if m := re.search(r"Starting scraping run on (\d+) files using (\d+) thread", line):
        job["total"], job["threads"] = int(m.group(1)), int(m.group(2))
    # The generate pass prints "found!" again for every cached game: count only while gathering,
    # and use the generate pass for the "latest covers" strip (the files exist by then).
    if m := re.search(r"---- Game '(.+)' found! :\)", line):
        job["current"] = m.group(1)
        if job["phase"] == "gather":
            job["found"] += 1
        else:
            job["recent"] = ([m.group(1)] + job["recent"])[:12]
    elif job["phase"] == "gather" and (m := re.search(r"---- Game '(.+)' (not found|match .* too low)", line)):
        job["current"] = m.group(1)
        job["not_found"].append({"game": m.group(1), "why": "low match" if "too low" in line else "not found"})
    if m := re.search(r"requests remaining: (\d+)", line):
        state["quota"] = {"remaining": int(m.group(1)), "at": time.time()}
    if m := re.search(r"Est\. time left : (\S+)", line):
        job["eta"] = m.group(1)
    if "anonymous limit" in line or "login error" in line.lower() or "Continuing with unregistered user" in line:
        state["anonymous_warning"] = True
    if "Forcing thread" in line and "to stop" in line:
        job["quota_hit"] = True
    if m := re.search(r"Average search match: (\d+)", line):
        job["avg_match"] = int(m.group(1))


async def process_queue():
    async with _lock:
        while state["queue"] and not state["stop"]:
            system, mode = state["queue"].pop(0)
            await scrape_system(system, mode)
        state["stop"] = False
        systems(refresh=True)


async def scrape_system(system: str, mode: str):
    platforms = peas()
    platform = platform_for(system, platforms)
    files = game_files(system, platform, platforms) if platform else []
    if mode == "missing":
        covers = stems_in(MEDIA / system / "covers")
        files = [f for f in files if os.path.splitext(f)[0] not in covers]
    job = {"system": system, "platform": platform, "mode": mode, "phase": "gather", "total": len(files),
           "done": 0, "found": 0, "not_found": [], "recent": [], "current": "", "eta": "", "threads": None,
           "started": time.time(), "quota_hit": False, "avg_match": None}
    state["job"] = job
    if not files:
        log(f"{system}: nothing to scrape")
        state["job"] = None
        return
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(RUN_DIR, 0o700)
    cfg = RUN_DIR / "config.ini"
    lst = RUN_DIR / f"include-{system}.txt"
    lst.write_text("".join(f"{ROMS / system / f}\n" for f in files), encoding="utf-8")
    extra = ["--addext", " ".join(EXTRA_EXT[system])] if system in EXTRA_EXT else []
    try:
        user, password = state["creds"]
        fd = os.open(cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f'[screenscraper]\nuserCreds="{user}:{password}"\n')
        log(f"== {system} ({platform}): gathering {len(files)} games, mode {mode}")
        await run_skyscraper(["-c", str(cfg), "-p", platform, "-s", "screenscraper", "-t", THREADS,
                              "-i", str(ROMS / system), "--includefrom", str(lst),
                              "--flags", "unattend,nosubdirs,onlymissing", *extra], job)
    finally:
        cfg.unlink(missing_ok=True)
        lst.unlink(missing_ok=True)
    if not state["stop"]:
        job["phase"] = "generate"
        log(f"== {system}: writing ES-DE media and gamelist")
        (GAMELISTS / system).mkdir(parents=True, exist_ok=True)
        await run_skyscraper(["-p", platform, "-f", "esde", "-i", str(ROMS / system),
                              "-g", str(GAMELISTS / system), "-o", str(MEDIA / system),
                              "--flags", "unattend,nosubdirs", *extra], job)
    job["phase"] = "stopped" if state["stop"] else "done"
    job["finished"] = time.time()
    record(job)
    state["job"] = None


def record(job: dict):
    nf = load_json(STATE_DIR / "notfound.json", {})
    nf[job["system"]] = job["not_found"]
    save_json(STATE_DIR / "notfound.json", nf)
    summary = {k: job[k] for k in ("system", "platform", "mode", "phase", "total", "done", "found",
                                   "started", "finished", "quota_hit", "avg_match")}
    summary["not_found"] = len(job["not_found"])
    last = load_json(STATE_DIR / "last_run.json", {})
    last[job["system"]] = summary
    save_json(STATE_DIR / "last_run.json", last)
    hist = load_json(STATE_DIR / "history.json", [])
    save_json(STATE_DIR / "history.json", ([summary] + hist)[:200])


@app.on_event("startup")
async def startup():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    ensure_artwork()
    log("web UI started; set the ScreenScraper login to scrape")


@app.get("/api/status")
async def status():
    job = state["job"]
    return {
        "creds": {"set": state["creds"] is not None, "user": state["creds"][0] if state["creds"] else None},
        "quota": state["quota"],
        "anonymous_warning": state["anonymous_warning"],
        "job": {**job, "not_found": job["not_found"][-50:]} if job else None,
        "queue": [{"system": s, "mode": m} for s, m in state["queue"]],
        "history": load_json(STATE_DIR / "history.json", [])[:25],
        "log": list(state["log"])[-300:],
    }


@app.get("/api/systems")
async def api_systems(refresh: bool = False):
    return await asyncio.to_thread(systems, refresh)


@app.get("/api/notfound/{system}")
async def api_notfound(system: str):
    return load_json(STATE_DIR / "notfound.json", {}).get(system, [])


@app.post("/api/credentials")
async def set_creds(c: Creds):
    if not c.username or not c.password:
        raise HTTPException(400, "username and password required")
    state["creds"] = (c.username, c.password)
    state["anonymous_warning"] = False
    log(f"login set for {c.username} (memory only)")
    return {"ok": True}


@app.delete("/api/credentials")
async def clear_creds():
    state["creds"] = None
    log("login cleared")
    return {"ok": True}


@app.post("/api/scrape")
async def scrape(r: ScrapeReq):
    if state["creds"] is None:
        raise HTTPException(400, "Set the ScreenScraper login first")
    if r.mode not in ("missing", "all"):
        raise HTTPException(400, "mode must be missing or all")
    known = {s["system"] for s in systems()}
    queued = {s for s, _ in state["queue"]} | ({state["job"]["system"]} if state["job"] else set())
    added = [s for s in r.systems if s in known and s not in queued]
    state["queue"] += [(s, r.mode) for s in added]
    if added and not _lock.locked():
        asyncio.create_task(process_queue())
    return {"queued": added}


@app.post("/api/stop")
async def stop():
    state["queue"].clear()
    if state["proc"]:
        state["stop"] = True
        state["proc"].terminate()
    log("stop requested")
    return {"ok": True}


@app.get("/api/cover/{system}/{name}")
async def cover(system: str, name: str):
    folder = (MEDIA / system / "covers").resolve()
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        p = (folder / f"{name}{ext}").resolve()
        if p.parent == folder and p.is_file():
            return FileResponse(p, headers={"Cache-Control": "max-age=86400"})
    raise HTTPException(404)


@app.get("/api/health")
async def health():
    return {"ok": True}


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
