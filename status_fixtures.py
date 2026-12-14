"""Realistic status.json snapshots and systemd unit states, one per icon state.

Used by the tests and by the menu bar icon's demo mode. Every scenario is a
dict with:
  snapshot  what the driver would write to status.json (None: no file)
  unit      icloud.service's properties, as icloud_status.query_unit() returns
  reauth    True while './icloudctl reauth' runs
  restarts  NRestarts readings as (seconds before now, count), oldest first,
            to feed a StateHistory (see history())
  expect    the derive_state() id the scenario shows

Standard library only, Python 3.8+. File names are generic examples.
"""

import collections
import copy
import time

import icloud_status

DEMO_PID = 41234


def _base_snapshot(now, now_mono):
    """A healthy, idle, signed-in driver that last checked iCloud 4 minutes ago."""
    return {
        "schema_version": icloud_status.SCHEMA_VERSION,
        "pid": DEMO_PID,
        "started_at": now - 7200,
        "updated_at": now - 1,
        "heartbeat_mono": now_mono - 1,
        "seq": 912,
        "dropped_events": 0,
        "publisher_errors": 0,
        "phase": "running",
        "phase_detail": None,
        "startup_attempt": None,
        "mounted": True,
        "mountpoint": "/home/user/iCloud",
        "capabilities": ["refresh-signal"],
        "config": {"auto_sync": True, "warmup_mode": "background", "refresh_interval_s": 300, "upload_interval_s": 30},
        "paths": {"config": "/home/user/.config/icloud-linux/config.yaml", "log": "/home/user/.local/state/icloud-linux/icloud.log"},
        "auth": {"state": "ok", "reason": None, "since": None, "last_ok_at": now - 30},
        "conditions": {
            "network": {"state": "ok", "since": None, "summary": None},
            "server": {"state": "ok", "since": None, "summary": None},
            "disk_full": None,
            "environment": None,
        },
        "crawl": {
            "running": False,
            "reason": None,
            "generation": 73,
            "started_at": None,
            "folders_scanned": None,
            "entries_found": None,
            "manual_pending": False,
            "next_due_at": now + 60,
            "last": {
                "completed_at": now - 240,
                "duration_s": 702.3,
                "complete": True,
                "cancelled": False,
                "folders": 2030,
                "folders_failed": 0,
                "entries": 18450,
                "applied": {"added": 3, "changed": 1, "removed": 1, "detached": 0, "conflicts": 0},
                "error": None,
                "reason": "scheduled",
            },
        },
        "transfers": [],
        "transfers_total": 0,
        "queue": {
            "downloads_queued": 0,
            "downloads_retrying": 0,
            "background": {"done": 0, "queued": 0},
            "uploads_pending": 0,
            "uploads_blocked": 0,
            "uploads_pending_at": None,
            "local_change_at": now - 600,
            "last_upload_scan_at": now - 10,
        },
        "activity": [
            {"id": 5, "at": now - 120, "op": "uploaded", "path": "/Documents/report.pdf", "to": None, "count": None, "sample": None, "detail": None},
            {"id": 4, "at": now - 540, "op": "downloaded", "path": "/Photos/IMG_0042.jpg", "to": None, "count": 12, "sample": None, "detail": None},
            {"id": 3, "at": now - 1500, "op": "deleted", "path": "/Notes/old-draft.txt", "to": None, "count": None, "sample": None, "detail": None},
            {"id": 2, "at": now - 1860, "op": "remote_changes", "path": None, "to": None, "count": 5, "sample": ["budget.xlsx"], "detail": "3 added, 1 changed, 1 removed"},
            {"id": 1, "at": now - 3600, "op": "moved", "path": "/notes.md", "to": "/Archive/notes.md", "count": None, "sample": None, "detail": None},
        ],
        "problems": [],
        "problems_total": 0,
        "problems_hidden": 0,
        "suppressed_open_failures": 0,
    }


def _base_unit(now_mono):
    return {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Result": "success",
        "MainPID": DEMO_PID,
        "NRestarts": 0,
        "ExecMainStatus": 0,
        "ActiveEnterTimestampMonotonic": int((now_mono - 7200) * 1e6),
    }


def _stopped_unit(result="success", active="inactive", sub="dead", status=0):
    return {
        "LoadState": "loaded",
        "ActiveState": active,
        "SubState": sub,
        "Result": result,
        "MainPID": 0,
        "NRestarts": 0,
        "ExecMainStatus": status,
        "ActiveEnterTimestampMonotonic": 0,
    }


def _scenario(snapshot, unit, expect, reauth=False, restarts=()):
    return {"snapshot": snapshot, "unit": unit, "reauth": reauth, "restarts": list(restarts), "expect": expect}


