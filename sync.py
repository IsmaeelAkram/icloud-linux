#!/usr/bin/env python3
"""
sync.py — run "Sync Now" in the running driver and wait for the result.

Sends SIGUSR1 to the running icloud.service process. The driver uploads
pending local changes, then checks iCloud for changes, whatever auto_sync is
set to, and writes the result to ~/.local/state/icloud-linux/sync_done.
This script waits for that result.

Usage:
  ./icloudctl sync [--timeout SECONDS] [--quiet]
  .venv/bin/python sync.py [--timeout SECONDS] [--quiet]

Exit codes:
  0  Sync completed successfully
  1  Sync failed (the reason is printed), timed out, or the driver stopped
  2  Could not locate running driver process
"""

import argparse
import json
import os
import subprocess
import sys
import time


STATE_DIR = os.path.expanduser("~/.local/state/icloud-linux")
MARKER_FILE = os.path.join(STATE_DIR, "sync_done")
DEFAULT_TIMEOUT = 10800  # seconds (3 h — the first crawl of a large drive can take hours)
PROGRESS_INTERVAL = 60  # seconds between "still syncing" lines
# For results without monotonic times (older drivers): a result counts if its
# run started at most this long before the signal was sent.
CLOCK_SLACK = 2
NOT_SIGNED_IN = "not signed in"


def get_driver_pid():
    """Return PID of the running icloud.service process, or None."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "icloud.service", "--property=MainPID", "--value"],
            capture_output=True,
            text=True,
            check=True,
        )
        pid_str = result.stdout.strip()
        pid = int(pid_str)
        return pid if pid > 0 else None
    except (subprocess.CalledProcessError, ValueError):
        return None


def send_sigusr1(pid):
    """Send SIGUSR1 to the driver process."""
    import signal
    os.kill(pid, signal.SIGUSR1)


def driver_running(pid):
    """Return False once the driver process has exited."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def read_marker(path):
    """Return the driver's last sync result as a dict, or None if there is none."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            # Drivers before the JSON marker wrote only the completion time,
            # even when the crawl failed; treat that as ok, as before.
            data = {"completed_at": float(data), "ok": True}
        data["completed_at"] = float(data["completed_at"])
        data["started_at"] = float(data.get("started_at") or data["completed_at"])
        if "started_monotonic" in data:
            data["started_monotonic"] = float(data["started_monotonic"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return data


def started_after(marker, sent_at, sent_monotonic):
    """Return True if the marker's run started after the signal was sent."""
    if "started_monotonic" in marker:
        # CLOCK_MONOTONIC is system-wide on Linux and does not step with the
        # wall clock. The old marker was removed before the signal was sent,
        # so this one was written during this boot.
        return marker["started_monotonic"] >= sent_monotonic
    return marker["started_at"] >= sent_at - CLOCK_SLACK


def failure_reasons(marker):
    """Return short phrases explaining why a sync failed."""
    error = marker.get("error")
    if error == NOT_SIGNED_IN:
        return [error]
    reasons = [error] if error else []
    unfinished = int(marker.get("files_being_written") or 0)
    if unfinished:
        noun = "file is" if unfinished == 1 else "files are"
        reasons.append(f"{unfinished} {noun} still being written by a program and will be uploaded after that")
    remaining = int(marker.get("uploads_remaining") or 0) - unfinished
    if remaining > 0:
        noun = "change" if remaining == 1 else "changes"
        reasons.append(f"{remaining} local {noun} could not be uploaded")
    folders = int(marker.get("folders_failed") or 0)
    if folders:
        noun = "folder" if folders == 1 else "folders"
        reasons.append(f"{folders} {noun} in iCloud could not be listed")
    elif marker.get("refresh_ok") is False:
        reasons.append("checking iCloud for changes failed")
    return reasons or ["unknown error"]


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Make the running driver upload pending local changes and then "
            "check iCloud for changes, and wait for the result."
        )
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Seconds to wait for sync completion (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress output.",
    )
    args = parser.parse_args()

    def log(msg):
        if not args.quiet:
            print(msg, flush=True)

    # ── find driver ──────────────────────────────────────────────────────────
    pid = get_driver_pid()
    if pid is None:
        print("ERROR: icloud.service is not running. Start it with: icloudctl start", file=sys.stderr)
        sys.exit(2)

    log(f"icloud.service PID: {pid}")

    # ── remove stale marker so we can detect a fresh completion ─────────────
    try:
        os.remove(MARKER_FILE)
    except FileNotFoundError:
        pass

    # ── send signal ──────────────────────────────────────────────────────────
    log("Sending sync signal to driver...")
    sent_at = time.time()
    sent_monotonic = time.monotonic()
    try:
        send_sigusr1(pid)
    except ProcessLookupError:
        print("ERROR: Driver process not found (PID may be stale).", file=sys.stderr)
        sys.exit(2)
    except PermissionError:
        print("ERROR: Permission denied sending signal to driver.", file=sys.stderr)
        sys.exit(2)

    # ── wait for the result ──────────────────────────────────────────────────
    log(
        "Uploading pending local changes, then checking iCloud for changes "
        f"(timeout: {args.timeout}s)..."
    )
    started = time.monotonic()
    deadline = started + args.timeout
    next_progress = started + PROGRESS_INTERVAL
    poll_interval = 2

    while time.monotonic() < deadline:
        running = driver_running(pid)
        marker = read_marker(MARKER_FILE)
        # A run that began before the signal may have missed recent local
        # changes; the driver runs again for this request, so wait for that.
        if marker is not None and started_after(marker, sent_at, sent_monotonic):
            elapsed = int(time.monotonic() - started)
            if marker.get("ok"):
                log(f"Sync complete in ~{elapsed}s.")
                sys.exit(0)
            if marker.get("advice"):
                hint = marker["advice"]
            elif marker.get("error") == NOT_SIGNED_IN:
                hint = "Run './icloudctl auth' and then './icloudctl restart'."
            else:
                hint = "Check logs with: icloudctl logs"
            print(f"ERROR: Sync failed: {'; '.join(failure_reasons(marker))}. {hint}", file=sys.stderr)
            sys.exit(1)
        if not running:
            print(
                "ERROR: icloud.service stopped before the sync finished. "
                "Check logs with: icloudctl logs",
                file=sys.stderr,
            )
            sys.exit(1)
        if time.monotonic() >= next_progress:
            log(f"Still syncing after {int(time.monotonic() - started)}s...")
            next_progress += PROGRESS_INTERVAL
        time.sleep(poll_interval)

    print(
        f"ERROR: Sync did not complete within {args.timeout}s. "
        "Check logs with: icloudctl logs",
        file=sys.stderr,
    )
    sys.exit(1)


if __name__ == "__main__":
    main()
