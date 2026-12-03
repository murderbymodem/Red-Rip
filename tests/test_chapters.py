import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from redrip import chapters  # noqa: E402
from redrip.models import AppState, Subscription  # noqa: E402
from redrip.runlock import RunLock  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None or sys.platform == "win32",
                                  reason="needs ffmpeg (and a shell script as fake yt-dlp)")

YT_CHAPTERS = [
    {"start_time": 0.0, "end_time": 2.0, "title": "Intro"},
    {"start_time": 2.0, "end_time": 4.0, "title": "GTA VI = fun; #1"},
]
DESCRIPTION = "Stream from 12-2-26\nIntro: 00:00\nGTA VI: 00:02"


def test_parse_ffmetadata():
    text = (";FFMETADATA1\nmajor_brand=isom\nsynopsis=https://x\\\n\\\nold desc\nencoder=Lavf\n"
            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=10\ntitle=A \\= b\n"
            "[CHAPTER]\nTIMEBASE=1/90000\nSTART=900000\n")
    tags, chs = chapters.parse_ffmetadata(text)
    assert chs == [{"start": 0.0, "title": "A = b"}, {"start": 10.0, "title": ""}]
    assert tags["synopsis"] == "https://x\n\nold desc"
    assert tags["encoder"] == "Lavf"


def test_ffmetadata_chapters_escapes_and_fills_missing_end():
    text = chapters.ffmetadata_chapters(
        [{"start_time": 0, "title": "a=b;c"}, {"start_time": 5.5, "title": "end"}], duration=9)
    assert "title=a\\=b\\;c" in text
    assert "START=0\nEND=5500" in text
    assert "START=5500\nEND=9000" in text


def test_new_plot_keeps_ytdl_subs_url_line():
    assert chapters.new_plot("https://youtu.be/x\n\nold", "new") == "https://youtu.be/x\n\nnew"
    assert chapters.new_plot("just old text", "new") == "new"


def test_update_nfo(tmp_path):
    nfo = tmp_path / "e.nfo"
    nfo.write_text("<episodedetails>\n  <plot>https://y/v\n\nold &amp; short</plot>\n  <title>T</title>\n"
                   "</episodedetails>\n", encoding="utf-8")
    assert chapters.update_nfo(nfo, "new <desc> & more")
    text = nfo.read_text(encoding="utf-8")
    assert "<plot>https://y/v\n\nnew &lt;desc&gt; &amp; more</plot>" in text
    assert "<title>T</title>" in text
    assert not chapters.update_nfo(nfo, "new <desc> & more")  # unchanged


def _library(tmp_path, today, with_chapters_file=None):
    show = tmp_path / "lib" / "Chan"
    (show / "Season 2026").mkdir(parents=True)
    data = {}
    for vid, days_ago in (("new1", 1), ("old1", 30)):
        name = f"Season 2026/{vid}"
        data[vid] = {"upload_date": (today - dt.timedelta(days=days_ago)).isoformat(),
                     "extractor": "youtube", "file_names": [f"{name}.mp4", f"{name}.nfo"]}
    (show / ".ytdl-sub-Chan-download-archive.json").write_text(json.dumps(data))
    st = AppState()
    st.settings.library_dir = str(tmp_path / "lib")
    st.subscriptions = [Subscription("Chan", ["u"])]
    return st, show


def test_recent_videos_uses_download_history(tmp_path):
    today = dt.date(2026, 12, 3)
    st, show = _library(tmp_path, today)
    for vid in ("new1", "old1"):
        (show / "Season 2026" / f"{vid}.mp4").write_text("x")
    found = chapters.recent_videos(st, 7, today=today)
    assert [c.video_id for c in found] == ["new1"]
    assert found[0].nfo is None
    st.subscriptions[0].enabled = False
    assert chapters.recent_videos(st, 7, today=today) == []
    assert len(chapters.recent_videos(st, 7, channels=["Chan"], today=today)) == 1


@needs_ffmpeg
def test_chapter_check_adds_chapters_without_redownloading(tmp_path, monkeypatch):
    today = dt.date.today()
    st, show = _library(tmp_path, today)
    video = show / "Season 2026" / "new1.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=4:s=64x48", "-f", "lavfi",
                    "-i", "sine=d=4", "-c:v", "mpeg4", "-c:a", "aac", "-shortest",
                    "-metadata", "synopsis=https://www.youtube.com/watch?v=new1\n\nold", str(video)], check=True)
    (show / "Season 2026" / "new1.nfo").write_text(
        "<episodedetails><plot>https://www.youtube.com/watch?v=new1\n\nold</plot></episodedetails>",
        encoding="utf-8")
    calls = tmp_path / "calls.txt"
    fake = tmp_path / "yt-dlp"
    info = {"id": "new1", "duration": 4, "description": DESCRIPTION, "chapters": YT_CHAPTERS}
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> '{calls}'\ncat <<'JSON'\n{json.dumps(info)}\nJSON\n")
    fake.chmod(0o755)
    st.settings.ffmpeg_path, st.settings.ytdlp_path = FFMPEG, str(fake)
    monkeypatch.setattr(chapters, "_history_path", lambda: tmp_path / "history.json")
    monkeypatch.setattr(chapters, "LOOKUP_PAUSE_S", (0, 0))
    log = []

    res = chapters.ChapterCheck(st, log.append).run()
    assert res.added == ["new1.mp4"], "".join(log)
    args = calls.read_text()
    assert "--skip-download" in args and "watch?v=new1" in args
    tags, chs = chapters.file_metadata(FFMPEG, video)
    assert [c["title"] for c in chs] == ["Intro", "GTA VI = fun; #1"]
    assert tags["synopsis"] == f"https://www.youtube.com/watch?v=new1\n\n{DESCRIPTION}"
    assert "GTA VI: 00:02" in (show / "Season 2026" / "new1.nfo").read_text(encoding="utf-8")
    assert not list(show.rglob("*chapters-tmp*"))

    # Compared at most once a day...
    calls.unlink()
    log.clear()
    res = chapters.ChapterCheck(st, log.append).run()
    assert (res.checked, res.recent) == (0, 1) and not calls.exists()
    # ...and now the file matches YouTube: left alone
    mtime = video.stat().st_mtime_ns
    log.clear()
    res = chapters.ChapterCheck(st, log.append, force=True).run()
    assert (res.checked, res.matched, res.added) == (1, 1, [])
    assert "new1.mp4: 2 chapters, the same as on YouTube" in "".join(log)
    assert video.stat().st_mtime_ns == mtime


