"""Skyscraper Web UI: a small status and control page around the Skyscraper CLI.

It never changes Skyscraper itself; it runs the stock binary and parses its output.
Per system, a scrape task runs:
  1. gather:   Skyscraper -s screenscraper (only the files that still lack a cover, by default).
               ScreenScraper matches by checksum first and falls back to the file name.
  2. retry:    for games not found, one Skyscraper run per game with --query <cleaned-up name>
               (e.g. "Disney's Toy Story (USA)" -> "Toy Story").
  3. generate: Skyscraper -f esde from the cache (no ScreenScraper requests), skipping games
               marked wrong.
A fix task re-scrapes one game with a user-given --query (a name or gameid=<ScreenScraper id>)
and --refresh, which replaces whatever the cache held for it.

Layout inside the container (set by the Unraid template):
  /roms/<system>/      ROM folders, ES-DE names (read-only)
  /media/<system>/     ES-DE downloaded_media output (covers, screenshots, marquees, ...)
  /config              HOME: .skyscraper/ (cache, artwork.xml), gamelists/<system>/, webui/ (state)

The ScreenScraper login is kept in this process's memory only. For each task it is written to a
0600 file under /dev/shm (RAM), passed with -c, and deleted when the task ends.
"""
import asyncio
import difflib
import json
import os
import re
import shutil
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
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
REVIEW_THRESHOLD = 0.6   # title similarity below this is listed under "Check matches"
MAX_RETRIES = 3          # cleaned-up names tried per not-found game

# ES-DE system folder -> Skyscraper platform, where the names differ. Extend in /config/webui/systems.json.
ALIASES = {
    "genesis": "megadrive", "megadrivejp": "megadrive", "genesiswide": "megadrive",
    "sfc": "snes", "snesna": "snes", "sneshd": "snes", "famicom": "nes",
    "gamecube": "gc", "n3ds": "3ds", "tg16": "pcengine", "tg-cd": "pcenginecd",
    "megacd": "segacd", "megacdjp": "segacd", "sega32xjp": "sega32x", "sega32xna": "sega32x",
    "saturnjp": "saturn", "neogeocdjp": "neogeocd", "fbneo": "fba", "cdimono1": "cdi",
    "colecovision": "coleco", "odyssey2": "videopac",
}
# Extra extensions a system's folder holds that Skyscraper's peas.json does not list.
EXTRA_EXT = {"switch": ["*.nsz", "*.xcz"]}
SKIP_SUFFIX = {".txt", ".xml", ".cfg", ".ini", ".db", ".json"}
MEDIA_SUBDIRS = ["covers", "screenshots", "marquees", "backcovers", "fanart", "titlescreens",
                 "3dboxes", "physicalmedia", "miximages", "manuals", "videos"]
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
TAGS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
PREFIXES = ("disney's ", "disneys ", "the ", "walt disney's ", "marvel's ", "tom clancy's ", "sid meier's ")
# TOSEC / GoodTools / scene version tokens left after the tags: "Rev PRG0", "Rev 1.1", "Rev A", "v1.0",
# "v1.1SUB", and a copy number after a version at the very end ("La Pucelle Ragnarok v1.1 2").
VERSION = re.compile(r"\s+(rev\s+(prg)?[0-9a-z]+(\.\d+)?|v\d+(\.\d+)*[a-z]*(\s+\d$)?)(?=$|[\s,])", re.I)
# Scene-style names without brackets: "Metal Gear Acid USA", "AFL Challenge EUR", "FIFA 14 USA PSN",
# "Last Ranker ep ULJM", "... English", "Digimon World Re Digitize SUB" (only at the end of the name).
TRAILING = re.compile(r"(\s+(usa|eur|europe|jpn|jap|japan|psn|english|eng|sub|ep|ul[eju][sm]|uc[eu]s|np[eu][hz]))+$", re.I)
# TOSEC moves articles to the end of the title part: "Legend of Zelda, The" / "Simpsons, The - Bart vs. ..."
ARTICLE = re.compile(r"^(.*?),\s*(the|a|an)(?=$|\s+-\s+|:)", re.I)
# Names that went through a URL encoder once: "[0100C11012C68000][v131072][US]" became
# "5B0100C11012C680005D5Bv1310725D5BUS5D", often with a site tag such as "(rpgonly.com)" after it.
URL_BRACKETS = re.compile(r"\s*5B.*5D")
EDITION = re.compile(r"\b(gold|limited|special|collector'?s|deluxe|game of the year|goty|platinum)\s+edition\b", re.I)


