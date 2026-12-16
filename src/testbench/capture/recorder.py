"""Continuous video recording for Android (scrcpy -> adb fallback), Desktop (ffmpeg gdigrab), and Web (.webm -> .mp4)."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from testbench.capture.artifact_validator import frame_health_check


def _stop_process_gracefully(proc: subprocess.Popen[bytes] | None, use_q: bool = False) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if use_q and proc.stdin:
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
            proc.wait(timeout=8)
            return
    except Exception:
        pass
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGINT)
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


class AndroidVideoRecorder:
    """Records an Android device/emulator screen into an HTML5-playable MP4."""

    def __init__(self, serial: str, out_mp4: Path, scrcpy_bin: str, adb_bin: str) -> None:
        self.serial = serial
        self.out_mp4 = out_mp4
        self.scrcpy_bin = scrcpy_bin
        self.adb_bin = adb_bin
        self._proc: subprocess.Popen[bytes] | None = None
        self._mode: str = "none"
        self._remote_path = "/sdcard/tb_record.mp4"

    def start(self) -> None:
        self.out_mp4.parent.mkdir(parents=True, exist_ok=True)
        scrcpy_exists = Path(self.scrcpy_bin).exists() or self.scrcpy_bin == "scrcpy"
        if scrcpy_exists:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            cmd = [
                self.scrcpy_bin,
                "--serial", self.serial,
                "--no-playback",
                "--no-audio",
                "--max-size", "1080",
                "--max-fps", "24",
                f"--record={self.out_mp4}",
            ]
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
                time.sleep(1.2)
                if self._proc.poll() is None:
                    self._mode = "scrcpy"
                    return
            except Exception:
                self._proc = None

        # Fallback: adb shell screenrecord (up to 180s)
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self._proc = subprocess.Popen(
            [self.adb_bin, "-s", self.serial, "shell", "screenrecord", "--bit-rate", "4000000", self._remote_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        self._mode = "adb"

    def stop(self) -> Path | None:
        raw_out: Path | None = None
        if self._mode == "scrcpy":
            _stop_process_gracefully(self._proc)
            time.sleep(0.6)
            if self.out_mp4.exists() and self.out_mp4.stat().st_size > 4096:
                raw_out = self.out_mp4

        elif self._mode == "adb":
            subprocess.run(
                [self.adb_bin, "-s", self.serial, "shell", "pkill", "-2", "screenrecord"],
                capture_output=True,
                timeout=10,
            )
            _stop_process_gracefully(self._proc)
            time.sleep(1.0)
            subprocess.run(
                [self.adb_bin, "-s", self.serial, "pull", self._remote_path, str(self.out_mp4)],
                capture_output=True,
                timeout=30,
            )
            subprocess.run(
                [self.adb_bin, "-s", self.serial, "shell", "rm", "-f", self._remote_path],
                capture_output=True,
                timeout=10,
            )
            if self.out_mp4.exists() and self.out_mp4.stat().st_size > 4096:
                raw_out = self.out_mp4

        if raw_out is not None:
            return normalize_mp4(raw_out, self.out_mp4)
        return None


class DesktopVideoRecorder:
    """Records a Windows Desktop application window via ffmpeg gdigrab."""

    def __init__(self, window_title: str, out_mp4: Path, ffmpeg_bin: str = "ffmpeg") -> None:
        self.window_title = window_title
        self.out_mp4 = out_mp4
        self.ffmpeg_bin = ffmpeg_bin
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self.out_mp4.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.ffmpeg_bin, "-y", "-loglevel", "error",
            "-f", "gdigrab", "-framerate", "12",
            "-i", f"title={self.window_title}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            str(self.out_mp4),
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.8)
        except Exception:
            self._proc = None

    def stop(self) -> Path | None:
        _stop_process_gracefully(self._proc, use_q=True)
        if self.out_mp4.exists() and self.out_mp4.stat().st_size > 4096:
            return self.out_mp4
        return None


def _find_clean_start_sec(src_video: Path, ffmpeg_bin: str = "ffmpeg") -> float:
    """Detect and trim leading blank or grey-padded startup frames (e.g. Chromium screencast frame 0)."""
    with tempfile.TemporaryDirectory(prefix="tb_trim_") as td:
        for sec in (0.0, 0.25, 0.5, 0.75, 1.0):
            fp = Path(td) / f"chk_{sec:.2f}.png"
            proc = subprocess.run(
                [
                    ffmpeg_bin, "-y", "-loglevel", "error",
                    "-ss", f"{sec:.2f}",
                    "-i", str(src_video),
                    "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709",
                    "-frames:v", "1", str(fp),
                ],
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and fp.exists():
                ok, _ = frame_health_check(fp)
                if ok:
                    return sec
    return 0.0


def normalize_mp4(src_video: Path, dst_mp4: Path, ffmpeg_bin: str = "ffmpeg") -> Path:
    """Normalize any Android/Desktop/Web recording into clean BT.709 H.264 MP4 (+faststart, no grey startup frame)."""
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    trim_sec = _find_clean_start_sec(src_video, ffmpeg_bin=ffmpeg_bin)
    tmp_out = dst_mp4.with_suffix(".norm.mp4")
    cmd = [ffmpeg_bin, "-y", "-loglevel", "error"]
    if trim_sec > 0.0:
        cmd.extend(["-ss", f"{trim_sec:.2f}"])
    cmd.extend(
        [
            "-i", str(src_video),
            "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(tmp_out),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, timeout=90)
    if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 4096:
        tmp_out.replace(dst_mp4)
        return dst_mp4
    tmp_out.unlink(missing_ok=True)
    return src_video


def transcode_to_mp4(src_video: Path, dst_mp4: Path, ffmpeg_bin: str = "ffmpeg") -> Path:
    """Convert Playwright .webm (or raw .mp4) into universally playable BT.709 H.264 .mp4."""
    return normalize_mp4(src_video, dst_mp4, ffmpeg_bin=ffmpeg_bin)
