"""Keep chapters in step with YouTube for recently downloaded videos.

Uploaders (VOD channels especially) often add or fix the chapter list hours after
uploading, after a scheduled run already downloaded the video, so the file has no
chapters or early ones. For videos from the last few days, this asks YouTube for the
video's metadata only (yt-dlp --skip-download, a few KB, at most once a day per video)
and compares its chapters with the file's. If they differ, ffmpeg writes YouTube's
chapters into the existing file without re-encoding (-c copy: the file is rewritten on
disk, nothing is downloaded again). The .nfo description, and an embedded description,
are updated to match.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import archive as archive_mod
from .models import AppState, app_dir

CREATE_NO_WINDOW = 0x08000000
# Don't ask YouTube about the same video more often than this (several runs a day).
RECHECK_AFTER = dt.timedelta(hours=20)
MAX_LOOKUPS_PER_RUN = 40
LOOKUP_PAUSE_S = (3.0, 8.0)  # between YouTube requests, like ytdl-sub's throttle protection
_BLOCK_RE = re.compile(
    r"confirm you.{0,3}re not a bot|rate-limited|rate limited|HTTP Error 429|Too Many Requests",
    re.IGNORECASE,
)
_DESC_TAGS = ("synopsis", "description")  # embedded tags that hold the episode description


@dataclass
class Candidate:
    channel: str
    video_id: str
    video: Path
    nfo: Path | None
    upload_date: dt.date


@dataclass
class Result:
    checked: int = 0                  # videos looked up on YouTube
    matched: int = 0                  # file's chapters already the same as YouTube's
    recent: int = 0                   # looked up less than RECHECK_AFTER ago, skipped
    added: list[str] = field(default_factory=list)  # file names whose chapters were added or replaced
    failed: int = 0
    blocked: bool = False
    stopped: bool = False


def _parse_date(value: str) -> dt.date | None:
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(value or "", fmt).date()
        except ValueError:
            pass
    return None


def recent_videos(state: AppState, days: int, channels: list[str] | None = None,
                  today: dt.date | None = None) -> list[Candidate]:
    """Library videos uploaded in the last `days` days, newest first, from the download
    history of each enabled channel (or of the named channels)."""
    since = (today or dt.date.today()) - dt.timedelta(days=days)
    out: list[Candidate] = []
    for sub in state.subscriptions:
        if channels is not None and sub.name not in channels:
            continue
        if channels is None and not sub.enabled:
            continue
        path = archive_mod.find_archive(state, sub)
        if path is None:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for vid, entry in data.items():
            if "youtube" not in str(entry.get("extractor", "youtube")).lower():
                continue
            date = _parse_date(str(entry.get("upload_date", "")))
            if date is None or date < since:
                continue
            files = entry.get("file_names", [])
            videos = [path.parent / f for f in files if Path(f).suffix.lower() in archive_mod.VIDEO_EXTS]
            video = next((v for v in videos if v.is_file()), None)
            if video is None:
                continue
            nfo = video.with_suffix(".nfo")
            out.append(Candidate(sub.name, vid, video, nfo if nfo.is_file() else None, date))
    out.sort(key=lambda c: c.upload_date, reverse=True)
    return out


# ------------------------------------------------------------------ reading the file
def _run(cmd: list[str], timeout: float, on_proc: Callable | None = None) -> subprocess.CompletedProcess:
    flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, creationflags=flags)
    if on_proc:
        on_proc(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    finally:
        if on_proc:
            on_proc(None)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value, flags=re.DOTALL)


def parse_ffmetadata(text: str) -> tuple[dict[str, str], list[dict]]:
    """(global tags, chapters) from ffmpeg's ffmetadata output. Each chapter is
    {"start": seconds, "title": str}."""
    tags: dict[str, str] = {}
    chapters: list[dict] = []
    raw: list[dict] = []  # per chapter: its key=value lines
    section = ""
    key = None
    for line in text.splitlines():
        if key is not None:  # continuation of a global value that ended in a backslash
            tags[key] += "\n" + line
            if not line.endswith("\\") or line.endswith("\\\\"):
                key = None
            else:
                tags[key] = tags[key][:-1]
            continue
        if line.startswith(";"):
            continue
        if line.startswith("["):
            section = line.strip()
            if section == "[CHAPTER]":
                raw.append({})
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.lower()
        if section == "[CHAPTER]":
            raw[-1][k] = v
            continue
        if section:
            continue
        if v.endswith("\\") and not v.endswith("\\\\"):
            tags[k], key = v[:-1], k
        else:
            tags[k] = v
    for k, v in tags.items():
        tags[k] = _unescape(v)
    for ch in raw:
        try:
            num, den = (int(x) for x in ch.get("timebase", "1/1000").split("/"))
            start = int(ch.get("start", "0")) * num / den
        except (ValueError, ZeroDivisionError):
            start = 0.0
        chapters.append({"start": start, "title": _unescape(ch.get("title", ""))})
    return tags, chapters


def file_metadata(ffmpeg: str, video: Path) -> tuple[dict[str, str], list[dict]]:
    r = _run([ffmpeg, "-v", "error", "-i", str(video), "-f", "ffmetadata", "-"], timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "replace").strip()[-300:] or "ffmpeg failed")
    return parse_ffmetadata(r.stdout.decode("utf-8", "replace"))


def same_chapters(in_file: list[dict], on_youtube: list[dict]) -> bool:
    """Same number of chapters, same titles, starts within a second of each other."""
    if len(in_file) != len(on_youtube):
        return False
    for f, y in zip(in_file, on_youtube):
        if abs(f["start"] - float(y.get("start_time") or 0)) > 1.0:
            return False
        if f["title"].strip() != str(y.get("title") or "").strip():
            return False
    return True


# ------------------------------------------------------------------ asking YouTube
def lookup_command(state: AppState, video_id: str) -> list[str]:
    s = state.settings
    cmd = [s.ytdlp_path, "--skip-download", "--dump-json", "--no-playlist", "--no-warnings",
           "--ignore-no-formats-error", "--color", "never"]
    if s.deno_path:
        cmd += ["--js-runtimes", f"deno:{s.deno_path}"]
    if s.cookies_file:
        cmd += ["--cookies", s.cookies_file]
    if s.cookies_browser:
        cmd += ["--cookies-from-browser", s.cookies_browser]
    return cmd + ["--", f"https://www.youtube.com/watch?v={video_id}"]


# ------------------------------------------------------------------ writing
def _ffmeta_escape(text: str) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", text)


def ffmetadata_chapters(chapters: list[dict], duration: float | None = None) -> str:
    lines = [";FFMETADATA1"]
    for i, ch in enumerate(chapters):
        start = float(ch.get("start_time") or 0)
        end = ch.get("end_time")
        if end is None:
            nxt = chapters[i + 1].get("start_time") if i + 1 < len(chapters) else duration
            end = nxt if nxt is not None else start + 1
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start * 1000)}",
                  f"END={int(float(end) * 1000)}", f"title={_ffmeta_escape(str(ch.get('title') or f'Chapter {i + 1}'))}"]
    return "\n".join(lines) + "\n"


def new_plot(old: str, description: str) -> str:
    """ytdl-sub writes "<video url>\\n\\n<description>"; keep the url line if it is there."""
    first, sep, _rest = old.partition("\n\n")
    if sep and first.startswith("http") and "\n" not in first:
        return f"{first}\n\n{description}"
    return description


_PLOT_RE = re.compile(r"(<plot>)(.*?)(</plot>)", re.DOTALL)


def update_nfo(nfo: Path, description: str) -> bool:
    """Replace the episode description in a ytdl-sub .nfo. Returns True if it changed."""
    text = nfo.read_text(encoding="utf-8")
    m = _PLOT_RE.search(text)
    if not m:
        return False
    old = html.unescape(m.group(2))
    plot = new_plot(old, description)
    if plot == old:
        return False
    escaped = html.escape(plot, quote=False)
    tmp = nfo.with_name(nfo.name + ".tmp")
    tmp.write_text(text[:m.start(2)] + escaped + text[m.end(2):], encoding="utf-8")
    tmp.replace(nfo)
    return True


def add_chapters(ffmpeg: str, video: Path, chapters: list[dict], duration: float | None,
                 tags: dict[str, str], on_proc: Callable | None = None) -> None:
    """Rewrite `video` in place with chapters (streams copied, not re-encoded)."""
    tmp = video.with_name(f"{video.stem}.chapters-tmp{video.suffix}")
    fd, meta = tempfile.mkstemp(suffix=".txt", prefix="redrip-chapters-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(ffmetadata_chapters(chapters, duration))
        cmd = [ffmpeg, "-v", "error", "-y", "-i", str(video), "-f", "ffmetadata", "-i", meta,
               "-map", "0", "-dn", "-map_metadata", "0", "-map_chapters", "1", "-c", "copy"]
        for k, v in tags.items():
            cmd += ["-metadata", f"{k}={v}"]
        r = _run(cmd + [str(tmp)], timeout=3 * 3600, on_proc=on_proc)
        if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            raise RuntimeError((r.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                               or f"ffmpeg exited with code {r.returncode}")
        os.replace(tmp, video)
    finally:
        try:
            os.unlink(meta)
        except OSError:
            pass
        try:
            tmp.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ bookkeeping
def _history_path() -> Path:
    return app_dir() / "chapter-checks.json"


def _load_history() -> dict:
    try:
        return json.loads(_history_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_history(history: dict, keep_days: int = 60) -> None:
    cutoff = (dt.datetime.now() - dt.timedelta(days=keep_days)).isoformat(timespec="seconds")
    history = {k: v for k, v in history.items() if v.get("checked", "") >= cutoff}
    tmp = _history_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(history, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(_history_path())


# ------------------------------------------------------------------ the check
class ChapterCheck:
    """Runs the whole check; stop() (from another thread) ends it early and kills a
    running ffmpeg / yt-dlp (a half-written file is deleted, the original is kept)."""

    def __init__(self, state: AppState, log: Callable[[str], None],
                 status: Callable[[str], None] | None = None, channels: list[str] | None = None,
                 force: bool = False):
        self.state = state
        self.log = log
        self.status = status or (lambda _t: None)
        self.channels = channels
        self.force = force  # ignore RECHECK_AFTER (the user asked for a check now)
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

    def _set_proc(self, proc):
        self._proc = proc
        if proc is not None and self._stop.is_set():
            proc.kill()

    def _sleep(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def run(self) -> Result:
        s = self.state.settings
        res = Result()
        days = max(1, s.chapter_check_days)
        if not s.ffmpeg_path or not Path(s.ffmpeg_path).is_file():
            self.log("Chapter check skipped: ffmpeg isn't set up (Settings).\n")
            return res
        if not s.ytdlp_path or not Path(s.ytdlp_path).is_file():
            self.log("Chapter check skipped: yt-dlp isn't set up (Settings → Download / update tools).\n")
            return res

        videos = recent_videos(self.state, days, self.channels)
        self.log(f"\n=== Checking for chapters added on YouTube after download "
                 f"({len(videos)} video{'s' if len(videos) != 1 else ''} from the last {days} days)\n")
        history = _load_history()
        now = dt.datetime.now()
        lookups = 0
        try:
            for c in videos:
                if self._stop.is_set():
                    res.stopped = True
                    break
                self.status(f"{c.channel}: {c.video.stem}")
                try:
                    tags, have = file_metadata(s.ffmpeg_path, c.video)
                except Exception as exc:
                    self.log(f"  ? {c.video.name}: couldn't read the file ({exc})\n")
                    res.failed += 1
                    continue
                n = len(have)
                # Chapters on YouTube can appear, or change, hours or days after the
                # upload, so videos in the window are compared with YouTube once a day
                # even when the file already has chapters.
                last = history.get(c.video_id, {}).get("checked")
                if not self.force and last and now - dt.datetime.fromisoformat(last) < RECHECK_AFTER:
                    res.recent += 1
                    ago = (now - dt.datetime.fromisoformat(last)).total_seconds() / 3600
                    self.log(f"  · {c.video.name}: {n} chapters in the file; compared with YouTube "
                             f"{ago:.0f} h ago, again on a later run\n")
                    continue
                if lookups >= MAX_LOOKUPS_PER_RUN:
                    self.log(f"  Stopping after {MAX_LOOKUPS_PER_RUN} YouTube lookups; the rest are "
                             "checked next run.\n")
                    break
                if lookups:
                    self._sleep(random.uniform(*LOOKUP_PAUSE_S))
                    if self._stop.is_set():
                        res.stopped = True
                        break
                lookups += 1
                res.checked += 1
                r = _run(lookup_command(self.state, c.video_id), timeout=180, on_proc=self._set_proc)
                if self._stop.is_set():
                    res.stopped = True
                    break
                err = (r.stderr or b"").decode("utf-8", "replace")
                if _BLOCK_RE.search(err):
                    self.log("  YouTube is blocking requests; the chapter check stops here and "
                             "continues next run.\n")
                    res.blocked = True
                    break
                try:
                    info = json.loads((r.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-1])
                except (ValueError, IndexError):
                    msg = err.strip().splitlines()[-1] if err.strip() else f"yt-dlp exited with code {r.returncode}"
                    self.log(f"  ✗ {c.video.name}: {msg}\n")
                    res.failed += 1
                    continue
                history[c.video_id] = {"checked": now.isoformat(timespec="seconds"), "chapters": 0}
                chapters = info.get("chapters") or []
                if not chapters:
                    note = " (left as they are)" if n else ""
                    self.log(f"  · {c.video.name}: {n} chapters in the file{note}, none on YouTube yet\n")
                    continue
                if same_chapters(have, chapters):
                    res.matched += 1
                    history[c.video_id]["chapters"] = n
                    self.log(f"  · {c.video.name}: {n} chapters, the same as on YouTube\n")
                    continue
                description = (info.get("description") or "").strip()
                new_tags = {}
                if description:
                    for k in _DESC_TAGS:
                        if k in tags:
                            new_tags[k] = new_plot(tags[k], description)
                verb = "replacing" if n else "adding"
                self.status(f"{c.channel}: {verb} chapters in {c.video.stem}")
                try:
                    add_chapters(s.ffmpeg_path, c.video, chapters, info.get("duration"), new_tags,
                                 on_proc=self._set_proc)
                except Exception as exc:
                    if self._stop.is_set():
                        res.stopped = True
                        break
                    hint = " (is the file open in Jellyfin or a player? It's retried next run.)" \
                        if isinstance(exc, PermissionError) else ""
                    self.log(f"  ✗ {c.video.name}: couldn't add chapters: {exc}{hint}\n")
                    history.pop(c.video_id, None)  # try again next run
                    res.failed += 1
                    continue
                history[c.video_id]["chapters"] = len(chapters)
                nfo_note = ""
                if c.nfo and description:
                    try:
                        if update_nfo(c.nfo, description):
                            nfo_note = ", description updated"
                    except Exception as exc:
                        nfo_note = f" (couldn't update the .nfo: {exc})"
                res.added.append(c.video.name)
                what = (f"replaced its {n} chapters with YouTube's {len(chapters)}" if n
                        else f"added {len(chapters)} chapters")
                self.log(f"  ✓ {c.video.name}: {what}{nfo_note}\n")
        finally:
            try:
                _save_history(history)
            except OSError:
                pass
        if res.stopped:
            self.log("  Chapter check stopped.\n")
        summary = (f"=== Chapter check: {len(res.added)} video{'s' if len(res.added) != 1 else ''} "
                   f"updated, {res.checked} looked up on YouTube")
        if res.matched:
            summary += f", {res.matched} already matched"
        if res.recent:
            summary += f", {res.recent} checked recently"
        if res.failed:
            summary += f", {res.failed} failed"
        self.log(summary + "\n")
        return res