class Creds(BaseModel):
    username: str
    password: str


class ScrapeReq(BaseModel):
    systems: list[str]
    mode: str = "missing"  # missing | all | refresh (all games, fresh data from ScreenScraper)


class FixReq(BaseModel):
    system: str
    file: str
    query: str  # a game name, or gameid=<id> / romnom=<name> / crc=|md5=|sha1=<hash>


class MarkReq(BaseModel):
    system: str
    file: str
    verdict: str  # ok | wrong


app = FastAPI(title="Skyscraper Web UI")
state = {
    "creds": None,           # (user, password), memory only
    "quota": None,           # {"remaining": int, "at": ts}
    "anonymous_warning": False,
    "job": None,
    "queue": [],             # tasks: {"kind": "scrape", system, mode} | {"kind": "fix", system, file, query}
    "log": deque(maxlen=5000),
    "proc": None,
    "stop": False,
}
_systems_cache = {"at": 0.0, "data": []}
_lock = asyncio.Lock()


# ---------- helpers ----------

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


def stem(name: str) -> str:
    return os.path.splitext(name)[0]


def stems_in(folder: Path) -> set[str]:
    try:
        return {stem(n) for n in os.listdir(folder)}
    except OSError:
        return set()


def marks(system: str) -> dict:
    """Per-game verdicts from Check matches: {file: "ok" | "wrong"}."""
    return load_json(STATE_DIR / "marks.json", {}).get(system, {})


def set_mark(system: str, file: str, verdict: str | None):
    data = load_json(STATE_DIR / "marks.json", {})
    sysmarks = data.setdefault(system, {})
    if verdict:
        sysmarks[file] = verdict
    else:
        sysmarks.pop(file, None)
    save_json(STATE_DIR / "marks.json", data)


def notfound_list(system: str) -> list:
    return load_json(STATE_DIR / "notfound.json", {}).get(system, [])


def set_notfound(system: str, items: list):
    data = load_json(STATE_DIR / "notfound.json", {})
    data[system] = items
    save_json(STATE_DIR / "notfound.json", data)


def clean_title(stem: str) -> str:
    """Filename stem -> plain title: tags, version tokens and a trailing ', The' fixed."""
    s = TRAILING.sub("", VERSION.sub("", TAGS.sub("", URL_BRACKETS.sub("", stem))).strip())
    m = ARTICLE.match(s)
    if m:
        s = f"{m.group(2).capitalize()} {m.group(1)}{s[m.end():]}"
    return re.sub(r"\s{2,}", " ", s).strip()


