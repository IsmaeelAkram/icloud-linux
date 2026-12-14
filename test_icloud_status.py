"""Tests for icloud_status.py. Standard library only: also runs under /usr/bin/python3."""

import copy
import io
import json
import logging
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

import icloud_status
import status_fixtures
from icloud_status import StatusPublisher, StateHistory, derive_state


NOW = 1765390000.0
MONO = 50000.0


class FakeClock:
    def __init__(self, now=NOW, mono=MONO):
        self.now = now
        self.mono = mono

    def time(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds


class FakeState:
    def __init__(self):
        self.dirty = 0
        self.count_calls = 0

    def count_dirty(self):
        self.count_calls += 1
        return self.dirty


class BlockingState(FakeState):
    """count_dirty() blocks, once *block* is set, until the test sets *release*."""

    def __init__(self, release):
        super().__init__()
        self.block = False
        self.entered = threading.Event()
        self.release = release

    def count_dirty(self):
        if self.block:
            self.entered.set()
            self.release.wait(30)
        return super().count_dirty()


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.02)
    return False


class FakeEngine:
    """The engine attributes the publisher reads."""

    def __init__(self):
        self.auth_expired_since = None
        self.last_api_ok_at = None
        self.environment_error = None
        self.crawl_status = None
        self.crawl_last = None
        self.last_upload_scan_at = None
        self.transfers = {}
        self.transfers_lock = threading.Lock()
        self.downloads_lock = threading.Lock()
        self.scheduled_downloads = set()
        self.download_retry_timers = {}
        self.state = FakeState()
        self.pending_uploads = 0
        self.unsent = []

    def unsent_changes(self):
        return [(False, path) for path in self.unsent] + [(False, "/%d" % n) for n in range(self.pending_uploads)]

    def keep(self, *paths):
        """Changes of these wait to be sent."""
        self.unsent = list(paths)
        self.state.dirty = len(paths)


class BlockingEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.state = BlockingState(self.release)


def fake_icloudctl(test, directory):
    """Start a process whose command line looks like 'bash .../icloudctl reauth'; return its pid."""
    script = os.path.join(directory, "icloudctl")
    with open(script, "w", encoding="utf-8") as handle:
        handle.write("import time\ntime.sleep(60)\n")
    proc = subprocess.Popen([sys.executable, script, "reauth"], stdin=subprocess.DEVNULL)
    test.addCleanup(proc.wait)
    test.addCleanup(proc.kill)
    return proc.pid


def fake_fs(engine=None):
    return types.SimpleNamespace(
        sync_engine=engine,
        auth_failure=None,
        api=object() if engine is not None else None,
        cache_dir=None,
        mounted_at=None,
        network_wait_attempt=None,
        manual_sync_running=False,
        sync_requested=threading.Event(),
        stopping=threading.Event(),
        control_thread=None,
    )


def write_raw(path, data, mode=0o600):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(data if isinstance(data, str) else json.dumps(data))
    os.chmod(path, mode)


def snapshot(**changes):
    """A trusted, healthy snapshot at NOW/MONO (from the idle fixture)."""
    data = status_fixtures.scenarios(NOW, MONO)["idle"]["snapshot"]
    for dotted, value in changes.items():
        target = data
        keys = dotted.split("__")
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
    return data


def unit(**changes):
    data = status_fixtures._base_unit(MONO)
    data.update(changes)
    return data


DEFAULT_UNIT = object()


def state_of(snap, unit_props=DEFAULT_UNIT, history=None, reauth=False, now=NOW, mono=MONO, is_alive=None):
    unit_props = unit() if unit_props is DEFAULT_UNIT else unit_props
    return derive_state(snap, unit_props, mono, history, now=now, reauth=reauth, is_alive=is_alive)


class StatusPathTests(unittest.TestCase):
    def test_override_wins(self):
        env = {"ICLOUD_STATUS_PATH": "/tmp/somewhere/status.json", "XDG_RUNTIME_DIR": "/run/user/1000"}
        self.assertEqual(icloud_status.status_path(env, uid=1000), "/tmp/somewhere/status.json")

    def test_xdg_runtime_dir(self):
        env = {"XDG_RUNTIME_DIR": "/run/user/1000", "HOME": "/home/user"}
        self.assertEqual(icloud_status.status_path(env, uid=1000), "/run/user/1000/icloud-linux/status.json")
        self.assertEqual(icloud_status.reauth_pid_path(env, uid=1000), "/run/user/1000/icloud-linux/reauth.pid")

    def test_run_user_when_owned(self):
        uid = os.getuid()
        fake = os.stat_result((stat.S_IFDIR | 0o700, 0, 0, 0, uid, 0, 0, 0, 0, 0))
        with mock.patch("icloud_status.os.stat", return_value=fake):
            path = icloud_status.status_path({"HOME": "/home/user"}, uid=uid)
        self.assertEqual(path, "/run/user/%d/icloud-linux/status.json" % uid)

    def test_run_user_owned_by_someone_else_falls_back_to_home(self):
        fake = os.stat_result((stat.S_IFDIR | 0o700, 0, 0, 0, 4242, 0, 0, 0, 0, 0))
        with mock.patch("icloud_status.os.stat", return_value=fake):
            path = icloud_status.status_path({"HOME": "/home/user", "XDG_RUNTIME_DIR": "relative"}, uid=1000)
        self.assertEqual(path, "/home/user/.local/state/icloud-linux/status.json")


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-status-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dir = os.path.join(self.root, "icloud-linux")
        self.path = os.path.join(self.dir, "status.json")


class WriterTests(TempDirCase):
    def test_file_is_0600_in_a_0700_directory_whatever_the_umask(self):
        old = os.umask(0)
        try:
            icloud_status.write_status_file(self.path, {"a": 1})
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        with open(self.path, encoding="ascii") as handle:
            self.assertEqual(json.load(handle), {"a": 1})
        self.assertEqual(os.listdir(self.dir), ["status.json"])

    def test_existing_open_directory_is_tightened(self):
        os.makedirs(self.dir)
        os.chmod(self.dir, 0o755)
        icloud_status.write_status_file(self.path, {})
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)

    def test_an_override_elsewhere_keeps_its_directory_mode(self):
        # ICLOUD_STATUS_PATH=$HOME/status.json must not tighten $HOME.
        os.chmod(self.root, 0o755)
        path = os.path.join(self.root, "status.json")
        icloud_status.write_status_file(path, {})
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        # A directory it creates is made private (0700, not 0500), whatever its name.
        created = os.path.join(self.root, "new")
        old = os.umask(0o277)
        try:
            icloud_status.write_status_file(os.path.join(created, "status.json"), {})
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(created).st_mode), 0o700)

    def test_symlinked_directory_is_refused(self):
        real = os.path.join(self.root, "real")
        os.makedirs(real)
        os.symlink(real, self.dir)
        with self.assertRaises(OSError):
            icloud_status.write_status_file(self.path, {})
        self.assertEqual(os.listdir(real), [])

    def test_non_ascii_names_are_escaped_and_nan_refused(self):
        icloud_status.write_status_file(self.path, {"path": "/Fotos/caf\u00e9.jpg"})
        with open(self.path, "rb") as handle:
            self.assertIn(b"\\u00e9", handle.read())
        with self.assertRaises(ValueError):
            icloud_status.write_status_file(self.path, {"x": float("nan")})
        self.assertEqual(sorted(os.listdir(self.dir)), ["status.json"])

    def test_stray_temp_files_older_than_a_minute_are_removed(self):
        os.makedirs(self.dir)
        old = os.path.join(self.dir, ".status-old.tmp")
        new = os.path.join(self.dir, ".status-new.tmp")
        other = os.path.join(self.dir, "keep.tmp")
        for name in (old, new, other):
            write_raw(name, "{}")
        os.utime(old, (NOW - 120, NOW - 120))
        os.utime(new, (NOW - 10, NOW - 10))
        os.utime(other, (NOW - 120, NOW - 120))
        self.assertEqual(icloud_status.remove_stray_tmp_files(self.dir, now=NOW), 1)
        self.assertEqual(sorted(os.listdir(self.dir)), [".status-new.tmp", "keep.tmp"])


