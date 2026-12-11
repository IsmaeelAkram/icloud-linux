"""Tests for tray_model: the menu bar icon's menu, from state to labels.

Standard library only; runs under the venv Python and /usr/bin/python3.
"""

import ast
import copy
import os
import random
import time
import unittest

import icloud_status
import status_fixtures
import tray_model

# 2026-12-11 14:17:00 UTC. The tests run with TZ=UTC so clock times are fixed.
NOW = 1796998620.0
NOW_MONO = 100000.0
HERE = os.path.dirname(os.path.abspath(__file__))
_saved_tz = None


def setUpModule():
    global _saved_tz
    _saved_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()


def tearDownModule():
    if _saved_tz is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _saved_tz
    time.tzset()


def demo_view(name, **context):
    state, snapshot, unit, extra = tray_model.demo_inputs(name, NOW, NOW_MONO)
    extra.update(context)
    return tray_model.build_view(state, snapshot, unit, NOW, extra)


# Every demo state's icon, SNI status and visible menu ("--" is a separator),
# at NOW. Transfer rows, the queue line, Problems and Recent Activity come later.
EXPECTED_MENUS = {
    'not-set-up': ('dialog-error', 'NeedsAttention', [
        "iCloud Drive isn't set up",
        'Run ./icloudctl quickstart in a terminal.',
        '--',
        'Quit Status Icon',
    ]),
    'signing-in': ('emblem-synchronizing', 'Active', [
        'Signing in\u2026 finish in the terminal',
        "iCloud Drive is stopped while you sign in and starts again when you're done.",
        '--',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
    'keeps-stopping': ('dialog-error', 'NeedsAttention', [
        'iCloud Drive keeps stopping',
        'It restarted 2 times in 10 minutes (exit code 1).',
        '--',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'restarting': ('dialog-warning', 'Active', [
        'Restarting after an error\u2026',
        'It stopped (exit code 1) and restarts on its own.',
        '--',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'failed': ('dialog-error', 'NeedsAttention', [
        'iCloud Drive stopped with an error',
        "It won't restart by itself (exit code 1).",
        '--',
        'View Log\u2026',
        'Start iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'stopped': ('media-playback-pause', 'Active', [
        'iCloud Drive is stopped',
        "The iCloud Drive folder isn't available.",
        '--',
        'View Log\u2026',
        'Start iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'stopped-after-timeout': ('media-playback-pause', 'Active', [
        'iCloud Drive is stopped',
        "The iCloud Drive folder isn't available.",
        'It took too long to stop and was ended.',
        '--',
        'View Log\u2026',
        'Start iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'starting': ('emblem-synchronizing', 'Active', [
        'Starting\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'waiting-for-network': ('emblem-synchronizing', 'Active', [
        'Starting\u2026',
        'Waiting for the network (attempt 3)\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'first-crawl': ('emblem-synchronizing', 'Active', [
        'Starting\u2026',
        'Getting your file list from iCloud: 412 folders so far',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'status-unavailable': ('weather-overcast', 'Active', [
        'iCloud Drive is running',
        'Detailed status is off (status\u02cdfile: false) or not supported by this version.',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'not-responding': ('dialog-error', 'NeedsAttention', [
        "iCloud Drive isn't responding",
        'No status update for over 30 s; opening files may hang.',
        'Restart iCloud Drive',
        '--',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
    'needs-restart': ('dialog-error', 'NeedsAttention', [
        'iCloud Drive needs a restart',
        'Its program files were moved or changed while it was running.',
        'Restart iCloud Drive',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
    'session-expired': ('dialog-warning', 'NeedsAttention', [
        'iCloud session expired',
        'Since 14:02 \xb7 downloaded files still open; edits stay on this computer',
        'Reconnect (restarts iCloud Drive; usually fixes this)',
        'Sign In Again\u2026',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
    'sign-in-required': ('dialog-warning', 'NeedsAttention', [
        'iCloud sign-in required',
        'iCloud Drive started without a valid session; the folder is read-only.',
        'Sign In Again\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'terms-changed': ('dialog-warning', 'NeedsAttention', [
        "Apple's iCloud terms changed",
        'Accept the updated terms to keep syncing.',
        'Review and Accept Terms\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'bad-credentials': ('dialog-warning', 'NeedsAttention', [
        'Apple ID or password not accepted',
        'Fix it with ./icloudctl configure, then sign in again.',
        'Sign In Again\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'account-locked': ('dialog-warning', 'NeedsAttention', [
        'Your Apple Account is locked',
        'Unlock it at iforgot.apple.com, then sign in again.',
        'Sign In Again\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'started-offline': ('network-offline', 'Active', [
        'iCloud Drive started offline',
        "It couldn't reach iCloud at startup; the folder is read-only until it reconnects.",
        'Reconnect (restarts iCloud Drive; usually fixes this)',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
    'offline': ('network-offline', 'Active', [
        "Can't reach iCloud \u2014 retrying",
        'Downloaded files still open; changes are queued.',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'disk-full': ('dialog-error', 'NeedsAttention', [
        "The disk holding iCloud Drive's cache is full",
        'Downloads and saves fail until space is freed (120 MB free).',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'icloud-errors': ('dialog-warning', 'Active', [
        'iCloud is responding with errors \u2014 retrying',
        'Transfers resume on their own.',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'download-stuck': ('dialog-warning', 'Active', [
        'A download is stuck',
        'big.mov \u2014 Videos has been downloading for 3 h 10 min; other downloads and file opens wait behind it.',
        'Restart iCloud Drive',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
    'problems': ('dialog-warning', 'Active', [
        "2 items can't sync",
        'Signed in \xb7 last checked 4 min ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'syncing': ('emblem-synchronizing', 'Active', [
        'Syncing 107 items',
        'Signed in \xb7 checking iCloud for changes (340 of ~2,032 folders)',
        '--',
        'Open iCloud Drive Folder',
        'Checking for Changes\u2026 (340 of ~2,032 folders)',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'idle': ('weather-overcast', 'Active', [
        'iCloud Drive is up to date',
        'Signed in \xb7 last checked 4 min ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'idle-checking': ('weather-overcast', 'Active', [
        'iCloud Drive is up to date',
        'Signed in \xb7 checking iCloud for changes (1,204 of ~2,032 folders)',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'auto-sync-off': ('weather-overcast', 'Active', [
        'iCloud Drive is up to date',
        "Automatic sync is off \xb7 3 changes aren't uploaded",
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'partial-check': ('weather-overcast', 'Active', [
        'iCloud Drive is up to date',
        "Last check incomplete: 81 folders couldn't be listed \xb7 will retry in 1 min",
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit Status Icon',
    ]),
    'reconnect-didnt-help': ('dialog-warning', 'NeedsAttention', [
        'iCloud session expired',
        "Reconnecting didn't help \u2014 sign in again.",
        'Sign In Again\u2026',
        'Reconnect (restarts iCloud Drive; usually fixes this)',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit Status Icon',
    ]),
}


CONTROL_OR_BIDI = set(chr(c) for c in list(range(0, 32)) + list(range(0x7f, 0xa0))) | set(
    "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"
)


def assert_valid_view(test, view):
    test.assertIn(view["status"], ("Active", "NeedsAttention"))
    test.assertEqual(view["status"] == "NeedsAttention", view["attention"])
    test.assertIn(view["icon"], tray_model.ICONS)
    test.assertEqual(view["title"], "iCloud Drive")
    test.assertEqual(list(view["rows"].keys()), [key for key, _ in tray_model.SLOTS])
    visible = [row for row in view["rows"].values() if row["visible"]]
    test.assertTrue(visible and visible[0]["key"] == "headline" and visible[0]["label"], view)
    test.assertEqual(visible[-1]["kind"] != "separator", True)
    for before, after in zip(visible, visible[1:]):
        test.assertFalse(before["kind"] == after["kind"] == "separator", view)
    for row in view["rows"].values():
        test.assertIsInstance(row["label"], str)
        test.assertNotIn("_", row["label"])
        test.assertFalse(set(row["label"]) & CONTROL_OR_BIDI, ascii(row["label"]))
        test.assertLessEqual(len(row["label"]), tray_model.LABEL_LIMIT)
        if row["kind"] == "info":
            test.assertFalse(row["sensitive"])
            test.assertIsNone(row["action"])
        if row["kind"] == "action" and row["visible"]:
            test.assertIn(row["action"], tray_model.ACTIONS)
    test.assertTrue(view["rows"]["quit"]["visible"])


class LiteralMenuTests(unittest.TestCase):
    def test_every_demo_state_has_an_expected_menu(self):
        self.assertEqual(set(EXPECTED_MENUS), set(tray_model.DEMO_SCENARIOS))
        # Every fixture is a demo state, in the fixtures' order.
        fixtures = list(status_fixtures.scenarios(NOW, NOW_MONO))
        self.assertEqual(list(tray_model.DEMO_SCENARIOS[:len(fixtures)]), fixtures)

    def test_literal_menus(self):
        for name, (icon, status, labels) in EXPECTED_MENUS.items():
            with self.subTest(name):
                view = demo_view(name)
                self.assertEqual(tray_model.visible_labels(view), labels)
                self.assertEqual(view["icon"], icon + "-symbolic")
                self.assertEqual(view["status"], status)
                self.assertEqual(view["accessible_name"], labels[0])
                assert_valid_view(self, view)

    def test_demo_states_match_their_fixtures(self):
        scenarios = status_fixtures.scenarios(NOW, NOW_MONO)
        for name in tray_model.DEMO_SCENARIOS:
            state = tray_model.demo_inputs(name, NOW, NOW_MONO)[0]
            fixture = name if name in scenarios else "session-expired"
            self.assertEqual(state["id"], scenarios[fixture]["expect"], name)

    def test_demo_mode_adds_its_own_rows(self):
        view = demo_view("idle", demo={"name": "idle", "index": 24, "total": 30})
        labels = tray_model.visible_labels(view)
        self.assertEqual(labels[-4:], [
            "Quit Status Icon", "--", "Demo: idle (25 of 30) \u00b7 clicks do nothing", "Next Demo State",
        ])
        self.assertEqual(view["rows"]["demo_next"]["action"], "demo_next")
        self.assertFalse(demo_view("idle")["rows"]["demo_info"]["visible"])


class ActionRuleTests(unittest.TestCase):
    def rows(self, name, **context):
        return demo_view(name, **context)["rows"]

    def test_action_ids(self):
        rows = self.rows("session-expired")
        self.assertEqual(rows["primary1"]["action"], "reconnect")
        self.assertEqual(rows["primary2"]["action"], "sign_in")
        self.assertEqual(rows["check_now"]["action"], "check_now")
        self.assertEqual(self.rows("terms-changed")["primary1"]["action"], "accept_terms")
        self.assertEqual(self.rows("stopped")["restart"]["action"], "start")
        self.assertEqual(self.rows("idle")["restart"]["action"], "restart")
        self.assertEqual(self.rows("idle")["open_folder"]["action"], "open_folder")
        self.assertEqual(self.rows("needs-restart")["primary1"]["action"], "restart")

    def test_info_rows_cant_be_clicked(self):
        for name in tray_model.DEMO_SCENARIOS:
            for key in ("headline", "line2", "detail1", "detail2"):
                self.assertFalse(self.rows(name)[key]["sensitive"], (name, key))

    def test_folder_is_greyed_until_mounted(self):
        rows = self.rows("first-crawl")
        self.assertTrue(rows["open_folder"]["visible"])
        self.assertFalse(rows["open_folder"]["sensitive"])
        self.assertTrue(self.rows("idle")["open_folder"]["sensitive"])
        # Without a trusted snapshot the mountpoint is unknown.
        self.assertFalse(self.rows("status-unavailable")["open_folder"]["sensitive"])

    def test_check_now_greys_while_your_check_runs(self):
        rows = self.rows("syncing")
        self.assertFalse(rows["check_now"]["sensitive"])
        rows = self.rows("idle", check_requested=True)
        self.assertEqual(rows["check_now"]["label"], "Checking for Changes\u2026")
        self.assertFalse(rows["check_now"]["sensitive"])
        self.assertTrue(self.rows("idle")["check_now"]["sensitive"])

    def test_check_now_needs_the_capability_and_a_running_engine(self):
        state, snapshot, unit, _ = tray_model.demo_inputs("idle", NOW, NOW_MONO)
        snapshot["capabilities"] = []
        view = tray_model.build_view(state, snapshot, unit, NOW)
        self.assertFalse(view["rows"]["check_now"]["visible"])
        self.assertFalse(self.rows("sign-in-required")["check_now"]["visible"])
        self.assertFalse(self.rows("started-offline")["check_now"]["visible"])
        # A probe while the session is expired.
        self.assertTrue(self.rows("session-expired")["check_now"]["visible"])

    def test_manual_check_pending_before_the_crawl(self):
        state, snapshot, unit, _ = tray_model.demo_inputs("idle", NOW, NOW_MONO)
        snapshot["crawl"]["manual_pending"] = True
        view = tray_model.build_view(state, snapshot, unit, NOW)
        self.assertEqual(view["rows"]["check_now"]["label"], "Checking for Changes\u2026")
        self.assertFalse(view["rows"]["check_now"]["sensitive"])

    def test_reconnect_escalation_needs_a_recent_reconnect_and_a_restarted_driver(self):
        state, snapshot, unit, _ = tray_model.demo_inputs("session-expired", NOW, NOW_MONO)
        # The driver started before the click: it hasn't restarted yet.
        view = tray_model.build_view(state, snapshot, unit, NOW, {"reconnect_at": NOW - 60})
        self.assertEqual(view["rows"]["primary1"]["action"], "reconnect")
        snapshot["started_at"] = NOW - 30
        view = tray_model.build_view(state, snapshot, unit, NOW, {"reconnect_at": NOW - 60})
        self.assertEqual(view["rows"]["primary1"]["action"], "sign_in")
        self.assertEqual(view["rows"]["line2"]["label"], tray_model.RECONNECT_FAILED)
        # More than 10 minutes ago: back to Reconnect first.
        snapshot["started_at"] = NOW - 700
        view = tray_model.build_view(state, snapshot, unit, NOW, {"reconnect_at": NOW - 660})
        self.assertEqual(view["rows"]["primary1"]["action"], "reconnect")

    def test_restart_isnt_offered_twice(self):
        for name in ("session-expired", "started-offline", "needs-restart", "download-stuck", "not-responding"):
            rows = self.rows(name)
            self.assertFalse(rows["restart"]["visible"], name)
            self.assertIn(rows["primary1"]["action"], ("reconnect", "restart", "sign_in"), name)

    def test_nothing_controls_the_service_while_signing_in_or_not_set_up(self):
        for name in ("signing-in", "not-set-up"):
            rows = self.rows(name)
            for key in ("primary1", "primary2", "open_folder", "check_now", "restart"):
                self.assertFalse(rows[key]["visible"], (name, key))

    def test_unknown_unit_still_offers_restart(self):
        state, snapshot, _, _ = tray_model.demo_inputs("idle", NOW, NOW_MONO)
        view = tray_model.build_view(state, snapshot, None, NOW)
        self.assertEqual(view["rows"]["restart"]["action"], "restart")

    def test_error_context_adds_a_row(self):
        view = demo_view("idle", error=True)
        self.assertEqual(view["rows"]["detail2"]["label"], tray_model.ERROR_HEADLINE)
        self.assertEqual(view["icon"], "weather-overcast-symbolic")


class SanitizeTests(unittest.TestCase):
    def test_underscores_and_controls(self):
        self.assertEqual(tray_model.sanitize_label("my_file_v2.txt"), "my\u02cdfile\u02cdv2.txt")
        self.assertEqual(tray_model.sanitize_label("a\u202eb\nc\x00d\u2066"), "abcd")
        self.assertEqual(tray_model.sanitize_label(None), "")
        self.assertEqual(tray_model.sanitize_label(42), "")

    def test_long_labels_are_shortened_in_the_middle(self):
        label = tray_model.sanitize_label("x" * 100 + "y" * 100)
        self.assertEqual(len(label), tray_model.LABEL_LIMIT)
        self.assertTrue(label.startswith("x") and label.endswith("y") and "\u2026" in label)

    def test_file_names_in_labels(self):
        state, snapshot, unit, _ = tray_model.demo_inputs("download-stuck", NOW, NOW_MONO)
        snapshot["transfers"][0]["path"] = "/Big_Folder/" + "n" * 60 + "\u202e_clip.mov"
        state = icloud_status.derive_state(snapshot, unit, NOW_MONO, now=NOW)
        label = tray_model.build_view(state, snapshot, unit, NOW)["rows"]["line2"]["label"]
        # The name is cut to 48 characters, then the whole label to 120.
        self.assertTrue(label.startswith("n" * 24 + "\u2026" + "n" * 14 + "\u02cdclip.mov \u2014 Big\u02cdFold"), label)
        self.assertTrue(label.endswith("wait behind it."), label)
        self.assertEqual(len(label), tray_model.LABEL_LIMIT)
        self.assertNotIn("\u202e", label)

    def test_relative_and_clock_times(self):
        self.assertEqual(tray_model.format_since(NOW - 900, NOW), "14:02")
        self.assertEqual(tray_model.format_since(NOW - 86400, NOW), "Dec 10")
        self.assertIsNone(tray_model.format_since("soon", NOW))
        self.assertIsNone(tray_model.format_since(float("inf"), NOW))
        self.assertEqual(tray_model.format_ago(NOW - 30, NOW), "just now")
        self.assertEqual(tray_model.format_ago(NOW - 240, NOW), "4 min ago")
        self.assertEqual(tray_model.format_ago(NOW - 7200, NOW), "at 12:17")
        self.assertIsNone(tray_model.format_ago("x", NOW))


def _mutate(value, rng, depth=0):
    """Return *value* with random fields removed, retyped or replaced."""
    junk = [None, -1, 0, 1e308, float("nan"), "", "x_\u202e\n", [], {}, True, "running", [None], {"a": 1}]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            roll = rng.random()
            if roll < 0.08:
                continue
            result[key] = rng.choice(junk) if roll < 0.2 else _mutate(item, rng, depth + 1)
        return result
    if isinstance(value, list):
        return [_mutate(item, rng, depth + 1) for item in value if rng.random() > 0.1]
    return rng.choice(junk) if rng.random() < 0.15 else value


class NeverRaisesTests(unittest.TestCase):
    def test_garbage_in_gives_a_valid_view(self):
        for state in (None, {}, {"headline": 3}, "x", [], {"headline": "Hi", "icon": None, "attention": "yes"}):
            for snapshot in (None, {}, [], "x", {"schema_version": "1"}):
                for unit in (None, {}, "x", {"ActiveState": 7}):
                    for now in (NOW, None, "x", float("nan")):
                        view = tray_model.build_view(state, snapshot, unit, now, context="junk")
                        assert_valid_view(self, view)

    def test_fuzzed_inputs(self):
        rng = random.Random(1234)
        names = list(tray_model.DEMO_SCENARIOS)
        for index in range(600):
            name = names[index % len(names)]
            state, snapshot, unit, context = tray_model.demo_inputs(name, NOW, NOW_MONO)
            snapshot = _mutate(copy.deepcopy(snapshot), rng) if snapshot is not None else None
            unit = _mutate(dict(unit), rng)
            history = icloud_status.StateHistory()
            state = icloud_status.derive_state(snapshot, unit, NOW_MONO, history, now=NOW)
            if rng.random() < 0.3:
                state = _mutate(state, rng)
            context = _mutate(dict(context, check_requested=True, reconnect_at=NOW - 5), rng)
            view = tray_model.build_view(state, snapshot, unit, NOW, context)
            assert_valid_view(self, view)

    def test_error_view(self):
        view = tray_model.error_view()
        assert_valid_view(self, view)
        self.assertEqual(tray_model.visible_labels(view), [
            tray_model.ERROR_HEADLINE, "--", "View Log\u2026", "--", "Quit Status Icon",
        ])


class InstallHintTests(unittest.TestCase):
    def test_os_release(self):
        info = tray_model.parse_os_release('NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n# comment\nbad line\n')
        self.assertEqual(info, {"NAME": "Ubuntu", "ID": "ubuntu", "ID_LIKE": "debian"})

    def test_hints(self):
        def hint(text):
            return tray_model.install_hint(tray_model.parse_os_release(text))
        self.assertIn("gir1.2-ayatanaappindicator3-0.1", hint("ID=ubuntu\nID_LIKE=debian"))
        self.assertIn("sudo apt install", hint("ID=linuxmint\nID_LIKE=\"ubuntu debian\""))
        self.assertIn("sudo dnf install", hint("ID=fedora"))
        self.assertIn("sudo pacman -S", hint("ID=endeavouros\nID_LIKE=arch"))
        self.assertIn("sudo zypper install", hint("ID=opensuse-tumbleweed\nID_LIKE=\"opensuse suse\""))
        self.assertIn("PyGObject", hint(""))
        self.assertIn("PyGObject", tray_model.install_hint(None))


class CompatibilityTests(unittest.TestCase):
    def test_tray_files_parse_as_python_3_8(self):
        for name in ("tray.py", "tray_model.py"):
            with open(os.path.join(HERE, name), encoding="utf-8") as handle:
                ast.parse(handle.read(), name, feature_version=(3, 8))

    def test_only_tray_py_imports_gi(self):
        for name in ("tray_model.py", "icloud_status.py", "status_fixtures.py"):
            with open(os.path.join(HERE, name), encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertFalse(any(alias.name.split(".")[0] == "gi" for alias in node.names), name)
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual((node.module or "").split(".")[0], "gi", name)


if __name__ == "__main__":
    unittest.main()