def norm_title(s: str) -> str:
    s = TRAILING.sub("", VERSION.sub("", TAGS.sub("", URL_BRACKETS.sub("", s))).strip()).lower().replace("&", "and")
    for p in PREFIXES:
        if s.startswith(p):
            s = s[len(p):]
    s = re.sub(r",\s*the\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def similarity(a: str, b: str) -> float:
    a, b = norm_title(a), norm_title(b)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return max(0.75, difflib.SequenceMatcher(None, a, b).ratio())
    return difflib.SequenceMatcher(None, a, b).ratio()


def retry_names(file_stem: str) -> list[str]:
    """Cleaned-up name queries for a game ScreenScraper did not find by checksum or file name."""
    base = clean_title(file_stem)
    cands = []

    def add(s):
        s = re.sub(r"\s{2,}", " ", s).strip(" -:,")
        if s and s.lower() != file_stem.lower() and s not in cands:
            cands.append(s)

    no_prefix = base
    for p in PREFIXES:
        if no_prefix.lower().startswith(p):
            no_prefix = no_prefix[len(p):]
    no_edition = EDITION.sub("", no_prefix)
    add(base)
    add(no_prefix)
    add(no_edition)
    add(no_edition.replace(" - ", ": "))
    if " - " in no_edition:
        add(no_edition.split(" - ")[0])
    return cands[:MAX_RETRIES]


def scan_systems() -> list[dict]:
    platforms = peas()
    nf_all = load_json(STATE_DIR / "notfound.json", {})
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
        wrong = {f for f, v in marks(system).items() if v == "wrong"}
        have = sum(1 for f in files if stem(f) in covers)
        rows.append({
            "system": system,
            "platform": platform,
            "games": len(files),
            "covers": have,
            "screenshots": sum(1 for f in files if stem(f) in shots),
            "missing": len(files) - have,
            "not_found": len(nf_all.get(system, [])),
            "marked_wrong": len(wrong & set(files)),
            "to_review": len(review_rows(system, files)) if (GAMELISTS / system / "gamelist.xml").exists() else 0,
            "last_run": last.get(system),
        })
    return rows


def systems(refresh=False) -> list[dict]:
    if refresh or time.time() - _systems_cache["at"] > 60:
        _systems_cache["data"] = scan_systems()
        _systems_cache["at"] = time.time()
    return _systems_cache["data"]


def gamelist_names(system: str) -> dict:
    """{rom file name: scraped title} from Skyscraper's ES-DE gamelist for the system."""
    try:
        root = ET.parse(GAMELISTS / system / "gamelist.xml").getroot()
    except (OSError, ET.ParseError):
        return {}
    return {os.path.basename(g.findtext("path", "")): g.findtext("name", "") for g in root.iter("game")}


def review_rows(system: str, files: list[str] | None = None) -> list[dict]:
    names = gamelist_names(system)
    m = marks(system)
    covers = stems_in(MEDIA / system / "covers")
    rows = []
    for f, title in names.items():
        if files is not None and f not in files:
            continue
        if m.get(f) in ("ok", "wrong") or not title:
            continue
        score = similarity(stem(f), title)
        if score < REVIEW_THRESHOLD:
            rows.append({"file": f, "title": title, "score": round(score, 2), "has_cover": stem(f) in covers})
    return sorted(rows, key=lambda r: r["score"])


def ensure_artwork():
    SKYDIR.mkdir(parents=True, exist_ok=True)
    art = SKYDIR / "artwork.xml"
    if not art.exists() or "Written by the web UI" not in art.read_text(encoding="utf-8", errors="ignore"):
        if art.exists():
            shutil.copy2(art, SKYDIR / "artwork.xml.before-webui")
        art.write_text(ESDE_ARTWORK, encoding="utf-8")


def delete_media(system: str, file: str) -> int:
    n = 0
    for sub in MEDIA_SUBDIRS:
        folder = MEDIA / system / sub
        if not folder.is_dir():
            continue
        for p in folder.glob(glob_escape(stem(file)) + ".*"):
            if stem(p.name) == stem(file):
                p.unlink(missing_ok=True)
                n += 1
    return n


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]\*\?])", r"[\1]", s)


# ---------- running Skyscraper ----------