class ReaderTests(TempDirCase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.dir, mode=0o700)

    def test_reads_and_coerces_a_valid_file(self):
        write_raw(self.path, snapshot())
        data, problem = icloud_status.load_snapshot(self.path)
        self.assertIsNone(problem)
        self.assertEqual(data["phase"], "running")
        self.assertEqual(data["pid"], status_fixtures.DEMO_PID)
        self.assertFalse(data["newer_schema"])

    def test_rejects_a_symlink(self):
        target = os.path.join(self.dir, "elsewhere.json")
        write_raw(target, snapshot())
        os.symlink(target, self.path)
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "is a symlink"))

    def test_rejects_a_file_others_can_read(self):
        write_raw(self.path, snapshot(), mode=0o644)
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "readable or writable by other users"))

    def test_rejects_a_file_owned_by_another_user(self):
        write_raw(self.path, snapshot())
        with mock.patch("icloud_status.os.getuid", return_value=os.getuid() + 1):
            self.assertEqual(icloud_status.load_snapshot(self.path), (None, "owned by another user"))

    def test_rejects_a_file_over_1_mib(self):
        write_raw(self.path, '{"schema_version": 1, "pad": "' + "x" * (2 * 1024 * 1024) + '"}')
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "too large"))

    def test_rejects_a_fifo_without_blocking(self):
        os.mkfifo(self.path, 0o600)
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "not a regular file"))

    def test_missing_garbled_and_foreign_content(self):
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "missing"))
        write_raw(self.path, "{not json")
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "not valid JSON"))
        write_raw(self.path, "[1, 2]")
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "not a status file"))
        write_raw(self.path, '{"phase": "running"}')
        self.assertEqual(icloud_status.load_snapshot(self.path), (None, "not a status file"))
        write_raw(self.path, b"\xff\xfe".decode("latin-1"))
        self.assertIsNone(icloud_status.read_snapshot(self.path))

    def test_newer_schema_is_flagged(self):
        write_raw(self.path, snapshot(schema_version=2))
        self.assertTrue(icloud_status.read_snapshot(self.path)["newer_schema"])

    def test_parse_error_keeps_last_good_snapshot_for_two_heartbeats(self):
        clock = FakeClock()
        reader = icloud_status.SnapshotReader(self.path, monotonic=clock.monotonic)
        write_raw(self.path, snapshot())
        self.assertIsNotNone(reader.read())
        write_raw(self.path, "{torn")
        clock.advance(icloud_status.PARSE_ERROR_GRACE_SECONDS)
        self.assertEqual(reader.read()["phase"], "running")
        clock.advance(1)
        self.assertIsNone(reader.read())

    def test_a_missing_file_is_not_bridged(self):
        reader = icloud_status.SnapshotReader(self.path, monotonic=FakeClock().monotonic)
        write_raw(self.path, snapshot())
        reader.read()
        os.unlink(self.path)
        self.assertIsNone(reader.read())


def _junk(rng, depth=0):
    choices = [
        None, True, False, 0, -1, 1, 2 ** 70, 1.5, float("inf"), float("-inf"), "", "x", "/a/b",
        "running", "\u202e\u0007evil", [], {}, ["/x"], {"state": "ok"}, 1e308,
    ]
    if depth < 2 and rng.random() < 0.3:
        if rng.random() < 0.5:
            return [_junk(rng, depth + 1) for _ in range(rng.randint(0, 4))]
        return {rng.choice(["state", "path", "kind", "op", "count", "since", "x"]): _junk(rng, depth + 1)
                for _ in range(rng.randint(0, 4))}
    return rng.choice(choices)


def _mutate(rng, value):
    """Replace, drop or garble random parts of a nested structure, in place."""
    if isinstance(value, dict):
        for key in list(value):
            roll = rng.random()
            if roll < 0.15:
                del value[key]
            elif roll < 0.35:
                value[key] = _junk(rng)
            else:
                _mutate(rng, value[key])
    elif isinstance(value, list):
        for index in range(len(value)):
            if rng.random() < 0.3:
                value[index] = _junk(rng)
            else:
                _mutate(rng, value[index])


class FuzzTests(unittest.TestCase):
    def test_random_snapshots_and_units_never_raise(self):
        rng = random.Random(20261210)
        scenarios = list(status_fixtures.scenarios(NOW, MONO).values())
        states = set()
        for _ in range(1500):
            scenario = rng.choice(scenarios)
            snap = copy.deepcopy(scenario["snapshot"]) if scenario["snapshot"] is not None else {}
            props = copy.deepcopy(scenario["unit"])
            _mutate(rng, snap)
            _mutate(rng, props)
            if rng.random() < 0.05:
                snap = _junk(rng)
            if rng.random() < 0.05:
                props = _junk(rng)
            coerced = icloud_status.coerce_snapshot(snap)
            history = StateHistory()
            history.observe_unit(props, MONO - 100)
            history.observe_unit(props, MONO)
            # The real function, without derive_state()'s safety net.
            result = icloud_status._derive_state(snap, props, MONO, history, NOW, rng.random() < 0.1, None)
            states.add(result["id"])
            self.assertIsInstance(result["headline"], str)
            icloud_status.summary_lines(result, snap, NOW)
            if coerced is not None:
                self.assertEqual(icloud_status.coerce_snapshot(coerced)["phase"], coerced["phase"])
        self.assertGreater(len(states), 8)

    def test_wrong_types_count_as_unknown(self):
        data = icloud_status.coerce_snapshot({
            "schema_version": 1, "pid": "41234", "phase": 3, "mounted": "yes",
            "transfers": [{"kind": "download", "path": "relative"}, "x", {"kind": "teleport", "path": "/a"}],
            "auth": {"state": "maybe", "reason": "something new"},
            "queue": {"downloads_queued": -5, "uploads_pending": 2.5},
        })
        self.assertIsNone(data["pid"])
        self.assertIsNone(data["phase"])
        self.assertIsNone(data["mounted"])
        self.assertEqual(data["transfers"], [])
        self.assertEqual(data["auth"], {"state": "unknown", "reason": "unknown", "since": None, "last_ok_at": None})
        self.assertIsNone(data["queue"]["downloads_queued"])
        self.assertIsNone(data["queue"]["uploads_pending"])