def _video_with_chapters(path, titles):
    """A 4 s test video with len(titles) equal chapters."""
    meta = path.with_suffix(".txt")
    meta.write_text(chapters.ffmetadata_chapters(
        [{"start_time": i * 4 / len(titles), "title": t} for i, t in enumerate(titles)], duration=4))
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=4:s=64x48", "-f", "ffmetadata",
                    "-i", str(meta), "-map", "0", "-map_chapters", "1", "-c:v", "mpeg4", str(path)], check=True)
    meta.unlink()


@needs_ffmpeg
def test_chapter_check_replaces_early_chapters(tmp_path, monkeypatch):
    """Downloaded before the uploader finished the chapters: one placeholder chapter."""
    st, show = _library(tmp_path, dt.date.today())
    video = show / "Season 2026" / "new1.mp4"
    _video_with_chapters(video, ["Chapter 1"])
    info = {"duration": 4, "chapters": YT_CHAPTERS}
    fake = tmp_path / "yt-dlp"
    fake.write_text(f"#!/bin/sh\ncat <<'JSON'\n{json.dumps(info)}\nJSON\n")
    fake.chmod(0o755)
    st.settings.ffmpeg_path, st.settings.ytdlp_path = FFMPEG, str(fake)
    monkeypatch.setattr(chapters, "_history_path", lambda: tmp_path / "history.json")
    log = []
    res = chapters.ChapterCheck(st, log.append).run()
    assert res.added == ["new1.mp4"], "".join(log)
    assert "replaced its 1 chapters with YouTube's 2" in "".join(log)
    _tags, chs = chapters.file_metadata(FFMPEG, video)
    assert [(c["start"], c["title"]) for c in chs] == [(0.0, "Intro"), (2.0, "GTA VI = fun; #1")]


@needs_ffmpeg
def test_chapter_check_keeps_file_chapters_when_youtube_has_none(tmp_path, monkeypatch):
    st, show = _library(tmp_path, dt.date.today())
    video = show / "Season 2026" / "new1.mp4"
    _video_with_chapters(video, ["A", "B"])
    fake = tmp_path / "yt-dlp"
    fake.write_text("#!/bin/sh\necho '{\"chapters\": []}'\n")
    fake.chmod(0o755)
    st.settings.ffmpeg_path, st.settings.ytdlp_path = FFMPEG, str(fake)
    monkeypatch.setattr(chapters, "_history_path", lambda: tmp_path / "history.json")
    before = video.read_bytes()
    log = []
    res = chapters.ChapterCheck(st, log.append).run()
    assert res.checked == 1 and not res.added
    assert "2 chapters in the file (left as they are), none on YouTube yet" in "".join(log)
    assert video.read_bytes() == before


@needs_ffmpeg
def test_chapter_check_remembers_videos_without_chapters(tmp_path, monkeypatch):
    today = dt.date.today()
    st, show = _library(tmp_path, today)
    video = show / "Season 2026" / "new1.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x48",
                    "-c:v", "mpeg4", str(video)], check=True)
    fake = tmp_path / "yt-dlp"
    fake.write_text("#!/bin/sh\necho '{\"id\": \"new1\", \"chapters\": null}'\n")
    fake.chmod(0o755)
    st.settings.ffmpeg_path, st.settings.ytdlp_path = FFMPEG, str(fake)
    monkeypatch.setattr(chapters, "_history_path", lambda: tmp_path / "history.json")
    before = video.read_bytes()
    assert chapters.ChapterCheck(st, lambda _t: None).run().checked == 1
    assert video.read_bytes() == before  # untouched
    log = []
    res = chapters.ChapterCheck(st, log.append).run()
    assert (res.checked, res.recent) == (0, 1)  # asked recently
    assert "1 checked recently" in "".join(log)
    assert chapters.ChapterCheck(st, lambda _t: None, force=True).run().checked == 1


def test_run_lock_is_exclusive(tmp_path):
    a, b = RunLock(tmp_path / "run.lock"), RunLock(tmp_path / "run.lock")
    assert a.acquire("the scheduled run")
    assert not b.acquire("the app window")
    assert b.holder().startswith("the scheduled run (started ")
    a.release()
    assert b.acquire("the app window")
    b.release()


def test_run_lock_released_when_process_exits(tmp_path):
    path = tmp_path / "run.lock"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
            "from redrip.runlock import RunLock\n"
            "assert RunLock(Path(sys.argv[2])).acquire('child')\n"
            "import os; os._exit(0)\n")  # exits without releasing
    subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve().parent.parent), str(path)],
                   check=True)
    lock = RunLock(path)
    assert lock.acquire("parent")
    lock.release()
