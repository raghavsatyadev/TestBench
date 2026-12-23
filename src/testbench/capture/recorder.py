"""Continuous video recording for Android (scrcpy -> adb fallback), Desktop (ffmpeg gdigrab), and Web (.webm -> .mp4)."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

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
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass


class AndroidVideoRecorder:
    """Records an Android device/emulator screen into an HTML5-playable MP4."""

    def __init__(
        self,
        serial: str,
        out_mp4: Path,
        scrcpy_bin: str,
        adb_bin: str,
        ffmpeg_bin: str = "ffmpeg",
    ) -> None:
        self.serial = serial
        self.out_mp4 = out_mp4
        self.scrcpy_bin = scrcpy_bin
        self.adb_bin = adb_bin
        self.ffmpeg_bin = ffmpeg_bin
        self._proc: subprocess.Popen[bytes] | None = None
        self._mode: str = "none"
        self._remote_path = "/sdcard/tb_record.mp4"
        self._start_ts: float = 0.0
        self.truncation_note: str = ""

    def start(self) -> None:
        self.out_mp4.parent.mkdir(parents=True, exist_ok=True)
        self._start_ts = time.monotonic()
        scrcpy_exists = Path(self.scrcpy_bin).exists() or self.scrcpy_bin == "scrcpy"
        if scrcpy_exists:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            cmd = [
                self.scrcpy_bin,
                "--serial", self.serial,
                "--no-playback",
                "--no-window",  # --no-playback alone still opens an empty icon window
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
                self._proc = None
            except Exception:
                _stop_process_gracefully(self._proc)
                self._proc = None
            except BaseException:
                _stop_process_gracefully(self._proc)
                self._proc = None
                self._mode = "none"
                raise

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
            if self._start_ts and (time.monotonic() - self._start_ts) >= 175.0:
                self.truncation_note = "adb screenrecord stops at 180s; recording may be truncated."
            try:
                subprocess.run(
                    [self.adb_bin, "-s", self.serial, "shell", "pkill", "-2", "screenrecord"],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            _stop_process_gracefully(self._proc)
            time.sleep(1.0)
            try:
                subprocess.run(
                    [self.adb_bin, "-s", self.serial, "pull", self._remote_path, str(self.out_mp4)],
                    capture_output=True,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                subprocess.run(
                    [self.adb_bin, "-s", self.serial, "shell", "rm", "-f", self._remote_path],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            if self.out_mp4.exists() and self.out_mp4.stat().st_size > 4096:
                raw_out = self.out_mp4

        if raw_out is not None:
            return normalize_mp4(raw_out, self.out_mp4, ffmpeg_bin=self.ffmpeg_bin)
        return None


class DesktopVideoRecorder:
    """Records a Windows Desktop application window cleanly (WGC/PrintWindow frames via cua-driver -> H.264 MP4).

    Legacy `ffmpeg gdigrab -i title=...` captures solid white on DirectX/Skia Compose Desktop windows.
    Sampling `get_window_state(include_accessibility_tree=False, display_only=True)` in a background thread
    captures hardware-accelerated Compose Desktop windows even behind other windows, with zero focus steal.
    """

    def __init__(
        self,
        window_title: str,
        out_mp4: Path,
        ffmpeg_bin: str = "ffmpeg",
        cua: Any = None,
        fps: float = 2.0,
    ) -> None:
        self.window_title = window_title
        self.out_mp4 = out_mp4
        self.ffmpeg_bin = ffmpeg_bin
        self.cua = cua
        self.fps = max(1.0, fps)
        self._proc: subprocess.Popen[bytes] | None = None
        self._stop_evt: Any = None
        self._thread: Any = None
        self._frames_dir: Path | None = None
        self._frame_count: int = 0
        self._start_ts: float = 0.0

    def start(self) -> None:
        self.out_mp4.parent.mkdir(parents=True, exist_ok=True)
        self._start_ts = time.time()
        if self.cua is not None:
            import threading

            self._frames_dir = self.out_mp4.parent / "_desktop_frames"
            self._frames_dir.mkdir(parents=True, exist_ok=True)
            self._stop_evt = threading.Event()
            self._frame_count = 0

            def _capture_one() -> None:
                win = self.cua.find_window(self.window_title)
                fp = self._frames_dir / f"frame_{self._frame_count:05d}.png"
                ok = self.cua.capture_window_screenshot(self.window_title, fp, win=win)
                if ok and fp.exists() and fp.stat().st_size > 256:
                    self._frame_count += 1

            # Capture initial frame synchronously so even short desktop flows always have frame 0
            _capture_one()

            def _loop() -> None:
                interval = 1.0 / self.fps
                while not self._stop_evt.is_set():
                    t0 = time.time()
                    _capture_one()
                    elapsed = time.time() - t0
                    self._stop_evt.wait(max(0.05, interval - elapsed))

            self._thread = threading.Thread(target=_loop, daemon=True)
            self._thread.start()
            return

        # Fallback: DWM-composited desktop capture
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
            _stop_process_gracefully(self._proc, use_q=True)
            self._proc = None
        except BaseException:
            _stop_process_gracefully(self._proc, use_q=True)
            self._proc = None
            raise

    def stop(self) -> Path | None:
        if self._stop_evt is not None and self._thread is not None:
            self._stop_evt.set()
            self._thread.join(timeout=8)
            frames = sorted(self._frames_dir.glob("frame_*.png")) if self._frames_dir else []
            if not frames:
                return None
            # Duplicate a single frame so video duration is always >= 1.5s
            if len(frames) == 1:
                import shutil

                shutil.copy2(frames[0], self._frames_dir / "frame_00001.png")
                frames = sorted(self._frames_dir.glob("frame_*.png"))
            elapsed = max(1.5, time.time() - self._start_ts)
            eff_fps = max(0.5, min(self.fps, len(frames) / elapsed))
            cmd = [
                self.ffmpeg_bin, "-y", "-loglevel", "error",
                "-framerate", f"{eff_fps:.3f}",
                "-i", str(self._frames_dir / "frame_%05d.png"),
                "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,scale='min(1920,iw)':-2,scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-r", "12",
                "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(self.out_mp4),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=60)
                ok_enc = proc.returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok_enc = False
            import shutil

            shutil.rmtree(self._frames_dir, ignore_errors=True)
            if ok_enc and self.out_mp4.exists() and self.out_mp4.stat().st_size > 4096:
                return self.out_mp4
            return None

        _stop_process_gracefully(self._proc, use_q=True)
        if self.out_mp4.exists() and self.out_mp4.stat().st_size > 4096:
            return self.out_mp4
        return None


def _find_clean_start_sec(src_video: Path, ffmpeg_bin: str = "ffmpeg") -> float:
    """Detect and trim leading blank or grey-padded startup frames (e.g. Chromium screencast frame 0)."""
    with tempfile.TemporaryDirectory(prefix="tb_trim_") as td:
        for sec in (0.0, 0.25, 0.5, 0.75, 1.0):
            fp = Path(td) / f"chk_{sec:.2f}.png"
            try:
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
            except (OSError, subprocess.SubprocessError):
                continue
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
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=90)
        if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 4096:
            tmp_out.replace(dst_mp4)
            return dst_mp4
    except (OSError, subprocess.SubprocessError):
        pass
    tmp_out.unlink(missing_ok=True)
    return src_video


def transcode_to_mp4(src_video: Path, dst_mp4: Path, ffmpeg_bin: str = "ffmpeg") -> Path:
    """Convert Playwright .webm (or raw .mp4) into universally playable BT.709 H.264 .mp4."""
    return normalize_mp4(src_video, dst_mp4, ffmpeg_bin=ffmpeg_bin)