# Settings for every Skyscraper run (the run's -c config replaces config.ini):
# - ignoreYearInFilename: TOSEC names carry a year ("(1990)"); re-releases and other regions often have
#   another one on ScreenScraper, and Skyscraper would discard an otherwise good match. The title match
#   and Check matches still guard against wrong games.
# - regionPrios: US titles first ("Ninja Gaiden", not the European "Shadow Warriors"), then every region
#   Skyscraper knows: media (covers) are picked by the same list, and a short list drops box art that
#   ScreenScraper only has for, say, "fr". A region in the file name still moves up (regionFromFilename="inline").
# - brackets: ES-DE shows "Gremlins 2: The New Batch", not "... (1990-10)(Sunsoft)(US)".
# - [switch] searchStem: look Switch dumps up by file name only. ScreenScraper practically never matches
#   NSP/NSZ/XCI/XCZ dumps by checksum (matches come from the name, the cleaned-name retry and the title
#   search), and checksumming meant reading every 1-15 GB file in full: a refresh read 232 GB in 15 min
#   and saturated the array (2026-11-28). Disc systems (ps2, psx, wii, gc) keep checksums: Redump ones match.
# - [psp] searchStem: CHD and CSO are compressed containers, so their checksum is never the ISO checksum
#   ScreenScraper stores; reading ~76 GB of them would find nothing. Plain .iso files keep checksums.
RUN_SETTINGS = ('[main]\n'
                'ignoreYearInFilename="true"\n'
                'regionPrios="us, wor, ss, ca, ame, cus, eu, uk, au, nz, jp, de, fr, sp, it, nl, se, dk, no, pl, ru, gr, br, kr, cn, tw, asi"\n'
                'brackets="false"\n'
                '[switch]\n'
                'searchStem="nsp nsz xci xcz"\n'
                '[psp]\n'
                'searchStem="chd cso"\n')


def settings_file() -> str:
    """The run settings without a login, for the generate pass."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    path = RUN_DIR / "settings.ini"
    path.write_text(RUN_SETTINGS, encoding="utf-8")
    return str(path)


class CredFile:
    """The login as a 0600 file in RAM for the duration of one task."""

    def __enter__(self):
        if state["creds"] is None:
            raise RuntimeError("no ScreenScraper login set")
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(RUN_DIR, 0o700)
        self.path = RUN_DIR / "config.ini"
        user, password = state["creds"]
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(RUN_SETTINGS + f'[screenscraper]\nuserCreds="{user}:{password}"\n')
        return str(self.path)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def new_job(system, platform, kind, mode, total):
    return {"system": system, "platform": platform, "kind": kind, "mode": mode, "phase": "gather",
            "total": total, "done": 0, "gen_done": 0, "gen_total": 0, "found": 0, "not_found": [],
            "recovered": [], "recent": [], "current": "", "eta": "", "threads": None,
            "started": time.time(), "quota_hit": False, "avg_match": None}


async def run_skyscraper(args: list[str], job: dict) -> int:
    cmd = ["stdbuf", "-oL", "-eL", "Skyscraper", *args]
    shown = ["<run-config>" if a.startswith(str(RUN_DIR)) else a for a in args]
    log("$ Skyscraper " + " ".join(shown))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    state["proc"] = proc
    async for raw in proc.stdout:
        line = ANSI.sub("", raw.decode("utf-8", errors="replace")).rstrip()
        if not line.strip():
            continue
        parse(line, job)
        # The generate pass prints every game again from the cache; keep only warnings and the summary.
        if job["phase"] == "generate" and (line.startswith("#") or "found! :)" in line):
            continue
        if not line.startswith(("Title:", "Platform:", "Release Date:", "Developer:", "Publisher:",
                                "Players:", "Ages:", "Tags:", "Rating", "Cover:", "Screenshot:",
                                "Wheel:", "Marquee:", "Texture:", "Manual:", "Fanart:", "Backcover:",
                                "Video:", "Scraper:", "Description", "'", "Elapsed", "Est.", "WARN: \"Output of resource")):
            log(line)
    rc = await proc.wait()
    state["proc"] = None
    return rc


def parse(line: str, job: dict):
    gathering = job["phase"] in ("gather", "retry", "fix")
    if m := re.match(r"#(\d+)/(\d+)", line):
        if job["phase"] == "gather":
            job["done"], job["total"] = int(m.group(1)), int(m.group(2))
        elif job["phase"] == "generate":
            job["gen_done"], job["gen_total"] = int(m.group(1)), int(m.group(2))
    if m := re.search(r"Starting scraping run on (\d+) files using (\d+) thread", line):
        job["threads"] = int(m.group(2))
        if job["phase"] == "gather":
            job["total"] = int(m.group(1))
    # The generate pass prints "found!" again for every cached game: count only while gathering,
    # and use the generate pass for the "latest covers" strip (the files exist by then).
    if m := re.search(r"---- Game '(.+)' found! :\)", line):
        job["current"] = m.group(1)
        if gathering:
            job["last_result"] = "found"
            if job["phase"] == "gather":
                job["found"] += 1
        else:
            job["recent"] = ([m.group(1)] + job["recent"])[:12]
    elif gathering and (m := re.search(r"---- Game '(.+)' (not found|match .* too low)", line)):
        job["current"] = m.group(1)
        job["last_result"] = "not found"
        if job["phase"] == "gather":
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


def extra_args(system: str) -> list[str]:
    return ["--addext", " ".join(EXTRA_EXT[system])] if system in EXTRA_EXT else []


SEARCH_MIN = 0.8  # title-search candidate must be this close to the cleaned file name (plain ratio)


def search_score(a: str, b: str) -> float:
    """Plain title ratio, no containment bonus: 'Gradius' must not pass for 'Arcade Archives GRADIUS III'."""
    a, b = norm_title(a), norm_title(b)
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def ss_system_id(platform: str) -> str | None:
    """ScreenScraper systemeid for a Skyscraper platform, from Skyscraper's own platforms_idmap.csv."""
    try:
        for line in (ETC / "platforms_idmap.csv").read_text(encoding="utf-8").splitlines():
            parts = line.split(",")
            if len(parts) > 1 and parts[0] == platform and parts[1].strip().isdigit():
                return parts[1].strip()
    except OSError:
        pass
    return None


