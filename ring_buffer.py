#!/usr/bin/env python3
"""
Ring Buffer Daemon — continuous RTSP recording with circular segments.

Maintains a rolling window of video from the camera's RTSP stream using
ffmpeg's segment muxer with -c copy (near-zero CPU — just remuxes H.264).

This ensures we always have the last ~16 seconds of footage. When a
detection event arrives (3-10s after it happened), other components
extract the right frame from the buffer.

Resource usage:
    CPU:  ~0% (copy codec, no transcoding)
    RAM:  ~8-16 MB in /tmp (tmpfs)
    Net:  one persistent RTSP connection

Usage:
    python3 ring_buffer.py
    python3 ring_buffer.py --config my-settings.yaml   # instead of /etc/depth-camera.yaml
"""

import argparse
import logging
import signal
import subprocess
import sys
import time
from pathlib import Path

from config import load_config
from notifications import ping_healthcheck

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

HEARTBEAT_INTERVAL_S = 60


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("ring-buffer")

# ---------------------------------------------------------------------------
# ffmpeg management
# ---------------------------------------------------------------------------

running = True


def handle_signal(signum, _frame):
    global running
    log.info(f"Signal {signum} — shutting down")
    running = False


def build_ffmpeg_cmd(config):
    cam = config["camera"]
    ring = config["ring_buffer"]
    return [
        "ffmpeg",
        "-loglevel", "warning",
        "-rtsp_transport", cam["rtsp_transport"],
        # Socket I/O timeout (µs). Without it ffmpeg blocks forever on a
        # camera that keeps the TCP session open but stops sending.
        "-timeout", str(ring["stale_timeout"] * 1_000_000),
        "-i", cam["rtsp_url"],
        "-c", "copy",
        "-an",
        "-f", "segment",
        "-segment_time", str(ring["segment_seconds"]),
        "-segment_wrap", str(ring["segment_count"]),
        "-reset_timestamps", "1",
        str(Path(ring["dir"]) / "seg_%03d.ts"),
    ]


def last_completed_at(ring_dir, since=0.0):
    """When ffmpeg last finished a segment at or after `since`, or None.

    The segment muxer can only start a new file at a keyframe, so the newest
    file is the one still being written and the second newest ended at the
    last cut. Its mtime is when that happened.

    Passing the ffmpeg launch time as `since` ignores leftovers from a previous
    process, which would otherwise look fresh for a few seconds after a restart.
    """
    mtimes = sorted(
        (seg.stat().st_mtime for seg in Path(ring_dir).glob("seg_*.ts")),
        reverse=True,
    )
    if len(mtimes) < 2 or mtimes[1] < since:
        return None
    return mtimes[1]


def ring_is_healthy(ring_dir, stale_timeout, since=0.0):
    """True if ffmpeg finished a segment at or after `since`, under stale_timeout ago.

    This checks finished segments, not the one being written. When the camera
    keeps sending video but no usable keyframe, the current file keeps growing
    while nothing new can be extracted. That has lasted for minutes, and a
    check on the newest file saw nothing wrong. A new RTSP session gets
    keyframes again within seconds, so a restart is the fix.
    """
    completed = last_completed_at(ring_dir, since)
    return completed is not None and (time.time() - completed) < stale_timeout


def stop_process(proc):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    global running

    parser = argparse.ArgumentParser(description="RTSP ring buffer daemon")
    parser.add_argument("--config", "-c", help="local settings file layered over config.yaml (default /etc/depth-camera.yaml)")
    args = parser.parse_args()

    config = load_config(args.config)
    ring = config["ring_buffer"]
    if ring["segment_count"] < 2:
        # One file is always the one being written: nothing would ever count
        # as finished, so the ring would restart forever and no frame could
        # be extracted from it.
        log.warning(f"ring_buffer.segment_count is {ring['segment_count']}; "
                    "using 2, the minimum")
        ring["segment_count"] = 2
    heartbeat_url = config.get("notifications", {}).get("ring_buffer_heartbeat_url") or None
    buffer_seconds = ring["segment_count"] * ring["segment_seconds"]

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    Path(ring["dir"]).mkdir(parents=True, exist_ok=True)
    cmd = build_ffmpeg_cmd(config)

    log.info("=" * 50)
    log.info("Depth Camera — Ring Buffer")
    log.info(f"  Camera:   {config['camera']['rtsp_url'][:40]}...")
    log.info(f"  Ring dir: {ring['dir']}")
    log.info(f"  Buffer:   {ring['segment_count']} x {ring['segment_seconds']}s "
             f"= {buffer_seconds}s")
    log.info("=" * 50)

    proc = None

    while running:
        log.info("Starting ffmpeg ring buffer...")
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
        except FileNotFoundError:
            log.error("ffmpeg not found — install: sudo apt install ffmpeg")
            sys.exit(1)

        log.info(f"ffmpeg started (pid={proc.pid})")
        startup_grace = True
        launched_at = time.time()
        startup_deadline = launched_at + ring["startup_timeout"]
        last_heartbeat = 0.0

        while running:
            time.sleep(5)

            if proc.poll() is not None:
                stderr = proc.stderr.read().decode(errors="replace")[-500:] if proc.stderr else ""
                log.warning(f"ffmpeg exited (code={proc.poll()}): {stderr}")
                break

            if ring_is_healthy(ring["dir"], ring["stale_timeout"], since=launched_at):
                if startup_grace:
                    log.info("Ring buffer active — segments completing")
                    startup_grace = False
                now = time.time()
                if now - last_heartbeat >= HEARTBEAT_INTERVAL_S:
                    ping_healthcheck(heartbeat_url)
                    last_heartbeat = now
            elif not startup_grace:
                completed = last_completed_at(ring["dir"], since=launched_at)
                since_cut = (f"in {time.time() - completed:.0f}s"
                             if completed is not None else "since launch")
                log.warning(f"Ring buffer stale: no segment finished {since_cut} "
                            "— restarting ffmpeg")
                stop_process(proc)
                break
            elif time.time() >= startup_deadline:
                # Without this, an ffmpeg that hangs before its first segment
                # stays in the grace period forever (happened Oct 2026: 5 days).
                log.warning(f"No segment finished within {ring['startup_timeout']}s of "
                            "startup — restarting ffmpeg")
                stop_process(proc)
                break

        if proc is not None:
            stop_process(proc)

        if running:
            log.info(f"Restarting in {ring['restart_delay']}s...")
            time.sleep(ring["restart_delay"])

    log.info("Ring buffer stopped.")


if __name__ == "__main__":
    main()