class DeriveStateTableTests(unittest.TestCase):
    """Every row of the state table, in order of precedence."""

    def test_every_fixture_shows_its_state(self):
        for name, scenario in status_fixtures.scenarios(NOW, MONO).items():
            with self.subTest(name):
                self.assertEqual(status_fixtures.derive(scenario, NOW, MONO)["id"], scenario["expect"])

    def test_icons_and_attention_per_row(self):
        expected = {
            "not_set_up": ("dialog-error-symbolic", True),
            "signing_in": ("emblem-synchronizing-symbolic", False),
            "keeps_stopping": ("dialog-error-symbolic", True),
            "restarting": ("dialog-warning-symbolic", False),
            "failed": ("dialog-error-symbolic", True),
            "stopped": ("media-playback-pause-symbolic", False),
            "starting": ("emblem-synchronizing-symbolic", False),
            "status_unavailable": ("weather-overcast-symbolic", False),
            "not_responding": ("dialog-error-symbolic", True),
            "needs_restart": ("dialog-error-symbolic", True),
            "sign_in": ("dialog-warning-symbolic", True),
            "disk_full": ("dialog-error-symbolic", True),
            "offline": ("network-offline-symbolic", False),
            "icloud_errors": ("dialog-warning-symbolic", False),
            "throttled": ("dialog-warning-symbolic", False),
            "download_stuck": ("dialog-warning-symbolic", False),
            "problems": ("dialog-warning-symbolic", False),
            "syncing": ("emblem-synchronizing-symbolic", False),
            "not_uploaded": ("weather-overcast-symbolic", False),
            "up_to_date": ("weather-overcast-symbolic", False),
        }
        seen = set()
        for name, scenario in status_fixtures.scenarios(NOW, MONO).items():
            result = status_fixtures.derive(scenario, NOW, MONO)
            with self.subTest(name):
                self.assertEqual((result["icon"], result["attention"]), expected[result["id"]])
            seen.add(result["id"])
        self.assertEqual(seen, set(expected))

    # Row 1
    def test_not_set_up_beats_everything(self):
        result = state_of(snapshot(), unit(LoadState="not-found"), reauth=True)
        self.assertEqual((result["row"], result["headline"]), (1, "iCloud Drive isn't set up"))

    # Row 2
    def test_signing_in_beats_a_failed_unit(self):
        result = state_of(None, unit(ActiveState="failed", Result="exit-code"), reauth=True)
        self.assertEqual(result["id"], "signing_in")

    # Row 3
    def test_two_restarts_within_ten_minutes_keep_stopping(self):
        history = StateHistory()
        for seconds_ago, count in ((900, 5), (500, 6), (30, 7)):
            history.observe_unit(unit(NRestarts=count), MONO - seconds_ago)
        self.assertEqual(state_of(None, unit(ActiveState="activating", SubState="auto-restart"), history)["id"],
                         "keeps_stopping")

    def test_restarts_older_than_ten_minutes_do_not_count(self):
        history = StateHistory()
        for seconds_ago, count in ((1300, 5), (1200, 6), (30, 7)):
            history.observe_unit(unit(NRestarts=count), MONO - seconds_ago)
        self.assertEqual(state_of(snapshot(), unit(), history)["id"], "up_to_date")

    def test_a_decrease_in_nrestarts_is_a_reset(self):
        history = StateHistory()
        for seconds_ago, count in ((500, 5), (400, 6), (300, 0), (30, 1)):
            history.observe_unit(unit(NRestarts=count), MONO - seconds_ago)
        self.assertFalse(history.keeps_stopping(MONO))
        self.assertEqual(state_of(snapshot(), unit(), history)["id"], "up_to_date")

    # Row 4
    def test_auto_restart_substates_are_restarting(self):
        for sub in icloud_status.AUTO_RESTART_SUBSTATES:
            for active in ("activating", "failed", "inactive"):
                with self.subTest(sub=sub, active=active):
                    result = state_of(None, unit(ActiveState=active, SubState=sub, Result="exit-code"))
                    self.assertEqual(result["id"], "restarting")

    # Rows 5 and 6
    def test_failed_unless_the_stop_timed_out(self):
        failed = state_of(None, unit(ActiveState="failed", SubState="failed", Result="exit-code", ExecMainStatus=1))
        self.assertEqual(failed["id"], "failed")
        self.assertIn("exit code 1", failed["detail"])
        timeout = state_of(None, unit(ActiveState="failed", SubState="failed", Result="timeout"))
        self.assertEqual((timeout["id"], timeout["attention"]), ("stopped", False))
        for active in ("inactive", "deactivating"):
            self.assertEqual(state_of(snapshot(), unit(ActiveState=active))["id"], "stopped")

    # Row 7
    def test_starting_within_the_grace_period_or_during_startup_phases(self):
        entered = unit(ActiveEnterTimestampMonotonic=int((MONO - 10) * 1e6))
        self.assertEqual(state_of(None, entered)["id"], "starting")
        self.assertEqual(state_of(snapshot(pid=999), entered)["id"], "starting")
        self.assertEqual(state_of(None, unit(ActiveState="activating", SubState="start"))["id"], "starting")
        for phase in icloud_status.STARTUP_PHASES:
            with self.subTest(phase=phase):
                self.assertEqual(state_of(snapshot(phase=phase))["id"], "starting")

    # Row 8
    def test_status_unavailable_outside_the_grace_period(self):
        self.assertEqual(state_of(None)["id"], "status_unavailable")
        self.assertEqual(state_of(snapshot(pid=999))["id"], "status_unavailable")
        newer = state_of(snapshot(schema_version=2))
        self.assertEqual(newer["id"], "status_unavailable")
        self.assertIn("Update the status icon", newer["detail"])
        self.assertEqual(state_of(snapshot(heartbeat_mono=MONO + 50))["id"], "status_unavailable")

    def test_status_file_false_is_mentioned_only_for_an_active_unit_without_a_file(self):
        missing = state_of(None)
        self.assertEqual(missing["headline"], "iCloud Drive is running")
        self.assertIn("status_file: false", missing["detail"])
        foreign = state_of(snapshot(pid=999))
        self.assertEqual(foreign["headline"], "iCloud Drive is running")
        self.assertNotIn("status_file", foreign["detail"])
        reloading = state_of(None, unit(ActiveState="reloading"))
        self.assertIn("status_file: false", reloading["detail"])

    def test_without_systemd_or_a_status_file_nothing_claims_it_runs(self):
        for is_alive in (None, icloud_status.pid_alive):
            with self.subTest(is_alive=is_alive):
                result = state_of(None, None, is_alive=is_alive)
                self.assertEqual(result["id"], "status_unavailable")
                self.assertEqual(result["headline"], "iCloud Drive status unavailable")
                self.assertEqual(result["detail"], "Couldn't ask systemd and no status file was found.")
        ended = state_of(snapshot(), None, is_alive=lambda pid: False)
        self.assertEqual(ended["headline"], "iCloud Drive status unavailable")
        self.assertNotIn("status_file", ended["detail"])

    # Row 9
    def test_stale_heartbeat_from_the_main_pid_is_not_responding(self):
        self.assertEqual(state_of(snapshot(heartbeat_mono=MONO - 30))["id"], "up_to_date")
        self.assertEqual(state_of(snapshot(heartbeat_mono=MONO - 31))["id"], "not_responding")
        # A stale file from another process is just unavailable.
        self.assertEqual(state_of(snapshot(heartbeat_mono=MONO - 31, pid=999))["id"], "status_unavailable")

    def test_stale_heartbeat_inside_the_grace_period_is_starting(self):
        entered = unit(ActiveEnterTimestampMonotonic=int((MONO - 5) * 1e6))
        self.assertEqual(state_of(snapshot(heartbeat_mono=MONO - 120), entered)["id"], "starting")

    # Row 10
    def test_needs_restart_beats_sign_in(self):
        snap = snapshot(
            conditions__environment={"since": NOW, "summary": "x"},
            auth={"state": "signed_out", "reason": "bad_credentials"},
        )
        self.assertEqual(state_of(snap)["id"], "needs_restart")
        env_failure = snapshot(auth={"state": "signed_out", "reason": "environment_error"})
        self.assertEqual(state_of(env_failure)["id"], "needs_restart")

    # Row 11
    def test_sign_in_headlines_per_reason(self):
        cases = {
            ("expired", "session_expired"): "iCloud session expired",
            ("expired", None): "iCloud session expired",
            ("expired", "terms_required"): "Apple's iCloud terms changed",
            ("signed_out", "reauth_required"): "iCloud sign-in required",
            ("signed_out", "terms_required"): "Apple's iCloud terms changed",
            ("signed_out", "bad_credentials"): "Apple ID or password not accepted",
            ("signed_out", "account_locked"): "Your Apple Account is locked",
            ("signed_out", "server_error"): "Couldn't sign in to iCloud",
            ("signed_out", "something-new"): "iCloud sign-in required",
        }
        for (auth_state, reason), headline in cases.items():
            with self.subTest(auth_state=auth_state, reason=reason):
                snap = snapshot(auth={"state": auth_state, "reason": reason}, conditions__disk_full={"free_bytes": 1})
                result = state_of(snap)
                self.assertEqual((result["id"], result["headline"]), ("sign_in", headline))

    # Row 12
    def test_disk_full_beats_offline_and_errors(self):
        snap = snapshot(
            conditions__disk_full={"since": NOW, "free_bytes": 1000},
            conditions__network={"state": "unreachable"},
            auth={"state": "signed_out", "reason": "offline_at_startup"},
        )
        result = state_of(snap)
        self.assertEqual(result["id"], "disk_full")
        self.assertIn("1 kB free", result["detail"])

    # Row 13
    def test_offline_at_startup_and_unreachable(self):
        started = state_of(snapshot(auth={"state": "signed_out", "reason": "offline_at_startup"}))
        self.assertEqual((started["id"], started["attention"], started["headline"]),
                         ("offline", False, "iCloud Drive started offline"))
        lost = state_of(snapshot(conditions__network={"state": "unreachable"}, conditions__server={"state": "degraded"}))
        self.assertEqual((lost["id"], lost["reason"]), ("offline", "network"))

    # Row 14
    def test_server_errors(self):
        self.assertEqual(state_of(snapshot(conditions__server={"state": "degraded"}))["id"], "icloud_errors")

    # Row 15
    def test_waiting_as_icloud_is_limiting_requests(self):
        def state(**queue):
            return state_of(snapshot(**{"queue__" + key: value for key, value in queue.items()}))

        self.assertEqual(state(downloads_queued=4, downloads_retrying=1, downloads_paused_until=NOW + 1800)["detail"],
                         "It goes on with background downloads in 30 min.")
        both = state(uploads_pending=1, uploads_paused_until=NOW + 5, downloads_retrying=1, downloads_paused_until=NOW + 120)
        self.assertEqual(both["detail"], "It goes on with uploads in 1 min and background downloads in 2 min.")
        # Something else goes on meanwhile, nothing waits, or the pause is over.
        self.assertEqual(state(uploads_pending=1, downloads_queued=1, downloads_paused_until=NOW + 120)["id"], "syncing")
        self.assertEqual(state(uploads_paused_until=NOW + 120)["id"], "up_to_date")
        self.assertEqual(state(uploads_pending=1, uploads_paused_until=NOW - 1)["id"], "syncing")

    # Row 16
    def test_download_stuck_threshold_scales_with_size(self):
        def active(seconds, size):
            return snapshot(transfers=[{
                "kind": "download", "state": "active", "cause": "open", "path": "/Videos/big.mov",
                "started_at": NOW - seconds, "active_since": NOW - seconds, "size": size,
            }], transfers_total=1)

        self.assertEqual(state_of(active(899, 0))["id"], "syncing")
        self.assertEqual(state_of(active(901, 0))["id"], "download_stuck")
        # 1 GB at 200 kB/s is 5,000 s.
        self.assertEqual(state_of(active(4000, 10 ** 9))["id"], "syncing")
        self.assertEqual(state_of(active(5001, 10 ** 9))["id"], "download_stuck")

    # Row 17
    def test_items_cant_sync_after_ten_minutes_and_three_tries(self):
        def problem(age, count, category="server"):
            return {"key": "k", "op": "upload", "path": "/a.txt", "category": category, "summary": "x",
                    "count": count, "first_at": NOW - age, "last_at": NOW}

        self.assertEqual(state_of(snapshot(problems=[problem(600, 3)]))["headline"], "1 item can't sync")
        self.assertEqual(state_of(snapshot(problems=[problem(600, 2)]))["id"], "up_to_date")
        self.assertEqual(state_of(snapshot(problems=[problem(599, 9)]))["id"], "up_to_date")
        blocked = state_of(snapshot(problems=[problem(1, 1, "blocked"), problem(700, 4)]))
        self.assertEqual(blocked["headline"], "2 items can't sync")

    # Rows 18 to 20
    def test_what_counts_as_syncing(self):
        waiting = {"kind": "download", "state": "waiting", "cause": "open", "path": "/a.txt"}
        cases = [
            (snapshot(transfers=[waiting], transfers_total=1), "Syncing 1 item"),
            (snapshot(queue__downloads_queued=105), "Syncing 105 items"),
            (snapshot(queue__uploads_pending=3, queue__uploads_blocked=1), "Syncing 2 items"),
            (snapshot(queue__local_change_at=NOW - 1, queue__last_upload_scan_at=NOW - 5), "Syncing\u2026"),
            (snapshot(crawl__manual_pending=True), icloud_status.CHECKING_HEADLINE),
            (snapshot(crawl__running=True, crawl__reason="manual"), icloud_status.CHECKING_HEADLINE),
            (snapshot(crawl__running=True, queue__downloads_queued=2), "Syncing 2 items"),
            (snapshot(queue__downloads_retrying=2), "Syncing 2 items"),  # They wait for the next try.
        ]
        for snap, headline in cases:
            with self.subTest(headline=headline):
                self.assertEqual(state_of(snap)["headline"], headline)
        quiet = [
            snapshot(queue__local_change_at=NOW - 1, queue__last_upload_scan_at=None, config__auto_sync=False),
            snapshot(queue__uploads_pending=1, queue__uploads_blocked=1),
            snapshot(crawl__running=True, crawl__reason="scheduled"),
            snapshot(crawl__running=True, crawl__reason="startup"),
        ]
        for snap in quiet:
            self.assertEqual(state_of(snap)["id"], "up_to_date")

    def test_changes_that_wait_for_you(self):
        snap = snapshot(queue__uploads_pending=3, config__auto_sync=False)
        state = state_of(snap)
        self.assertEqual((state["id"], state["headline"]), ("not_uploaded", "3 changes aren't uploaded"))
        self.assertEqual(icloud_status.summary_lines(state, snap, NOW), [
            "Automatic sync is off \u00b7 3 changes upload when you check iCloud for changes",
        ])
        snap["queue"]["uploads_pending"] = 1
        self.assertEqual(state_of(snap)["headline"], "1 change isn't uploaded")
        snap["crawl"].update(running=True, reason="manual", folders_scanned=3)
        state = state_of(snap)
        self.assertEqual(state["headline"], icloud_status.CHECKING_HEADLINE)
        self.assertEqual(icloud_status.summary_lines(state, snap, NOW), ["Signed in \u00b7 checked 3 of ~2,030 folders"])

    def test_check_that_failed(self):
        snap = snapshot(crawl__last__error="iCloud didn't respond", crawl__last__complete=False,
                        crawl__next_due_at=NOW + 7200)
        self.assertEqual(icloud_status.summary_lines(state_of(snap), snap, NOW), ["Last check failed \u00b7 will retry in 2 h"])

    def test_syncing_turns_on_after_1s_and_off_after_5s(self):
        history = StateHistory()
        busy = snapshot(queue__downloads_queued=1)
        idle = snapshot()
        self.assertEqual(state_of(busy, history=history, mono=MONO)["id"], "syncing")  # first call: as is
        self.assertEqual(state_of(idle, history=history, mono=MONO + 1)["id"], "syncing")
        self.assertEqual(state_of(idle, history=history, mono=MONO + 5.9)["id"], "syncing")
        self.assertEqual(state_of(idle, history=history, mono=MONO + 6)["id"], "up_to_date")
        self.assertEqual(state_of(busy, history=history, mono=MONO + 7)["id"], "up_to_date")
        self.assertEqual(state_of(busy, history=history, mono=MONO + 8)["id"], "syncing")

    def test_problems_beat_syncing(self):
        problem = {"key": "k", "op": "download", "path": "/a", "category": "network", "summary": "x",
                   "count": 5, "first_at": NOW - 900, "last_at": NOW}
        self.assertEqual(state_of(snapshot(problems=[problem], queue__downloads_queued=4))["id"], "problems")

    # Row 18 and liveness without systemd
    def test_without_systemd_the_writer_must_be_alive(self):
        self.assertEqual(state_of(snapshot(), None, is_alive=lambda pid: True)["id"], "up_to_date")
        self.assertEqual(state_of(snapshot(), None, is_alive=lambda pid: False)["id"], "status_unavailable")
        stopped = snapshot(phase="stopped")
        self.assertEqual(state_of(stopped, None, is_alive=lambda pid: True)["id"], "stopped")

    def test_bad_input_gives_a_neutral_state(self):
        with mock.patch("icloud_status._derive_state", side_effect=RuntimeError("bug")):
            result = derive_state(snapshot(), unit(), MONO)
        self.assertEqual(result["id"], "status_unavailable")