def _ss_dev():
    # Skyscraper's own ScreenScraper developer login, decoded exactly as src/strtools.cpp unMagic().
    magic = b"WowMuchEncryptedVeryImpressIGuessThisHasToBeQuiteLongToAlsoSupportSomeVeryLongKeys"
    enc = "204;198;236;130;203;181;203;126;191;167;200;198;192;228;169;156"
    return "muldjord", "".join(chr(int(v) - magic[i]) for i, v in enumerate(enc.split(";")))


def ss_title_search(platform: str, title: str) -> list[tuple[str, str]]:
    """ScreenScraper's title search (jeuRecherche), which Skyscraper does not use: [(game id, title)].
    Skyscraper only calls jeuInfos, which needs a known file name or checksum."""
    sysid = ss_system_id(platform)
    if not sysid or state["creds"] is None:
        return []
    devid, devpw = _ss_dev()
    user, password = state["creds"]
    q = urllib.parse.urlencode({"devid": devid, "devpassword": devpw, "softname": "skyscraper-webui",
                                "output": "json", "ssid": user, "sspassword": password,
                                "systemeid": sysid, "recherche": title})
    try:
        with urllib.request.urlopen("https://api.screenscraper.fr/api2/jeuRecherche.php?" + q, timeout=60) as r:
            data = json.load(r)
    except Exception as e:  # noqa: BLE001 - network or quota; the caller just moves on
        log(f"   title search failed for '{title}': {type(e).__name__}")
        return []
    out = []
    for j in data.get("response", {}).get("jeux", []) or []:
        if not j.get("id"):
            continue
        noms = {n.get("region"): n.get("text") for n in j.get("noms", [])}
        name = noms.get("us") or noms.get("wor") or noms.get("ss") or next(iter(noms.values()), "")
        if name and "notgame" not in name.lower():
            out.append((str(j["id"]), name))
    return out


