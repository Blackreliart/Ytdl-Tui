#!/usr/bin/env python3
"""
ytdl-tui - a terminal front-end for yt-dlp

Features
  * Single videos and full playlists (browse, pick items like "1-5,8,12")
  * Video (with resolution cap) or audio-only (mp3 / m4a / opus / flac)
  * Download archive so re-running a playlist skips what you already have
  * Update mechanic: checks yt-dlp AND its recommended libraries against PyPI,
    shows a status table, upgrades what you pick (or everything), supports
    the yt-dlp nightly channel, and restarts itself after updating
  * System tool check: ffmpeg / ffprobe / JavaScript runtime (deno, node, bun)

Usage
  python ytdl_tui.py                      interactive menu
  python ytdl_tui.py URL                  download directly (prompts for playlist items)
  python ytdl_tui.py --check              show dependency / update status
  python ytdl_tui.py --update             update everything recommended, then exit
  python ytdl_tui.py --update --nightly   switch yt-dlp to the nightly channel

Only the standard library is needed to start; yt-dlp is installed on demand.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata
from pathlib import Path

# --------------------------------------------------------------------------- #
#  Terminal helpers
# --------------------------------------------------------------------------- #

if os.name == "nt":
    os.system("")  # enables ANSI escape handling on Windows 10+

USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def bold(t): return c(t, "1")
def dim(t): return c(t, "2")
def red(t): return c(t, "31")
def green(t): return c(t, "32")
def yellow(t): return c(t, "33")
def cyan(t): return c(t, "36")


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"{cyan('?')} {prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return val or default


def confirm(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    val = ask(f"{prompt} ({hint})").lower()
    if not val:
        return default
    return val.startswith("y")


def clear_line() -> None:
    sys.stdout.write("\r\033[K" if USE_COLOR else "\r")


def header(title: str) -> None:
    print()
    print(bold(f"== {title} " + "=" * max(0, 60 - len(title))))


# --------------------------------------------------------------------------- #
#  Config
# --------------------------------------------------------------------------- #

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ytdl-tui"
CONFIG_FILE = CONFIG_DIR / "config.json"
ARCHIVE_FILE = CONFIG_DIR / "archive.txt"

DEFAULTS = {
    "output_dir": str(Path.home() / "Downloads" / "ytdl"),
    "max_height": 0,              # 0 = best available
    "audio_format": "mp3",        # mp3 | m4a | opus | flac
    "embed_metadata": True,
    "embed_thumbnail": True,
    "subtitles": False,
    "use_archive": True,
    "cookies_browser": "",        # e.g. "firefox", "chrome" (empty = off)
    "auto_check": True,           # check for updates at most once per 24h
    "last_check": 0,
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError as exc:
        print(red(f"Could not save config: {exc}"))


# --------------------------------------------------------------------------- #
#  Update mechanic
# --------------------------------------------------------------------------- #

# level: core        -> always kept up to date
#        recommended -> installed/updated by "update all"
#        optional    -> only when you pick it explicitly
# pip:   what is passed to `pip install -U`
LIBRARIES = [
    {"name": "yt-dlp", "pip": "yt-dlp[default]", "level": "core",
     "why": "The downloader itself (sites break often - keep it fresh)"},
    {"name": "yt-dlp-ejs", "pip": "yt-dlp-ejs", "level": "recommended",
     "why": "YouTube JavaScript challenge solver (needs deno/node/bun)"},
    {"name": "certifi", "pip": "certifi", "level": "recommended",
     "why": "Up-to-date TLS root certificates"},
    {"name": "requests", "pip": "requests", "level": "recommended",
     "why": "HTTP backend"},
    {"name": "urllib3", "pip": "urllib3", "level": "recommended",
     "why": "HTTP backend"},
    {"name": "websockets", "pip": "websockets", "level": "recommended",
     "why": "Live stream / websocket downloads"},
    {"name": "mutagen", "pip": "mutagen", "level": "recommended",
     "why": "Embed thumbnails & tags in audio files"},
    {"name": "pycryptodomex", "pip": "pycryptodomex", "level": "recommended",
     "why": "Decrypt AES-128 HLS streams"},
    {"name": "brotli", "pip": "brotli", "level": "recommended",
     "why": "Brotli content-encoding support"},
    {"name": "curl-cffi", "pip": "curl-cffi", "level": "optional",
     "why": "Browser impersonation for sites with bot protection"},
    {"name": "secretstorage", "pip": "secretstorage", "level": "optional",
     "why": "Read browser cookies on Linux (keyring)", "platform": "linux"},
]

SYSTEM_TOOLS = [
    ("ffmpeg", ["ffmpeg"], True, "Merging video+audio, audio extraction"),
    ("ffprobe", ["ffprobe"], True, "Media inspection"),
    ("JS runtime", ["deno", "node", "bun"], False, "Needed for full YouTube support"),
]

INSTALL_HINTS = {
    "ffmpeg": {"linux": "sudo apt install ffmpeg   (or your distro's package manager)",
               "darwin": "brew install ffmpeg",
               "win32": "winget install Gyan.FFmpeg"},
    "JS runtime": {"linux": "curl -fsSL https://deno.land/install.sh | sh",
                   "darwin": "brew install deno",
                   "win32": "winget install DenoLand.Deno"},
}


def version_tuple(v: str | None) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")) or (0,)


def installed_version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def latest_version(name: str, timeout: float = 6.0) -> str | None:
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=timeout) as r:
            return json.load(r)["info"]["version"]
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, OSError):
        return None


def applicable_libs() -> list[dict]:
    return [lib for lib in LIBRARIES
            if "platform" not in lib or sys.platform.startswith(lib["platform"])]


def check_libraries() -> list[dict]:
    """Returns one status dict per library: ok | outdated | missing | unknown."""
    libs = applicable_libs()

    def probe(lib: dict) -> dict:
        inst = installed_version(lib["name"])
        latest = latest_version(lib["name"])
        if latest is None:
            status = "unknown"
        elif inst is None:
            status = "missing"
        elif version_tuple(latest) > version_tuple(inst):
            status = "outdated"
        else:
            status = "ok"
        return {**lib, "installed": inst, "latest": latest, "status": status}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(probe, libs))


def check_system_tools() -> list[tuple[str, str | None, bool, str]]:
    out = []
    for label, candidates, required, why in SYSTEM_TOOLS:
        found = next((x for x in candidates if shutil.which(x)), None)
        out.append((label, found, required, why))
    return out


def print_status(rows: list[dict]) -> None:
    header("Python libraries")
    print(f"{'package':<16}{'installed':<14}{'latest':<14}{'status':<11}note")
    for r in rows:
        status = {"ok": green("up to date"), "outdated": yellow("outdated"),
                  "missing": red("missing") if r["level"] != "optional" else dim("not installed"),
                  "unknown": dim("offline?")}[r["status"]]
        pad = 11 + (len(status) - len(re.sub(r"\033\[[0-9;]*m", "", status)))
        print(f"{r['name']:<16}{(r['installed'] or '-'):<14}{(r['latest'] or '-'):<14}"
              f"{status:<{pad}}{dim(r['level'] + ' - ' + r['why'])}")

    header("System tools")
    for label, found, required, why in check_system_tools():
        mark = green("found: " + found) if found else (red("missing") if required else yellow("missing"))
        print(f"{label:<14}{mark:<24}{dim(why)}")
        if not found:
            hint = INSTALL_HINTS.get(label, {}).get(
                "linux" if sys.platform.startswith("linux") else sys.platform)
            if hint:
                print(f"{'':<14}{dim('install: ' + hint)}")


def pip_install(specs: list[str], pre: bool = False) -> bool:
    cmd = [sys.executable, "-m", "pip", "install", "-U"]
    if pre:
        cmd.append("--pre")
    cmd += specs
    print(dim("$ " + " ".join(cmd)))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0:
        return True
    err = (proc.stderr or proc.stdout or "").strip()
    print(red("pip failed:"))
    print("\n".join(err.splitlines()[-8:]))
    if "externally-managed" in err.lower():
        print(yellow("\nThis Python is managed by your OS. Use a virtual environment or pipx:"))
        print(dim("  python3 -m venv ~/.venvs/ytdl && ~/.venvs/ytdl/bin/pip install yt-dlp[default]"))
        print(dim("  ~/.venvs/ytdl/bin/python ytdl_tui.py"))
    return False


def restart_self() -> None:
    print(dim("Restarting to load the new version..."))
    os.execv(sys.executable, [sys.executable, *sys.argv])


def run_update(rows: list[dict] | None = None, select: list[int] | None = None,
               nightly: bool = False, offer_restart: bool = True) -> None:
    rows = rows or check_libraries()
    if nightly:
        todo = [next(r for r in rows if r["name"] == "yt-dlp")]
    elif select is not None:
        todo = [rows[i] for i in select if 0 <= i < len(rows)]
    else:
        todo = [r for r in rows if r["status"] in ("outdated", "missing")
                and r["level"] in ("core", "recommended")]

    if not todo:
        print(green("Everything recommended is already up to date."))
        return

    specs = [r["pip"] for r in todo]
    print("Updating: " + ", ".join(r["name"] for r in todo) + (" (nightly)" if nightly else ""))
    if pip_install(specs, pre=nightly):
        print(green("Update finished."))
        if any(r["name"] == "yt-dlp" for r in todo) and offer_restart and "yt_dlp" in sys.modules:
            if confirm("Restart now to use the new yt-dlp?", True):
                restart_self()


def update_menu() -> None:
    rows = check_libraries()
    print_status(rows)
    n_out = sum(r["status"] in ("outdated", "missing") and r["level"] != "optional" for r in rows)
    print()
    print(f"  {bold('A')}  update all recommended ({n_out} pending)")
    print(f"  {bold('N')}  switch yt-dlp to the nightly channel")
    print(f"  {bold('#')}  pick by number, e.g. 1,3,10")
    print(f"  {bold('B')}  back")
    for i, r in enumerate(rows, 1):
        print(dim(f"     {i:>2}. {r['name']}"))
    choice = ask("Choice", "B").lower()
    if choice == "a":
        run_update(rows)
    elif choice == "n":
        run_update(rows, nightly=True)
    elif re.fullmatch(r"[\d,\s]+", choice):
        idx = [int(x) - 1 for x in choice.replace(" ", "").split(",") if x]
        run_update(rows, select=idx)


def maybe_auto_check(cfg: dict) -> None:
    """Quiet once-a-day check; prints a one-line banner if something is stale."""
    if not cfg.get("auto_check") or time.time() - cfg.get("last_check", 0) < 86400:
        return
    try:
        rows = check_libraries()
    except Exception:
        return
    cfg["last_check"] = time.time()
    save_config(cfg)
    stale = [r["name"] for r in rows
             if r["status"] in ("outdated", "missing") and r["level"] != "optional"]
    if stale:
        print(yellow(f"Updates available: {', '.join(stale)}  (menu option 3)"))


# --------------------------------------------------------------------------- #
#  yt-dlp bootstrap
# --------------------------------------------------------------------------- #

def import_ytdlp():
    try:
        import yt_dlp  # noqa: F401
        return sys.modules["yt_dlp"]
    except ImportError:
        print(yellow("yt-dlp is not installed."))
        if confirm("Install yt-dlp[default] now?", True) and pip_install(["yt-dlp[default]"]):
            import importlib
            importlib.invalidate_caches()
            import yt_dlp  # noqa: F401
            return sys.modules["yt_dlp"]
        sys.exit(1)


# --------------------------------------------------------------------------- #
#  Downloading
# --------------------------------------------------------------------------- #

class Log:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg):
        clear_line()
        print(yellow("warning: ") + str(msg))
    def error(self, msg):
        clear_line()
        print(red("error: ") + str(msg))


def human(n: float | None, unit: str = "B") -> str:
    if n is None:
        return "?"
    for p in ("", "K", "M", "G", "T"):
        if abs(n) < 1024:
            return f"{n:.1f}{p}{unit}"
        n /= 1024
    return f"{n:.1f}P{unit}"


def progress_hook(d: dict) -> None:
    status = d.get("status")
    if status == "downloading":
        done = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        width = max(10, min(30, shutil.get_terminal_size((80, 20)).columns - 60))
        pct = done / total if total else 0
        filled = int(width * pct)
        bar = "#" * filled + "-" * (width - filled)
        eta = d.get("eta")
        name = Path(d.get("filename", "")).name
        name = (name[:28] + "...") if len(name) > 31 else name
        clear_line()
        sys.stdout.write(
            f"{dim(name)} [{bar}] {pct * 100:5.1f}%  {human(done)}/{human(total)}  "
            f"{human(d.get('speed'), 'B/s')}  eta {eta if eta is not None else '?'}s")
        sys.stdout.flush()
    elif status == "finished":
        clear_line()
        print(green("downloaded: ") + Path(d.get("filename", "")).name)


def build_options(cfg: dict, mode: str, is_playlist: bool, items: str | None) -> dict:
    out_dir = Path(cfg["output_dir"]).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    template = ("%(playlist_title|Playlist)s/%(playlist_index)03d - %(title)s.%(ext)s"
                if is_playlist else "%(title)s [%(id)s].%(ext)s")

    have_ffmpeg = shutil.which("ffmpeg") is not None
    height = int(cfg.get("max_height") or 0)

    opts: dict = {
        "outtmpl": str(out_dir / template),
        "logger": Log(),
        "progress_hooks": [progress_hook],
        "noplaylist": not is_playlist,
        "ignoreerrors": "only_download" if is_playlist else False,
        "retries": 10,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "windowsfilenames": os.name == "nt",
        "restrictfilenames": False,
    }
    if items:
        opts["playlist_items"] = items
    if cfg.get("use_archive"):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        opts["download_archive"] = str(ARCHIVE_FILE)
    if cfg.get("cookies_browser"):
        opts["cookiesfrombrowser"] = (cfg["cookies_browser"],)

    post = []
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        codec = cfg.get("audio_format", "mp3")
        post.append({"key": "FFmpegExtractAudio", "preferredcodec": codec,
                     "preferredquality": "0" if codec in ("mp3", "opus") else None})
    else:
        if have_ffmpeg:
            opts["format"] = (f"bv*[height<={height}]+ba/b[height<={height}]" if height
                              else "bv*+ba/b")
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = f"b[height<={height}]/b" if height else "b"
        if cfg.get("subtitles") and have_ffmpeg:
            opts.update({"writesubtitles": True, "subtitleslangs": ["en.*", "de.*"],
                         "writeautomaticsub": False})
            post.append({"key": "FFmpegEmbedSubtitle"})

    if cfg.get("embed_metadata") and have_ffmpeg:
        post.append({"key": "FFmpegMetadata", "add_chapters": True})
    if cfg.get("embed_thumbnail") and have_ffmpeg:
        opts["writethumbnail"] = True
        post.append({"key": "EmbedThumbnail"})
    opts["postprocessors"] = post

    if not have_ffmpeg:
        print(yellow("ffmpeg not found: merging, audio conversion and embedding are disabled."))
    return opts


def probe(url: str, cfg: dict) -> dict | None:
    """Fast, flat metadata lookup (no downloading, no per-video requests)."""
    yt_dlp = import_ytdlp()
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
            "skip_download": True, "logger": Log()}
    if cfg.get("cookies_browser"):
        opts["cookiesfrombrowser"] = (cfg["cookies_browser"],)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        print(red(f"Could not read that URL: {exc}"))
        return None


def fmt_duration(sec) -> str:
    if not sec:
        return "  --:--"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"  {m:02d}:{s:02d}"


def show_playlist(info: dict, entries: list[dict], page_size: int = 25) -> None:
    header(f"Playlist: {info.get('title', 'Untitled')}  ({len(entries)} items)")
    for start in range(0, len(entries), page_size):
        for i, e in enumerate(entries[start:start + page_size], start + 1):
            title = (e.get("title") or "[unavailable]")[:62]
            print(f"{dim(f'{i:>4}')}  {dim(fmt_duration(e.get('duration')))}  {title}")
        if start + page_size < len(entries):
            more = ask(f"Enter = next {page_size}, q = stop listing", "")
            if more.lower().startswith("q"):
                break


def parse_selection(text: str, total: int) -> str | None:
    """'' / 'all' -> None (everything).  '1-5,8,12-' is validated and returned."""
    text = text.replace(" ", "")
    if text.lower() in ("", "all", "a"):
        return None
    if not re.fullmatch(r"(\d*:?\d*-?\d*)(,\d*-?\d*)*", text):
        raise ValueError("Use numbers and ranges like 1-5,8,12-")
    for num in re.findall(r"\d+", text):
        if int(num) < 1 or int(num) > total:
            raise ValueError(f"{num} is outside 1-{total}")
    return text


def download_flow(url: str, cfg: dict, mode: str | None = None) -> None:
    yt_dlp = import_ytdlp()
    print(dim("Reading metadata..."))
    info = probe(url, cfg)
    if not info:
        return

    entries = [e for e in (info.get("entries") or []) if e]
    is_playlist = info.get("_type") == "playlist" and bool(entries)
    items = None

    if is_playlist:
        show_playlist(info, entries)
        while True:
            sel = ask("Which items? (all, or e.g. 1-5,8,12-)", "all")
            try:
                items = parse_selection(sel, len(entries))
                break
            except ValueError as exc:
                print(red(str(exc)))
        count = len(entries) if items is None else "selected"
        print(f"Downloading {bold(str(count))} item(s) from '{info.get('title')}'")
    else:
        print(f"Video: {bold(info.get('title', url))}  {dim(fmt_duration(info.get('duration')).strip())}")

    if mode is None:
        mode = "audio" if ask("Download as (v)ideo or (a)udio?", "v").lower().startswith("a") else "video"

    opts = build_options(cfg, mode, is_playlist, items)
    start = time.time()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except KeyboardInterrupt:
        clear_line()
        print(yellow("Cancelled. Partial files can be resumed by running the same download again."))
        return
    except yt_dlp.utils.DownloadError as exc:
        print(red(f"Download failed: {exc}"))
        if "Sign in" in str(exc) or "bot" in str(exc).lower():
            print(yellow("Tip: set a browser under Settings -> cookies to use your login."))
        if confirm("Check for a newer yt-dlp (site changes break old versions)?", True):
            update_menu()
        return
    print(green(f"Done in {time.time() - start:.0f}s -> {Path(cfg['output_dir']).expanduser()}"))


# --------------------------------------------------------------------------- #
#  Settings
# --------------------------------------------------------------------------- #

def settings_menu(cfg: dict) -> None:
    while True:
        header("Settings")
        res = cfg["max_height"] or "best"
        entries = [
            ("output_dir", f"Output folder:        {cfg['output_dir']}"),
            ("max_height", f"Max video height:     {res}"),
            ("audio_format", f"Audio format:         {cfg['audio_format']}"),
            ("embed_metadata", f"Embed metadata:       {'on' if cfg['embed_metadata'] else 'off'}"),
            ("embed_thumbnail", f"Embed thumbnail:      {'on' if cfg['embed_thumbnail'] else 'off'}"),
            ("subtitles", f"Embed subtitles:      {'on' if cfg['subtitles'] else 'off'}"),
            ("use_archive", f"Skip already-downloaded (archive): {'on' if cfg['use_archive'] else 'off'}"),
            ("cookies_browser", f"Cookies from browser:  {cfg['cookies_browser'] or 'off'}"),
            ("auto_check", f"Daily update check:    {'on' if cfg['auto_check'] else 'off'}"),
        ]
        for i, (_, label) in enumerate(entries, 1):
            print(f"  {bold(str(i))}  {label}")
        print(f"  {bold('0')}  back")
        pick = ask("Change which setting?", "0")
        if pick == "0":
            save_config(cfg)
            return
        if not pick.isdigit() or not 1 <= int(pick) <= len(entries):
            continue
        key = entries[int(pick) - 1][0]
        if key == "output_dir":
            cfg[key] = ask("Folder", cfg[key])
        elif key == "max_height":
            val = ask("Max height (0 = best, e.g. 720, 1080, 2160)", str(cfg[key]))
            cfg[key] = int(val) if val.isdigit() else 0
        elif key == "audio_format":
            val = ask("mp3 / m4a / opus / flac", cfg[key]).lower()
            cfg[key] = val if val in ("mp3", "m4a", "opus", "flac") else cfg[key]
        elif key == "cookies_browser":
            val = ask("Browser (firefox, chrome, edge, brave, safari...) or empty to disable",
                      cfg[key]).lower()
            cfg[key] = val
        else:
            cfg[key] = not cfg[key]
        save_config(cfg)


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #

def main_menu(cfg: dict) -> None:
    yt_dlp = import_ytdlp()
    print(bold("\nytdl-tui") + dim(f"  yt-dlp {yt_dlp.version.__version__}"))
    maybe_auto_check(cfg)

    while True:
        header("Main menu")
        print(f"  {bold('1')}  Download  (video or playlist URL)")
        print(f"  {bold('2')}  Download audio only")
        print(f"  {bold('3')}  Check / update libraries")
        print(f"  {bold('4')}  Settings")
        print(f"  {bold('5')}  Quit")
        try:
            choice = ask("Choice", "1")
            if choice == "1":
                url = ask("URL")
                if url:
                    download_flow(url, cfg)
            elif choice == "2":
                url = ask("URL")
                if url:
                    download_flow(url, cfg, mode="audio")
            elif choice == "3":
                update_menu()
            elif choice == "4":
                settings_menu(cfg)
            elif choice in ("5", "q", "quit", "exit"):
                return
        except KeyboardInterrupt:
            print()
            if confirm("Quit?", False):
                return


def main() -> None:
    ap = argparse.ArgumentParser(description="Terminal yt-dlp with playlist support and library updater")
    ap.add_argument("url", nargs="?", help="video or playlist URL")
    ap.add_argument("-a", "--audio", action="store_true", help="audio only")
    ap.add_argument("--check", action="store_true", help="show dependency/update status and exit")
    ap.add_argument("--update", action="store_true", help="update recommended libraries and exit")
    ap.add_argument("--nightly", action="store_true", help="with --update: use yt-dlp nightly channel")
    args = ap.parse_args()

    cfg = load_config()

    if args.check:
        print_status(check_libraries())
        return
    if args.update:
        run_update(nightly=args.nightly, offer_restart=False)
        return

    if args.url:
        import_ytdlp()
        try:
            download_flow(args.url, cfg, mode="audio" if args.audio else None)
        except KeyboardInterrupt:
            print()
        return

    main_menu(cfg)


if __name__ == "__main__":
    main()