class SanitizeTests(unittest.TestCase):
    def test_cuts_response_bodies(self):
        self.assertEqual(
            icloud_status.sanitize_summary('Request failed (500) {"error": "secret-request-id"}'),
            "Request failed (500)",
        )
        self.assertEqual(icloud_status.sanitize_summary("Bad gateway: <html><body>..."), "Bad gateway")
        self.assertEqual(icloud_status.sanitize_summary("Oops <!DOCTYPE html>"), "Oops")

    def test_redacts_the_apple_id_and_other_addresses(self):
        text = icloud_status.sanitize_summary(
            "Login failed for Someone@Example.COM; contact other.person@example.org",
            apple_id="someone@example.com",
        )
        self.assertEqual(text, "Login failed for <apple-id>; contact <email>")

    def test_urls_keep_only_their_host(self):
        text = icloud_status.sanitize_summary(
            "500 Server Error for url: https://p31-drivews.icloud.com:443/retrieveItemDetailsInFolders"
            "?clientBuildNumber=1&dsid=12345678901&clientId=abc-def (retrying)"
        )
        self.assertEqual(text, "500 Server Error for url: https://p31-drivews.icloud.com/\u2026 (retrying)")
        self.assertEqual(icloud_status.sanitize_summary("see https://user:secret@example.com"),
                         "see https://example.com")

    def test_caps_length_and_strips_controls(self):
        text = icloud_status.sanitize_summary("a\u202e\x1b[31m" + "b" * 500)
        self.assertEqual(len(text), icloud_status.SUMMARY_LIMIT)
        self.assertTrue(text.endswith("\u2026"))
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)

    def test_never_raises(self):
        class Unprintable:
            def __str__(self):
                raise ValueError("no")

        self.assertEqual(icloud_status.sanitize_summary(Unprintable()), "")