async def scrape_one(cfg: str, system: str, platform: str, file: str, query: str, job: dict,
                     manual: bool = False) -> bool:
    """One game with a custom query. Automatic retries keep Skyscraper's minimum title match (65%)
    against the file name; a manual fix is the user's choice, so it forces a refresh and accepts any title."""
    job["last_result"] = None
    flags = "unattend,nosubdirs" + ("" if manual else ",onlymissing")
    await run_skyscraper(["-c", cfg, "-p", platform, "-s", "screenscraper", "-i", str(ROMS / system),
                          "--query", query, "--flags", flags, *(["--refresh", "-m", "0"] if manual else []),
                          *extra_args(system), str(ROMS / system / file)], job)
    return job.get("last_result") == "found"


async def generate(system: str, platform: str, job: dict):
    job["phase"] = "generate"
    log(f"== {system}: writing ES-DE media and gamelist")
    (GAMELISTS / system).mkdir(parents=True, exist_ok=True)
    wrong = [f for f, v in marks(system).items() if v == "wrong"]
    exclude = []
    if wrong:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        ex = RUN_DIR / f"exclude-{system}.txt"
        ex.write_text("".join(f"{ROMS / system / f}\n" for f in wrong), encoding="utf-8")
        exclude = ["--excludefrom", str(ex)]
    clear_fallback_covers(system)
    try:
        await run_skyscraper(["-c", settings_file(), "-p", platform, "-f", "esde", "-i", str(ROMS / system),
                              "-g", str(GAMELISTS / system), "-o", str(MEDIA / system),
                              "--flags", "unattend,nosubdirs", *exclude, *extra_args(system)], job)
    finally:
        if exclude:
            Path(exclude[1]).unlink(missing_ok=True)
        add_fallback_covers(system)


# Games ScreenScraper matched but has no 2D box for (e.g. Devil May Cry 1-3 on Switch) get their screenshot
# as the cover, so ES-DE and the download page show something. The copies are listed in fallback_covers.json:
# they are removed before every generate pass, so a real box replaces them once ScreenScraper has one, and
# "missing" mode still treats these games as missing art.
def fallback_covers(system: str) -> dict:
    return load_json(STATE_DIR / "fallback_covers.json", {}).get(system, {})


def set_fallback_covers(system: str, files: dict):
    data = load_json(STATE_DIR / "fallback_covers.json", {})
    data[system] = files
    save_json(STATE_DIR / "fallback_covers.json", data)


def clear_fallback_covers(system: str):
    for name in fallback_covers(system).values():
        (MEDIA / system / "covers" / name).unlink(missing_ok=True)
    set_fallback_covers(system, {})


def add_fallback_covers(system: str):
    covers_dir, shots_dir = MEDIA / system / "covers", MEDIA / system / "screenshots"
    have = stems_in(covers_dir)
    try:
        shots = {stem(n): n for n in os.listdir(shots_dir)}
    except OSError:
        return
    added = {}
    for s, name in shots.items():
        if s not in have:
            covers_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(shots_dir / name, covers_dir / name)
            added[s] = name
    set_fallback_covers(system, added)
    if added:
        log(f"   {len(added)} games without box art got their screenshot as the cover")


