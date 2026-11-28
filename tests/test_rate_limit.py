import subprocess
import sys
import time

import pytest

from redrip import configgen, quick, runner
from redrip.models import AppState, Settings


def _state(**kw):
    st = AppState()
    st.settings = Settings(library_dir="/lib", **kw)
    return st


def _base(st):
    return configgen.build_config(st)["presets"]["gui_base"]


def test_no_limits_by_default():
    base = _base(_state())
    assert "ratelimit" not in base.get("ytdl_options", {})
    assert "throttle_protection" not in base


def test_speed_limit_in_bytes_per_second():
    base = _base(_state(rate_limit_mbps=2.5))
    assert base["ytdl_options"]["ratelimit"] == int(2.5 * 1024 * 1024)


def test_videos_per_hour_lengthens_the_pause_after_each_video():
    base = _base(_state(videos_per_hour=20))  # one every 180 s
    assert base["throttle_protection"] == {"sleep_per_download_s": {"min": 162.0, "max": 198.0}}


def test_videos_per_hour_never_shortens_ytdl_subs_pauses():
    assert configgen.pause_per_video(Settings(videos_per_hour=600)) is None
    lo, hi = configgen.pause_per_video(Settings(videos_per_hour=150))  # 24 s gap
    assert lo >= 13.8 and hi >= 28.4


def test_videos_per_hour_ignored_without_throttle_protection():
    base = _base(_state(videos_per_hour=20, throttle_protection=False))
    assert "throttle_protection" not in base
    assert base["overrides"]["enable_throttle_protection"] is False


def test_quick_download_speed_limit():
    s = Settings(ytdlp_path="yt-dlp", rate_limit_mbps=1)
    cmd = quick.build_command(s, "https://youtu.be/x", "best", quick.default_folder())
    assert cmd[cmd.index("--limit-rate") + 1] == str(1024 * 1024)
    assert "--limit-rate" not in quick.build_command(Settings(ytdlp_path="y"), "https://youtu.be/x", "best",
                                                     quick.default_folder())


# A parent process that starts a child which keeps appending to a file: pausing the
# parent's tree must also stop the child (ffmpeg under yt-dlp under ytdl-sub).
_CHILD = "import time,sys\nwhile True:\n    open(sys.argv[1],'a').write('x')\n    time.sleep(0.02)\n"
_PARENT = "import subprocess,sys\nsubprocess.run([sys.executable,'-c',sys.argv[1],sys.argv[2]])\n"


def _size(path):
    return path.stat().st_size if path.exists() else 0


def test_pause_and_resume_a_process_tree(tmp_path):
    out = tmp_path / "ticks"
    proc = subprocess.Popen([sys.executable, "-c", _PARENT, _CHILD, str(out)])
    try:
        deadline = time.time() + 10
        while _size(out) < 5 and time.time() < deadline:
            time.sleep(0.05)
        assert _size(out) >= 5, "child didn't start"
        runner.suspend_tree(proc.pid)
        time.sleep(0.3)
        frozen = _size(out)
        time.sleep(0.6)
        assert _size(out) == frozen, "child kept running while paused"
        runner.resume_tree(proc.pid)
        time.sleep(0.6)
        assert _size(out) > frozen, "child didn't resume"
    finally:
        runner.resume_tree(proc.pid)
        runner.kill_tree(proc.pid)
        proc.wait(10)