def scenarios(now=None, now_mono=None):
    """Return an ordered dict of scenario name -> scenario (see the module docstring)."""
    now = time.time() if now is None else now
    now_mono = time.monotonic() if now_mono is None else now_mono
    result = collections.OrderedDict()

    def snap(**changes):
        data = _base_snapshot(now, now_mono)
        for dotted, value in changes.items():
            target = data
            keys = dotted.split("__")
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
        return data

    unit = _base_unit(now_mono)
    stopped_snapshot = snap(phase="stopped", mounted=False, heartbeat_mono=now_mono - 600, updated_at=now - 600)

    result["not-set-up"] = _scenario(None, dict(_stopped_unit(), LoadState="not-found"), "not_set_up")
    result["signing-in"] = _scenario(stopped_snapshot, _stopped_unit(), "signing_in", reauth=True)
    result["keeps-stopping"] = _scenario(
        None,
        dict(_stopped_unit(result="exit-code", active="activating", sub="auto-restart", status=1), NRestarts=3),
        "keeps_stopping",
        restarts=[(500, 1), (300, 2), (60, 3)],
    )
    result["restarting"] = _scenario(
        None, dict(_stopped_unit(result="exit-code", active="activating", sub="auto-restart", status=1), NRestarts=1),
        "restarting",
    )
    result["failed"] = _scenario(
        stopped_snapshot, _stopped_unit(result="exit-code", active="failed", sub="failed", status=1), "failed"
    )
    # Three changes didn't upload before it stopped.
    result["stopped"] = _scenario(
        snap(phase="stopped", mounted=False, heartbeat_mono=now_mono - 600, updated_at=now - 600,
             queue__uploads_pending=3, queue__uploads_pending_at=now - 900),
        _stopped_unit(), "stopped",
    )
    result["stopped-after-timeout"] = _scenario(
        stopped_snapshot, _stopped_unit(result="timeout", active="failed", sub="failed"), "stopped"
    )
    starting_unit = dict(unit, ActiveEnterTimestampMonotonic=int((now_mono - 20) * 1e6))
    result["starting"] = _scenario(None, starting_unit, "starting")
    result["waiting-for-network"] = _scenario(
        snap(phase="signing_in", phase_detail="waiting_for_network", startup_attempt=3, mounted=False,
             auth={"state": "unknown", "reason": None, "since": None, "last_ok_at": None}),
        dict(unit, ActiveEnterTimestampMonotonic=int((now_mono - 50) * 1e6)),
        "starting",
    )
    result["first-crawl"] = _scenario(
        snap(phase="preparing", phase_detail="first_crawl", mounted=False,
             crawl__running=True, crawl__reason="initial", crawl__folders_scanned=412, crawl__last=None),
        dict(unit, ActiveEnterTimestampMonotonic=int((now_mono - 300) * 1e6)),
        "starting",
    )
    result["status-unavailable"] = _scenario(None, unit, "status_unavailable")
    result["not-responding"] = _scenario(snap(heartbeat_mono=now_mono - 120), unit, "not_responding")
    result["needs-restart"] = _scenario(
        snap(conditions__environment={"since": now - 300, "summary": "Could not find a suitable TLS CA certificate bundle"}),
        unit, "needs_restart",
    )
    expired = {"state": "expired", "reason": "session_expired", "since": now - 900, "last_ok_at": now - 960}
    result["session-expired"] = _scenario(
        snap(auth=expired, suppressed_open_failures=2, queue__uploads_pending=3), unit, "sign_in"
    )
    for name, reason in (
        ("sign-in-required", "reauth_required"),
        ("terms-changed", "terms_required"),
        ("bad-credentials", "bad_credentials"),
        ("account-locked", "account_locked"),
    ):
        result[name] = _scenario(
            snap(auth={"state": "signed_out", "reason": reason, "since": now - 600, "last_ok_at": None},
                 capabilities=["refresh-signal"]),
            unit, "sign_in",
        )
    result["started-offline"] = _scenario(
        snap(auth={"state": "signed_out", "reason": "offline_at_startup", "since": now - 600, "last_ok_at": None}),
        unit, "offline",
    )
    result["offline"] = _scenario(
        snap(conditions__network={"state": "unreachable", "since": now - 200, "summary": "iCloud didn't respond"}),
        unit, "offline",
    )
    result["disk-full"] = _scenario(
        snap(conditions__disk_full={"since": now - 60, "free_bytes": 120 * 1000 * 1000}), unit, "disk_full"
    )
    result["icloud-errors"] = _scenario(
        snap(conditions__server={"state": "degraded", "since": now - 180, "summary": "iCloud server error (503)"}),
        unit, "icloud_errors",
    )
    result["throttled"] = _scenario(
        snap(
            queue__uploads_pending=3,
            queue__uploads_paused_until=now + 480,
            problems=[
                {"key": "upload:/Documents/budget.xlsx", "op": "upload", "path": "/Documents/budget.xlsx",
                 "category": "throttled", "summary": "iCloud is limiting requests", "count": 4,
                 "first_at": now - 900, "last_at": now - 1},
            ],
            problems_total=1,
        ),
        unit, "throttled",
    )
    result["download-stuck"] = _scenario(
        snap(
            transfers=[{"kind": "download", "state": "active", "cause": "background", "path": "/Videos/big.mov",
                        "started_at": now - 11400, "active_since": now - 11400, "size": 734003200},
                       {"kind": "download", "state": "waiting", "cause": "open", "path": "/Work/slides.key",
                        "started_at": now - 75, "active_since": None, "size": 5242880}],
            transfers_total=2,
            queue__downloads_queued=4,
        ),
        unit, "download_stuck",
    )
    result["problems"] = _scenario(
        snap(
            problems=[
                {"key": "upload:/Documents/Taxes 2025.pdf", "op": "upload", "path": "/Documents/Taxes 2025.pdf",
                 "category": "server", "summary": "iCloud server error (500)", "count": 12,
                 "first_at": now - 3000, "last_at": now - 30},
                {"key": "upload:/Drafts/notes.md", "op": "upload", "path": "/Drafts/notes.md",
                 "category": "blocked", "summary": "its folder isn't on iCloud yet", "count": 1,
                 "first_at": now - 120, "last_at": now - 120},
            ],
            problems_total=2,
            queue__uploads_pending=2,
            queue__uploads_blocked=1,
        ),
        unit, "problems",
    )
    result["syncing"] = _scenario(
        snap(
            transfers=[
                {"kind": "upload", "state": "active", "cause": "sync", "path": "/Documents/Finance/budget.xlsx",
                 "started_at": now - 12, "active_since": now - 12, "size": 48213},
                {"kind": "download", "state": "active", "cause": "background", "path": "/Photos/2025/IMG_0042.jpg",
                 "started_at": now - 3, "active_since": now - 3, "size": 3145728},
                {"kind": "download", "state": "waiting", "cause": "open", "path": "/Work/slides.key",
                 "started_at": now - 2, "active_since": None, "size": 5242880},
            ],
            transfers_total=3,
            queue__downloads_queued=105,
            queue__background={"done": 12, "queued": 105},
            queue__uploads_pending=1,
            crawl__running=True,
            crawl__reason="manual",
            crawl__generation=74,
            crawl__started_at=now - 100,
            crawl__folders_scanned=340,
            crawl__entries_found=4100,
            crawl__last__completed_at=now - 840,
            problems=[
                {"key": "download:/Videos/big.mov", "op": "download", "path": "/Videos/big.mov",
                 "category": "network", "summary": "iCloud didn't respond", "count": 4,
                 "first_at": now - 400, "last_at": now - 20},
            ],
            problems_total=1,
        ),
        unit, "syncing",
    )
    result["idle"] = _scenario(snap(), unit, "up_to_date")
    result["idle-checking"] = _scenario(
        snap(crawl__running=True, crawl__reason="scheduled", crawl__folders_scanned=1204, crawl__started_at=now - 300),
        unit, "up_to_date",
    )
    result["auto-sync-off"] = _scenario(
        snap(config__auto_sync=False, queue__uploads_pending=3, queue__local_change_at=now - 60), unit, "not_uploaded"
    )
    result["partial-check"] = _scenario(
        snap(crawl__last__complete=False, crawl__last__folders_failed=81, crawl__next_due_at=now + 300),
        unit, "up_to_date",
    )
    return result


def history(scenario, now_mono):
    """Return a StateHistory that has seen the scenario's NRestarts readings."""
    result = icloud_status.StateHistory()
    for seconds_ago, count in scenario["restarts"]:
        result.observe_unit(dict(scenario["unit"], NRestarts=count), now_mono - seconds_ago)
    return result


def derive(scenario, now=None, now_mono=None):
    """Run derive_state() on a scenario as the tray would."""
    now = time.time() if now is None else now
    now_mono = time.monotonic() if now_mono is None else now_mono
    return icloud_status.derive_state(
        copy.deepcopy(scenario["snapshot"]),
        scenario["unit"],
        now_mono,
        history(scenario, now_mono),
        now=now,
        reauth=scenario["reauth"],
    )