async def scrape_system(system: str, mode: str):
    platforms = peas()
    platform = platform_for(system, platforms)
    files = game_files(system, platform, platforms) if platform else []
    wrong = {f for f, v in marks(system).items() if v == "wrong"}
    if mode == "missing":
        covers = stems_in(MEDIA / system / "covers") - set(fallback_covers(system))
        files = [f for f in files if stem(f) not in covers and f not in wrong]
    job = new_job(system, platform, "scrape", mode, len(files))
    state["job"] = job
    if not files:
        log(f"{system}: nothing to scrape")
        state["job"] = None
        return
    by_stem = {stem(f): f for f in files}
    lst = RUN_DIR / f"include-{system}.txt"
    with CredFile() as cfg:
        lst.write_text("".join(f"{ROMS / system / f}\n" for f in files), encoding="utf-8")
        try:
            log(f"== {system} ({platform}): gathering {len(files)} games, mode {mode}")
            await run_skyscraper(["-c", cfg, "-p", platform, "-s", "screenscraper", "-t", THREADS,
                                  "-i", str(ROMS / system), "--includefrom", str(lst),
                                  "--flags", "unattend,nosubdirs" + ("" if mode == "refresh" else ",onlymissing"),
                                  *(["--refresh"] if mode == "refresh" else []), *extra_args(system)], job)
        finally:
            lst.unlink(missing_ok=True)
        # Second chance for games not found: cleaned-up names (no region tags, "Disney's", editions, subtitles).
        if mode == "refresh":
            # A game ScreenScraper no longer finds by file name keeps its cached data (often from an
            # earlier retry or a manual Fix), so it is not "not found" and needs no retry.
            covers = stems_in(MEDIA / system / "covers")
            job["not_found"] = [n for n in job["not_found"] if n["game"] not in covers]
        if job["not_found"] and not state["stop"] and not job["quota_hit"]:
            job["phase"] = "retry"
            log(f"== {system}: retrying {len(job['not_found'])} not-found games with cleaned-up names")
            still = []
            for item in job["not_found"]:
                if state["stop"]:
                    still.append(item)
                    continue
                file = by_stem.get(item["game"])
                hit = None
                for q in (retry_names(item["game"]) if file else []):
                    if await scrape_one(cfg, system, platform, file, q, job):
                        hit = q
                        break
                if file and not hit:
                    # Last try: ScreenScraper's title search, then fetch the closest game by its id.
                    title = clean_title(item["game"])
                    cands = await asyncio.to_thread(ss_title_search, platform, title)
                    if not cands and " - " in title:
                        # The search wants a close title: "METAL GEAR SOLID - Master Collection Version"
                        # finds nothing, "METAL GEAR SOLID" lists the collection; scored against the full name.
                        cands = await asyncio.to_thread(ss_title_search, platform, title.split(" - ")[0])
                    best = max(cands, key=lambda c: search_score(title, c[1]), default=None)
                    if best and search_score(title, best[1]) >= SEARCH_MIN:
                        q = f"gameid={best[0]}"
                        # Our own title check passed, so accept ScreenScraper's title as it is (-m 0).
                        if await scrape_one(cfg, system, platform, file, q, job, manual=True):
                            hit = f"{q} ({best[1]})"
                    elif cands:
                        log(f"   title search for '{title}': closest '{best[1]}' too different, skipped")
                if hit:
                    job["found"] += 1
                    job["recovered"].append({"game": item["game"], "query": hit})
                    log(f"   recovered '{item['game']}' with query '{hit}'")
                else:
                    still.append(item)
            job["not_found"] = still
    if not state["stop"]:
        await generate(system, platform, job)
    job["phase"] = "stopped" if state["stop"] else "done"
    job["finished"] = time.time()
    record(job)
    state["job"] = None


async def fix_game(system: str, file: str, query: str):
    platforms = peas()
    platform = platform_for(system, platforms)
    job = new_job(system, platform, "fix", "fix", 1)
    job["phase"] = "fix"
    job["current"] = file
    state["job"] = job
    with CredFile() as cfg:
        log(f"== {system}: fixing '{file}' with query '{query}'")
        ok = await scrape_one(cfg, system, platform, file, query, job, manual=True)
    if ok:
        set_mark(system, file, "ok")   # the user chose this match
        set_notfound(system, [n for n in notfound_list(system) if n["game"] != stem(file)])
        log(f"   fixed '{file}'")
        await generate(system, platform, job)
    else:
        log(f"   '{query}' found nothing for '{file}'; nothing changed")
    job["phase"] = "done"
    job["fix_result"] = "fixed" if ok else "no match"
    state["last_fix"] = {"system": system, "file": file, "query": query, "ok": ok, "at": time.time()}
    state["job"] = None


async def process_queue():
    async with _lock:
        while state["queue"] and not state["stop"]:
            task = state["queue"].pop(0)
            try:
                if task["kind"] == "scrape":
                    await scrape_system(task["system"], task["mode"])
                else:
                    await fix_game(task["system"], task["file"], task["query"])
            except Exception as e:  # keep the queue alive; show the error
                log(f"!! {task['kind']} {task['system']} failed: {e}")
                state["job"] = None
        state["stop"] = False
        systems(refresh=True)