class PublisherCase(TempDirCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.engine = FakeEngine()
        self.fs = fake_fs(self.engine)
        self.publisher = self.make_publisher(self.fs)
        self.writes = 0
        real_write = icloud_status.write_status_file

        def counting_write(path, data):
            self.writes += 1
            real_write(path, data)

        patcher = mock.patch("icloud_status.write_status_file", side_effect=counting_write)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_publisher(self, fs, **kwargs):
        kwargs.setdefault("config", {"auto_sync": True, "warmup_mode": "background",
                                     "refresh_interval_s": 300, "upload_interval_s": 30})
        return StatusPublisher(
            fs, self.path, apple_id="someone@example.com", clock=self.clock.time,
            monotonic=self.clock.monotonic, **kwargs
        )

    def event(self, event, cause="open", **fields):
        self.publisher.handler.push(("event", self.clock.now, event, fields, cause))

    def error(self, op, path, category, text="boom", code=None):
        self.publisher.handler.push(("error", self.clock.now, op, path, category, text, code))

    def tick(self, advance=1.0, force=False):
        self.clock.advance(advance)
        self.publisher.tick(force=force)
        return self.read()

    def read(self):
        with open(self.path, encoding="ascii") as handle:
            return json.load(handle)


class PublisherWriteTests(PublisherCase):
    def test_first_tick_writes_a_complete_snapshot(self):
        data = self.tick(0)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(data["phase"], "starting")
        self.assertEqual(data["heartbeat_mono"], self.clock.mono)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(icloud_status.read_snapshot(self.path)["auth"]["state"], "ok")
        state = derive_state(icloud_status.read_snapshot(self.path), unit(MainPID=os.getpid()), self.clock.mono,
                             now=self.clock.now)
        self.assertEqual(state["id"], "starting")

    def test_writes_on_change_at_most_once_per_tick_and_heartbeats_every_5s(self):
        self.tick(0)
        self.assertEqual(self.writes, 1)
        for second in range(1, 5):
            self.tick()
        self.assertEqual(self.writes, 1, "nothing changed")
        data = self.tick()
        self.assertEqual((self.writes, data["seq"]), (2, 2), "heartbeat after 5 s")
        for index in range(500):
            self.event("file-sync-complete", path="/Documents/file-%d.txt" % index)
        data = self.tick()
        self.assertEqual(self.writes, 3)
        self.assertEqual(len(data["activity"]), icloud_status.MAX_ACTIVITY)
        self.assertEqual(data["activity"][0]["path"], "/Documents/file-499.txt")

    def test_phase_change_is_written_at_once(self):
        self.tick(0)
        self.publisher.set_phase("signing_in")
        self.assertTrue(self.publisher._wake.is_set())
        self.assertEqual(self.tick(0.1, force=True)["phase"], "signing_in")

    def test_stop_writes_phase_stopped_once(self):
        self.tick(0)
        self.publisher.stop(final=True)
        self.assertEqual(self.read()["phase"], "stopped")
        self.publisher.set_phase("running")
        self.publisher.stop(final=True)
        self.assertEqual(self.read()["phase"], "stopped")
        self.assertEqual(self.publisher.phase, "stopped")

    def test_a_failing_fold_step_keeps_heartbeating(self):
        self.tick(0)
        with mock.patch.object(StatusPublisher, "_fold_event", side_effect=RuntimeError("bug")), \
                mock.patch.object(icloud_status.logger, "warning") as warning:
            for _ in range(3):
                self.event("file-sync-complete", path="/a.txt")
                data = self.tick(5)
        self.assertEqual(data["seq"], 4)
        self.assertEqual(data["heartbeat_mono"], self.clock.mono)
        self.assertEqual(data["publisher_errors"], 3)
        self.assertEqual(warning.call_count, 1, "errors are logged at most every 10 minutes")

    def test_a_failing_collect_step_keeps_heartbeating(self):
        first = self.tick(0)
        with mock.patch.object(StatusPublisher, "_collect", side_effect=RuntimeError("bug")), \
                mock.patch.object(icloud_status.logger, "warning"):
            data = self.tick(5)
        self.assertEqual(data["seq"], first["seq"] + 1)
        self.assertEqual(data["publisher_errors"], 1)
        self.assertEqual(data["phase"], "starting")

    def test_an_unwritable_directory_never_raises(self):
        blocker = os.path.join(self.root, "not-a-dir")
        write_raw(blocker, "x")
        publisher = self.make_publisher(self.fs)
        publisher.path = os.path.join(blocker, "status.json")
        with mock.patch.object(icloud_status.logger, "warning"):
            publisher.tick()
            self.clock.advance(5)
            publisher.tick()
        self.assertEqual(publisher.publisher_errors, 2)

    def test_start_routes_note_and_log_records_and_stop_detaches(self):
        self.publisher.start()
        try:
            self.assertIs(icloud_status._sink, self.publisher.handler)
            icloud_status.note("file-sync-complete", {"path": "/Documents/a.txt"})
            icloud_status.note("file-sync-complete", {"path": "/Documents/ignored.txt"}, level=logging.DEBUG)
            logging.getLogger("icloud").warning(
                "Conflict", extra={"icloud_event": "conflict",
                                   "icloud_fields": {"path": "/b.txt", "target_path": "/b.txt.local-conflict"}}
            )
            logging.getLogger("icloud").error("A line without an event")
        finally:
            self.publisher.stop(final=True)
        self.assertIsNone(icloud_status._sink)
        self.assertNotIn(self.publisher.handler, logging.getLogger("icloud").handlers)
        data = self.read()
        self.assertEqual([(row["op"], row["path"]) for row in data["activity"]],
                         [("conflict", "/b.txt"), ("uploaded", "/Documents/a.txt")])
        self.assertEqual(data["phase"], "stopped")

    def test_queue_overflow_is_counted(self):
        handler = icloud_status.StatusHandler(limit=3, reserved=0)
        for index in range(5):
            handler.push(index)
        self.assertEqual(handler.dropped, 2)
        self.assertEqual(list(handler.drain()), [0, 1, 2])

    def test_a_flood_of_events_cannot_crowd_out_completions(self):
        handler = icloud_status.StatusHandler()
        with mock.patch.object(icloud_status, "_sink", handler):
            for index in range(200000):
                icloud_status.note("file-op:create", {"path": "/many/%d" % index})
            icloud_status.note("file-sync-complete", {"path": "/Documents/report.pdf"})
            icloud_status.note_error("upload", "/b.txt", "server", RuntimeError("boom"))
        limit, reserved = icloud_status.QUEUE_LIMIT, icloud_status.QUEUE_RESERVED
        self.assertEqual(handler.dropped, 200000 - (limit - reserved) + 1)
        items = list(handler.drain())
        self.assertEqual(len(items), limit - reserved + 1)
        self.assertEqual(items[-1][2:4], ("file-sync-complete", {"path": "/Documents/report.pdf"}))

    def test_stop_never_waits_on_a_blocked_pending_count(self):
        engine = BlockingEngine()
        publisher = StatusPublisher(fake_fs(engine), self.path, interval=0.02)
        publisher.start()
        self.addCleanup(engine.release.set)
        engine.state.block = True
        publisher._pending_counted_mono = None  # due at the next tick
        self.assertTrue(engine.state.entered.wait(5), "the publisher thread never counted")
        started = time.monotonic()
        publisher.stop(final=True)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(self.read()["phase"], "stopped")
        self.assertIsNone(icloud_status._sink)
        engine.release.set()
        publisher.thread.join(5)
        self.assertEqual(self.read()["phase"], "stopped", "the released thread writes nothing more")

    def test_stop_with_a_stuck_tick_writes_from_the_last_snapshot(self):
        engine = FakeEngine()
        publisher = StatusPublisher(fake_fs(engine), self.path, interval=0.02)
        publisher.start()
        publisher.set_phase("running")
        self.assertTrue(wait_for(lambda: self.read()["phase"] == "running"))
        engine.downloads_lock.acquire()  # the next tick waits in _collect, holding _tick_lock

        def unblock():
            engine.downloads_lock.release()
            publisher.thread.join(5)

        self.addCleanup(unblock)
        time.sleep(0.2)
        started = time.monotonic()
        publisher.stop(final=True)
        self.assertLess(time.monotonic() - started, 3.5)
        data = self.read()
        self.assertEqual(data["phase"], "stopped")
        self.assertEqual(data["auth"]["state"], "ok")


class PublisherFoldingTests(PublisherCase):
    def activity(self, data):
        return [(row["op"], row["path"], row["count"]) for row in data["activity"]]

    def test_background_downloads_fold_into_one_row_per_ten_minutes(self):
        for name in ("a", "b", "c"):
            self.event("hydrate-complete", cause="background", path="/Photos/%s.jpg" % name, source="remote")
        data = self.tick()
        self.assertEqual(self.activity(data), [("downloaded", "/Photos/c.jpg", 3)])
        self.event("hydrate-complete", cause="open", path="/Work/slides.key", source="remote")
        self.event("hydrate-complete", cause="background", path="/Photos/d.jpg", source="remote")
        data = self.tick()
        self.assertEqual(self.activity(data), [("downloaded", "/Photos/d.jpg", 4), ("downloaded", "/Work/slides.key", None)])
        self.clock.advance(icloud_status.BACKGROUND_FOLD_SECONDS)
        self.event("hydrate-complete", cause="background", path="/Photos/e.jpg", source="remote")
        data = self.tick()
        self.assertEqual(self.activity(data)[0], ("downloaded", "/Photos/e.jpg", 1))
        self.assertEqual(len(data["activity"]), 3)

    def test_revalidation_is_one_refreshed_on_open_row(self):
        self.event("hydrate-complete", cause="revalidate", path="/Notes/todo.txt", source="remote")
        self.event("revalidate-refreshed", path="/Notes/todo.txt")
        self.event("hydrate-complete", cause="open", path="/new.txt", source="local")
        data = self.tick()
        self.assertEqual(self.activity(data), [("refreshed_on_open", "/Notes/todo.txt", None)])

    def test_moves_renames_deletes_folders(self):
        self.event("move-complete", path="/a.txt", target_path="/b.txt")
        self.event("move-complete", path="/b.txt", target_path="/Archive/b.txt")
        self.event("delete-complete", path="/old.txt")
        self.event("directory-create-complete", path="/New Folder")
        data = self.tick()
        self.assertEqual(
            [(row["op"], row["path"], row["to"]) for row in data["activity"]],
            [("folder_created", "/New Folder", None), ("deleted", "/old.txt", None),
             ("moved", "/b.txt", "/Archive/b.txt"), ("renamed", "/a.txt", "/b.txt")],
        )

    def test_one_remote_changes_row_per_crawl(self):
        for index in range(1300):
            self.event("remote-materialize", cause="open", path="/Photos/IMG_%04d.jpg" % index)
        self.engine.crawl_last = {
            "generation": 7, "completed_at": self.clock.now, "complete": True, "folders": 40,
            "folders_failed": 0, "entries": 2000,
            "applied": {"added": 1290, "changed": 6, "removed": 4, "detached": 0, "conflicts": 0},
            "samples": ["IMG_0000.jpg", "IMG_0001.jpg", "IMG_0002.jpg"],
        }
        data = self.tick()
        rows = [row for row in data["activity"] if row["op"] == "remote_changes"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 1300)
        self.assertEqual(rows[0]["detail"], "1290 added, 6 changed, 4 removed")
        self.assertEqual(rows[0]["sample"], ["IMG_0000.jpg", "IMG_0001.jpg", "IMG_0002.jpg"])
        self.assertEqual(data["crawl"]["last"]["applied"]["added"], 1290)
        data = self.tick(5)
        self.assertEqual(len([row for row in data["activity"] if row["op"] == "remote_changes"]), 1)

    def test_folder_refresh_is_shown_with_what_it_changed(self):
        self.engine.folder_check = {"path": "/Foo", "count": 1, "state": "checked", "at": self.clock.now}
        self.event("folder-refreshed", path="/Foo", removed=1, samples=["Foo"])
        self.event("folder-refreshed", path="/Bar", added=0, samples=[])
        data = self.tick()
        rows = [row for row in data["activity"] if row["op"] == "remote_changes"]
        self.assertEqual([(row["count"], row["detail"], row["sample"]) for row in rows], [(1, "1 removed", ["Foo"])])
        self.assertEqual(icloud_status.coerce_snapshot(data)["folder_check"], self.engine.folder_check)

    def test_crawl_errors_are_redacted_like_problem_summaries(self):
        self.engine.crawl_last = {
            "generation": 3, "completed_at": self.clock.now, "complete": False, "applied": {},
            "error": "Listing failed for Someone@Example.com: GET https://p31-drivews.icloud.com/"
                     "retrieveItemDetailsInFolders?dsid=12345678901 (contact other.person@example.org) "
                     '{"requestId": "secret"}',
        }
        data = self.tick()
        self.assertEqual(
            data["crawl"]["last"]["error"],
            "Listing failed for <apple-id>: GET https://p31-drivews.icloud.com/\u2026 (contact <email>)",
        )
        with open(self.path, encoding="ascii") as handle:
            text = handle.read().lower()
        for secret in ("someone@example.com", "12345678901", "other.person", "secret"):
            self.assertNotIn(secret, text)
        self.assertIn("dsid", self.engine.crawl_last["error"], "the engine's own record is left alone")

    def test_local_writes_only_update_local_change_at(self):
        self.event("file-op:write", path="/a.txt", size=10)
        self.event("file-op:chmod", path="/a.txt", mode="0o644", ignored=True)
        data = self.tick()
        self.assertEqual(data["queue"]["local_change_at"], self.clock.now - 1)
        self.assertEqual(data["activity"], [])

    def test_local_change_at_is_read_from_the_fs(self):
        # The driver records writes, truncates and mtime changes there instead of queueing them.
        self.tick()
        counted = self.engine.state.count_calls
        self.fs.local_change_at = NOW + 0.5
        data = self.tick(icloud_status.PENDING_RECOUNT_MIN_SECONDS)
        self.assertEqual(data["queue"]["local_change_at"], NOW + 0.5)
        self.assertEqual(self.engine.state.count_calls, counted + 1, "a local change makes the count due")
        self.tick()
        self.assertEqual(self.engine.state.count_calls, counted + 1, "nothing changed since")


class ProblemLifecycleTests(PublisherCase):
    def problems(self, data):
        return [(row["key"], row["category"], row["count"]) for row in data["problems"]]

    def test_repeated_failures_make_one_row_and_success_clears_it(self):
        self.engine.keep("/Documents/report.pdf")
        self.error("upload", "/Documents/report.pdf", "server", "Request failed (500) {secret}", code=500)
        self.tick()
        self.error("upload", "/Documents/report.pdf", "server", code=500)
        data = self.tick()
        self.assertEqual(self.problems(data), [("upload:/Documents/report.pdf", "server", 2)])
        self.assertEqual(data["problems"][0]["summary"], "iCloud server error (500)")
        self.event("file-sync-complete", path="/Documents/report.pdf")
        self.assertEqual(self.tick()["problems"], [])

    def test_download_success_also_clears_open_failures(self):
        self.error("download", "/a.mov", "network")
        self.error("read", "/a.mov", "other", "Could not read someone@example.com's file")
        data = self.tick()
        summaries = {row["op"]: row["summary"] for row in data["problems"]}
        self.assertEqual(summaries, {"download": "iCloud didn't respond", "open": "Could not read <apple-id>'s file"})
        self.event("hydrate-complete", path="/a.mov", source="remote", cause="background")
        self.assertEqual(self.tick()["problems"], [])

    def test_deleting_or_renaming_an_ancestor_clears_rows(self):
        self.engine.keep("/Projects/x/a.txt", "/Projects/y.txt", "/Projectsfile.txt")
        self.error("upload", "/Projects/x/a.txt", "other")
        self.error("upload", "/Projects/y.txt", "other")
        self.error("upload", "/Projectsfile.txt", "other")
        self.tick()
        self.event("file-op:rename", path="/Projects/x", target_path="/Projects/z")
        self.assertEqual(len(self.tick()["problems"]), 2)
        self.event("remote-remove", path="/Projects")
        self.assertEqual(self.problems(self.tick()), [("upload:/Projectsfile.txt", "other", 1)])

    def test_rows_expire_after_fifteen_minutes_unseen(self):
        self.error("open", "/a.txt", "other")
        self.tick()
        self.clock.advance(icloud_status.PROBLEM_EXPIRY_SECONDS - 2)
        self.assertEqual(len(self.tick()["problems"]), 1)
        self.assertEqual(self.tick(2)["problems"], [])

    def test_rows_are_hidden_while_a_condition_explains_them(self):
        for _ in range(3):
            self.error("download", "/a.mov", "network")
        data = self.tick()
        self.assertEqual(data["conditions"]["network"]["state"], "unreachable")
        self.assertEqual((data["problems"], data["problems_total"], data["problems_hidden"]), ([], 0, 1))
        self.engine.last_api_ok_at = self.clock.now
        data = self.tick()
        self.assertEqual(data["conditions"]["network"]["state"], "ok")
        self.assertEqual(self.problems(data), [("download:/a.mov", "network", 3)])

    def test_open_failures_during_an_expired_session_are_only_counted(self):
        self.engine.auth_expired_since = self.clock.now
        self.engine.keep("/c.txt")
        self.error("open", "/a.txt", "auth")
        self.error("open", "/b.txt", "auth")
        self.error("upload", "/c.txt", "other")
        data = self.tick()
        self.assertEqual(data["auth"]["state"], "expired")
        self.assertEqual(data["auth"]["reason"], "session_expired")
        self.assertEqual((data["problems"], data["suppressed_open_failures"]), ([], 2))
        self.engine.auth_expired_since = None
        data = self.tick()
        self.assertEqual(data["suppressed_open_failures"], 0)
        self.assertEqual(self.problems(data), [("upload:/c.txt", "other", 1)])

    def test_terms_expiry_reports_terms_required(self):
        self.engine.auth_expired_since = self.clock.now
        self.error("download", "/a", "terms")
        self.assertEqual(self.tick()["auth"]["reason"], "terms_required")

    def test_blocked_uploads(self):
        self.engine.keep("/Drafts/notes.md", "/Drafts/more.md")
        self.event("upload-blocked", path="/Drafts/notes.md", reason="parent-missing")
        data = self.tick()
        self.assertEqual(self.problems(data), [("upload:/Drafts/notes.md", "blocked", 1)])
        self.assertEqual((data["queue"]["uploads_pending"], data["queue"]["uploads_blocked"]), (2, 1))

    def test_a_complete_crawl_clears_listing_failures(self):
        self.error("enumerate", "/Big Folder", "stalled")
        self.assertEqual(self.tick()["problems"][0]["summary"], "iCloud took too long to respond")
        self.engine.crawl_last = {"generation": 1, "complete": True, "applied": {}, "started_at": self.clock.now}
        self.assertEqual(self.tick()["problems"], [])


class PublisherCollectTests(PublisherCase):
    def test_server_degraded_after_five_errors_until_a_success(self):
        for _ in range(4):
            self.error("download", "/a", "throttled")
        self.assertEqual(self.tick()["conditions"]["server"]["state"], "ok")
        self.error("download", "/a", "server", code=503)
        data = self.tick()
        self.assertEqual(data["conditions"]["server"]["state"], "degraded")
        self.assertEqual(data["conditions"]["server"]["summary"], "iCloud server error (503)")
        self.engine.last_api_ok_at = self.clock.now
        self.assertEqual(self.tick()["conditions"]["server"]["state"], "ok")

    def test_disk_full_from_free_space(self):
        self.fs.cache_dir = self.root
        free = {"bytes": 10 ** 9}
        statvfs = lambda path: types.SimpleNamespace(f_bavail=free["bytes"], f_frsize=1)
        publisher = self.make_publisher(self.fs, statvfs=statvfs)
        self.publisher = publisher
        self.assertIsNone(self.tick()["conditions"]["disk_full"])
        free["bytes"] = 1000
        self.assertIsNone(self.tick(1)["conditions"]["disk_full"], "checked every 10 s")
        data = self.tick(icloud_status.DISK_CHECK_SECONDS)
        self.assertEqual(data["conditions"]["disk_full"]["free_bytes"], 1000)

    def test_environment_and_signed_out_auth(self):
        self.engine.environment_error = "Could not find a suitable TLS CA certificate bundle"
        self.assertIsNotNone(self.tick()["conditions"]["environment"])
        fs = fake_fs(None)
        fs.auth_failure = {"reason": "bad_credentials", "exc_type": "X", "at": NOW}
        self.publisher = self.make_publisher(fs)
        data = self.tick()
        self.assertEqual(data["auth"], {"state": "signed_out", "reason": "bad_credentials", "since": NOW, "last_ok_at": None})

    def test_transfers_are_capped_with_a_total(self):
        for index in range(12):
            self.engine.transfers[object()] = {
                "kind": "download", "state": "waiting" if index else "active", "cause": "open",
                "path": "/f%d" % index, "started_at": NOW + index, "active_since": None, "size": 1,
            }
        data = self.tick()
        self.assertEqual((len(data["transfers"]), data["transfers_total"]), (10, 12))
        self.assertEqual(data["transfers"][0]["state"], "active")

    def test_queue_counts_and_background_progress(self):
        self.engine.scheduled_downloads = {"/a", "/b", "/c"}
        self.engine.download_retry_timers = {"/c": None}
        self.event("hydrate-complete", cause="background", path="/z", source="remote")
        data = self.tick()
        self.assertEqual(data["queue"]["downloads_queued"], 2)
        self.assertEqual(data["queue"]["downloads_retrying"], 1)
        self.assertEqual(data["queue"]["background"], {"done": 1, "queued": 2})
        self.engine.scheduled_downloads = set()
        self.engine.download_retry_timers = {}
        self.assertEqual(self.tick()["queue"]["background"], {"done": 0, "queued": 0})

    def test_pending_uploads_are_recounted_sparingly(self):
        self.tick()
        self.assertEqual(self.engine.state.count_calls, 1)
        self.engine.state.dirty = self.engine.pending_uploads = 3
        self.tick()
        self.assertEqual(self.engine.state.count_calls, 1)
        self.event("file-op:write", path="/a.txt")
        self.tick(icloud_status.PENDING_RECOUNT_MIN_SECONDS)
        self.assertEqual(self.engine.state.count_calls, 2)
        self.assertEqual(self.read()["queue"]["uploads_pending"], 3)
        self.tick(icloud_status.PENDING_RECOUNT_SECONDS - 1)
        self.assertEqual(self.engine.state.count_calls, 2)
        self.tick(1)
        self.assertEqual(self.engine.state.count_calls, 3)

    def test_a_change_that_a_check_finds_is_noticed_within_seconds(self):
        self.tick()
        self.engine.state.dirty = self.engine.pending_uploads = 1
        self.assertEqual(self.tick(icloud_status.PENDING_RECOUNT_MIN_SECONDS)["queue"]["uploads_pending"], 1)

    def test_the_first_pending_upload_is_counted_at_once(self):
        self.tick()
        self.engine.state.dirty = self.engine.pending_uploads = 1
        self.fs.local_change_at = self.clock.now
        self.engine.last_upload_scan_at = self.clock.now + 0.5  # It is being written, so it waits.
        self.assertEqual(self.tick()["queue"]["uploads_pending"], 1)

    def test_phase_details(self):
        self.publisher.set_phase("signing_in")
        self.fs.network_wait_attempt = 3
        data = self.tick()
        self.assertEqual((data["phase_detail"], data["startup_attempt"]), ("waiting_for_network", 3))
        self.publisher.set_phase("preparing")
        self.engine.crawl_status = {"running": True, "reason": "initial", "folders_scanned": 12}
        data = self.tick()
        self.assertEqual((data["phase_detail"], data["crawl"]["folders_scanned"]), ("first_crawl", 12))
        self.engine.crawl_status = None
        self.assertEqual(self.tick()["phase_detail"], "reconciling")
        self.fs.stopping.set()
        self.publisher.set_phase("running")
        self.assertEqual(self.tick()["phase"], "stopping")

    def test_capabilities_follow_the_control_thread(self):
        alive = types.SimpleNamespace(is_alive=lambda: True)
        self.assertEqual(self.tick()["capabilities"], [])
        self.fs.control_thread = alive
        self.assertEqual(self.tick()["capabilities"], ["refresh-signal"])

    def test_manual_sync_is_pending(self):
        self.publisher.set_phase("running")
        self.fs.sync_requested.set()
        data = self.tick()
        self.assertTrue(data["crawl"]["manual_pending"])
        self.assertEqual(state_of(data, unit(MainPID=os.getpid()), now=self.clock.now, mono=self.clock.mono)["id"],
                         "syncing")


class SummaryTests(TempDirCase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.dir, mode=0o700)

    def test_summary_text(self):
        scenario = status_fixtures.scenarios(NOW, MONO)["syncing"]
        write_raw(self.path, scenario["snapshot"])
        text = icloud_status.summary(self.path, scenario["unit"], NOW, MONO, reauth=False)
        lines = text.splitlines()
        self.assertEqual(lines[0], "iCloud Drive: Syncing 107 items")
        self.assertIn("  \u2191 Uploading budget.xlsx \u2014 Documents/Finance \u00b7 12 s", lines)
        self.assertIn("  105 downloads waiting \u00b7 12 done \u00b7 1 change waiting to upload", lines)
        self.assertTrue(lines[-1].startswith("  Problems: 1 (Couldn't download big.mov \u2014 Videos"))

    def test_hostile_file_names_cannot_reach_the_terminal(self):
        snap = snapshot(transfers=[{
            "kind": "upload", "state": "active", "cause": "sync", "path": "/\x1b]0;pwned\x07name\u202egpj.exe",
            "started_at": NOW, "active_since": NOW, "size": 1,
        }], transfers_total=1)
        write_raw(self.path, snap)
        text = icloud_status.summary(self.path, unit(), NOW, MONO, reauth=False)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)
        self.assertNotIn("\u202e", text)

    def test_unusable_file_is_mentioned(self):
        write_raw(self.path, snapshot(), mode=0o644)
        text = icloud_status.summary(self.path, unit(), NOW, MONO, reauth=False)
        self.assertEqual(text.splitlines(), [
            "iCloud Drive: iCloud Drive is running",
            "  Detailed status is off (status_file: false) or not supported by this version.",
            "  (status file readable or writable by other users)",
        ])

    def test_main_prints_the_summary(self):
        write_raw(self.path, snapshot())
        out = io.StringIO()
        with mock.patch("icloud_status.query_unit", return_value=unit()), \
                mock.patch("icloud_status.reauth_running", return_value=False), \
                mock.patch("icloud_status.time.time", return_value=NOW), \
                mock.patch("icloud_status.time.monotonic", return_value=MONO), \
                redirect_stdout(out):
            self.assertEqual(icloud_status.main(["--summary", "--path", self.path]), 0)
        self.assertTrue(out.getvalue().startswith("iCloud Drive: iCloud Drive is up to date\n"))

    def test_query_unit_and_parsing(self):
        output = "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\nMainPID=42\n" \
                 "NRestarts=1\nExecMainStatus=0\nActiveEnterTimestampMonotonic=123456\nOther=x\n"
        run = mock.Mock(return_value=types.SimpleNamespace(returncode=0, stdout=output))
        props = icloud_status.query_unit(run=run)
        self.assertEqual(props["MainPID"], 42)
        self.assertEqual(props["ActiveEnterTimestampMonotonic"], 123456)
        self.assertNotIn("Other", props)
        self.assertEqual(run.call_args[0][0][:4], ["systemctl", "--user", "show", "icloud.service"])
        self.assertIsNone(icloud_status.query_unit(run=mock.Mock(side_effect=OSError("no systemctl"))))
        self.assertIsNone(icloud_status.query_unit(run=mock.Mock(return_value=types.SimpleNamespace(returncode=1, stdout=""))))

    def test_reauth_running(self):
        pid_file = os.path.join(self.dir, "reauth.pid")
        self.assertFalse(icloud_status.reauth_running(pid_file))
        pid = fake_icloudctl(self, self.root)
        write_raw(pid_file, "%d\n" % pid)
        self.assertTrue(icloud_status.reauth_running(pid_file))
        write_raw(pid_file, "not-a-pid")
        self.assertFalse(icloud_status.reauth_running(pid_file))
        os.unlink(pid_file)
        target = os.path.join(self.root, "elsewhere")
        write_raw(target, str(pid))
        os.symlink(target, pid_file)
        self.assertFalse(icloud_status.reauth_running(pid_file))

    def test_a_reused_pid_is_not_a_reauth(self):
        pid_file = os.path.join(self.dir, "reauth.pid")
        # Alive, but not icloudctl (this test runner).
        write_raw(pid_file, "%d\n" % os.getpid())
        self.assertFalse(icloud_status.reauth_running(pid_file))
        # An icloudctl that started after the file was written: a leftover file.
        pid = fake_icloudctl(self, self.root)
        write_raw(pid_file, "%d\n" % pid)
        started = icloud_status.process_start_time(pid)
        self.assertIsNotNone(started)
        os.utime(pid_file, (started - 60, started - 60))
        self.assertFalse(icloud_status.reauth_running(pid_file))

    def test_without_proc_a_live_pid_counts(self):
        pid_file = os.path.join(self.dir, "reauth.pid")
        write_raw(pid_file, "%d\n" % os.getpid())
        no_proc = os.path.join(self.root, "no-proc")
        self.assertTrue(icloud_status.reauth_running(pid_file, proc=no_proc))

    def test_wording_helpers(self):
        self.assertEqual(icloud_status.format_ago(NOW - 30, NOW), "just now")
        self.assertEqual(icloud_status.format_ago(NOW - 240, NOW), "4 min ago")
        self.assertEqual(icloud_status.format_duration(11400), "3 h 10 min")
        self.assertEqual(icloud_status.file_label("/" + "n" * 60 + ".txt"), "n" * 24 + "\u2026" + "n" * 19 + ".txt")
        self.assertEqual(icloud_status.file_label("/Documents/Finance/budget.xlsx"),
                         "budget.xlsx \u2014 Documents/Finance")


if __name__ == "__main__":
    unittest.main()