def record(job: dict):
    set_notfound(job["system"], job["not_found"])
    summary = {k: job[k] for k in ("system", "platform", "mode", "phase", "total", "found",
                                   "started", "finished", "quota_hit", "avg_match")}
    summary["not_found"] = len(job["not_found"])
    summary["recovered"] = len(job["recovered"])
    last = load_json(STATE_DIR / "last_run.json", {})
    last[job["system"]] = summary
    save_json(STATE_DIR / "last_run.json", last)
    hist = load_json(STATE_DIR / "history.json", [])
    save_json(STATE_DIR / "history.json", ([summary] + hist)[:200])


def enqueue(tasks: list[dict]):
    state["queue"] += tasks
    if tasks and not _lock.locked():
        asyncio.create_task(process_queue())


# ---------- API ----------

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
        "queue": [{k: t[k] for k in ("kind", "system") if k in t} | ({"file": t["file"]} if "file" in t else {})
                  for t in state["queue"]],
        "last_fix": state.get("last_fix"),
        "history": load_json(STATE_DIR / "history.json", [])[:25],
        "log": list(state["log"])[-300:],
    }


@app.get("/api/systems")
async def api_systems(refresh: bool = False):
    return await asyncio.to_thread(systems, refresh)


@app.get("/api/notfound/{system}")
async def api_notfound(system: str):
    nf = notfound_list(system)
    platforms = peas()
    platform = platform_for(system, platforms)
    files = {stem(f): f for f in game_files(system, platform, platforms)} if platform else {}
    wrong = [{"game": stem(f), "why": "marked wrong"} for f, v in marks(system).items() if v == "wrong"]
    return [{**n, "file": files.get(n["game"])} for n in nf + wrong]


@app.get("/api/review/{system}")
async def api_review(system: str):
    return await asyncio.to_thread(review_rows, system)


@app.post("/api/mark")
async def api_mark(r: MarkReq):
    if r.verdict not in ("ok", "wrong"):
        raise HTTPException(400, "verdict must be ok or wrong")
    if r.verdict == "wrong":
        n = delete_media(r.system, r.file)
        log(f"marked wrong: {r.system}/{r.file} ({n} media files removed; excluded from the gamelist)")
    else:
        log(f"marked ok: {r.system}/{r.file}")
    set_mark(r.system, r.file, r.verdict)
    _systems_cache["at"] = 0
    return {"ok": True}


@app.post("/api/fix")
async def api_fix(r: FixReq):
    if state["creds"] is None:
        raise HTTPException(400, "Set the ScreenScraper login first")
    q = r.query.strip()
    if not q:
        raise HTTPException(400, "Enter a game name or gameid=<ScreenScraper game id>")
    if re.fullmatch(r"\d+", q):
        q = f"gameid={q}"
    if not (ROMS / r.system / r.file).is_file() or "/" in r.file:
        raise HTTPException(404, "ROM file not found")
    enqueue([{"kind": "fix", "system": r.system, "file": r.file, "query": q}])
    return {"queued": True, "query": q}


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
    if r.mode not in ("missing", "all", "refresh"):
        raise HTTPException(400, "mode must be missing, all or refresh")
    known = {s["system"] for s in systems()}
    busy = {t["system"] for t in state["queue"] if t["kind"] == "scrape"}
    if state["job"] and state["job"]["kind"] == "scrape":
        busy.add(state["job"]["system"])
    added = [s for s in r.systems if s in known and s not in busy]
    enqueue([{"kind": "scrape", "system": s, "mode": r.mode} for s in added])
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
            return FileResponse(p, headers={"Cache-Control": "max-age=300"})
    raise HTTPException(404)


@app.get("/api/health")
async def health():
    return {"ok": True}


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
