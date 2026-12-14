"""Tests for the menu bar icon's notifications: tray_model.NotificationPolicy
(with a fake clock), the controller that runs its commands, and tray.Notifier
against a fake bus (test_tray_dbus.py talks to a fake notification server).

Standard library only; runs under the venv Python and /usr/bin/python3.
"""

import html
import os
import shutil
import tempfile
import unittest
from unittest import mock

import status_fixtures
import tray
import tray_model

NOW = 1796998620.0
NOW_MONO = 100000.0
TIMINGS = tray_model.NOTIFY_TIMINGS


def summarize(commands):
    """("notify", category, title) or ("close", category) per command."""
    result = []
    for command in commands:
        if command["op"] == "notify":
            result.append(("notify", command["category"], command["title"]))
        else:
            result.append(("close", command["category"]))
    return result


def inputs(name, now, now_mono, **changes):
    """Return (state, snapshot, unit) for fixture *name* at *now*.

    *changes* set snapshot fields ("auth__since" is auth.since); a callable
    value is called with (now, now_mono).
    """
    scenario = status_fixtures.scenarios(now, now_mono)[name]
    snapshot = scenario["snapshot"]
    for dotted, value in changes.items():
        target = snapshot
        keys = dotted.split("__")
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value(now, now_mono) if callable(value) else value
    state = status_fixtures.derive(scenario, now=now, now_mono=now_mono)
    return state, snapshot, scenario["unit"]


class PolicyTestCase(unittest.TestCase):
    """Feeds the policy fixture states at seconds since the icon started."""

    def setUp(self):
        self.policy = tray_model.NotificationPolicy(NOW_MONO)
        self.seconds = 0

    def at(self, seconds):
        self.seconds = seconds
        return self

    def feed(self, name, network=None, unit=None, **changes):
        now, now_mono = NOW + self.seconds, NOW_MONO + self.seconds
        state, snapshot, fixture_unit = inputs(name, now, now_mono, **changes)
        commands = self.policy.update(state, snapshot, unit or fixture_unit, now_mono, now, network)
        return summarize(commands)

    def run_until(self, name, end, step=2, **kwargs):
        """Feed *name* every *step* seconds up to *end*; return {second: commands} for non-empty ones."""
        sent = {}
        second = self.seconds
        while second <= end:
            commands = self.at(second).feed(name, **kwargs)
            if commands:
                sent[second] = commands
            second += step
        return sent


# (fixture, network) -> (category, title, body, buttons) or None.
EXPECTED = {
    "not-set-up": None,
    "signing-in": None,
    "keeps-stopping": (
        "service", "iCloud Drive keeps stopping",
        "It exited with an error 2 times in 10 minutes. The iCloud Drive folder isn't available.",
        ["View Log…", "Restart"],
    ),
    "restarting": None,
    "failed": (
        "service", "iCloud Drive stopped with an error", "It won't restart by itself (exit code 1).",
        ["View Log…", "Start"],
    ),
    "stopped": None,
    "stopped-after-timeout": None,
    "starting": None,
    "waiting-for-network": None,
    "first-crawl": None,
    "status-unavailable": None,
    "not-responding": (
        "service", "iCloud Drive isn't responding", "Opening files in the iCloud Drive folder may hang.", ["Restart"],
    ),
    "needs-restart": (
        "service", "iCloud Drive needs a restart", "Its program files were moved or changed while it was running.",
        ["Restart"],
    ),
    "session-expired": (
        "sign_in", "iCloud session expired",
        "Downloaded files still open; nothing syncs until iCloud Drive reconnects.",
        ["Reconnect", "Sign In Again…"],
    ),
    "sign-in-required": (
        "sign_in", "iCloud Drive is read-only", "It started without a valid iCloud session. Sign in to sync again.",
        ["Sign In Again…"],
    ),
    "terms-changed": (
        "sign_in", "Apple updated the iCloud terms", "Accept them to keep iCloud Drive syncing.",
        ["Review and Accept…"],
    ),
    "bad-credentials": (
        "sign_in", "Apple ID or password not accepted", "Run ./icloudctl configure, then sign in again.",
        ["Sign In Again…"],
    ),
    "account-locked": (
        "sign_in", "Your Apple Account is locked", "Unlock it at iforgot.apple.com, then sign in again.",
        ["Sign In Again…"],
    ),
    "started-offline": (
        "sign_in", "iCloud Drive started offline",
        "The network is back. Reconnect to sync; until then the folder is read-only.", ["Reconnect"],
    ),
    "offline": None,
    "disk-full": None,
    "icloud-errors": None,
    "throttled": None,
    "download-stuck": None,
    "problems": None,
    "syncing": None,
    "idle": None,
    "idle-checking": None,
    "auto-sync-off": None,
    "partial-check": None,
    "reconnect-didnt-help": (
        "sign_in", "iCloud session expired",
        "Downloaded files still open; nothing syncs until iCloud Drive reconnects.",
        ["Reconnect", "Sign In Again…"],
    ),
}


class WhatNotifiesTests(unittest.TestCase):
    def test_every_demo_state_has_an_expectation(self):
        self.assertEqual(sorted(EXPECTED), sorted(tray_model.DEMO_SCENARIOS))

    def test_which_states_notify_and_what_they_say(self):
        # Demo timings: no grace or waiting (the other tests cover those).
        for name in tray_model.DEMO_SCENARIOS:
            with self.subTest(name):
                policy = tray_model.NotificationPolicy(NOW_MONO, tray_model.DEMO_NOTIFY_TIMINGS)
                state, snapshot, unit, _ = tray_model.demo_inputs(name, NOW, NOW_MONO)
                commands = policy.update(state, snapshot, unit, NOW_MONO, NOW, network_available=True)
                if EXPECTED[name] is None:
                    self.assertEqual(commands, [])
                    continue
                self.assertEqual(len(commands), 1, commands)
                command = commands[0]
                category, title, body, buttons = EXPECTED[name]
                self.assertEqual(
                    (command["op"], command["category"], command["title"], command["body"]),
                    ("notify", category, title, body),
                )
                self.assertEqual([label for _, label in command["actions"]], buttons)
                self.assertEqual(command["icon"], state["icon"])
                # Every button is an action the menu runs.
                for action, _ in command["actions"]:
                    self.assertIn(action, tray_model.ACTIONS)

    def test_buttons_are_offered_by_the_menu_in_the_same_state(self):
        for name, expected in EXPECTED.items():
            if expected is None:
                continue
            with self.subTest(name):
                state, snapshot, unit, context = tray_model.demo_inputs(name, NOW, NOW_MONO)
                view = tray_model.build_view(state, snapshot, unit, NOW, context)
                offered = {row["action"] for row in view["rows"].values() if row["visible"] and row["sensitive"]}
                policy = tray_model.NotificationPolicy(NOW_MONO, tray_model.DEMO_NOTIFY_TIMINGS)
                command = policy.update(state, snapshot, unit, NOW_MONO, NOW, True)[0]
                for action, _ in command["actions"]:
                    self.assertIn(action, offered)

    def test_normal_urgency_only(self):
        # Critical would bypass Do Not Disturb and never time out.
        self.assertEqual(tray_model.NOTIFY_URGENCY, 1)

    def test_no_file_names_or_account_details(self):
        for title, body, _ in tray_model.NOTIFICATIONS.values():
            for text in (title, body):
                self.assertNotIn("/", text.replace("./icloudctl", ""))
                self.assertNotIn("@", text)

    def test_body_names_the_menu_items_without_buttons(self):
        state, snapshot, unit, _ = tray_model.demo_inputs("session-expired", NOW, NOW_MONO)
        command = tray_model.NotificationPolicy(NOW_MONO - 1000).update(state, snapshot, unit, NOW_MONO, NOW)[0]
        self.assertEqual(tray_model.notification_body(command, True), command["body"])
        self.assertEqual(
            tray_model.notification_body(command, False),
            "Downloaded files still open; nothing syncs until iCloud Drive reconnects. "
            "In the iCloud Drive menu, choose Reconnect or Sign In Again….",
        )

    def test_exit_code_and_count_are_optional(self):
        state, snapshot, unit, _ = tray_model.demo_inputs("failed", NOW, NOW_MONO)
        unit = dict(unit, ExecMainStatus=0)
        command = tray_model.NotificationPolicy(NOW_MONO - 1000).update(state, snapshot, unit, NOW_MONO, NOW)[0]
        self.assertEqual(command["body"], "It won't restart by itself.")
        state, snapshot, unit, _ = tray_model.demo_inputs("keeps-stopping", NOW, NOW_MONO)
        state = dict(state, count=None)
        command = tray_model.NotificationPolicy(NOW_MONO - 1000).update(state, snapshot, unit, NOW_MONO, NOW)[0]
        self.assertTrue(command["body"].startswith("It exited with an error several times in 10 minutes."))

    def test_never_raises(self):
        policy = tray_model.NotificationPolicy(NOW_MONO)
        for state in (None, {}, "x", {"headline": "Hi", "id": 5}, {"headline": "Hi", "id": "failed", "count": "x"}):
            for snapshot in (None, {}, "x", {"auth": "x"}):
                for unit in (None, {}, "x", {"ActiveState": "failed", "ExecMainStatus": "x"}):
                    for now in (NOW, None, "x", float("nan")):
                        self.assertIsInstance(policy.update(state, snapshot, unit, NOW_MONO + 999, now, "x"), list)
        self.assertIsInstance(tray_model.NotificationPolicy("x").update({"headline": "Hi"}, None, None, 1, 1), list)


class GraceTests(PolicyTestCase):
    def test_nothing_for_120_s_after_start(self):
        sent = self.run_until("failed", 300)
        self.assertEqual(sent, {120: [("notify", "service", "iCloud Drive stopped with an error")]})

    def test_sign_in_may_come_after_20_s(self):
        sent = self.run_until("sign-in-required", 300)
        self.assertEqual(sent, {20: [("notify", "sign_in", "iCloud Drive is read-only")]})

    def test_a_problem_gone_before_the_grace_ends_never_notifies(self):
        self.run_until("failed", 100)
        self.assertEqual(self.run_until("idle", 300), {})

    def test_each_login_notifies_once_more_while_unresolved(self):
        self.assertEqual(len(self.run_until("failed", 600)), 1)
        # The next login starts a new icon, with a new policy.
        self.policy = tray_model.NotificationPolicy(NOW_MONO + 700)
        sent = self.at(700).run_until("failed", 1200)
        self.assertEqual(sent, {820: [("notify", "service", "iCloud Drive stopped with an error")]})


class DebounceTests(PolicyTestCase):
    def setUp(self):
        super().setUp()
        self.policy = tray_model.NotificationPolicy(NOW_MONO - 1000)  # started long ago

    def test_an_expired_session_must_last_60_s(self):
        self.at(0).feed("session-expired", auth__since=lambda now, mono: now)
        sent = self.at(2).run_until("session-expired", 200, auth__since=NOW)
        self.assertEqual(sent, {60: [("notify", "sign_in", "iCloud session expired")]})

    def test_an_expiry_cleared_within_60_s_says_nothing(self):
        self.run_until("session-expired", 50, auth__since=NOW)
        self.assertEqual(self.at(52).run_until("idle", 300), {})

    def test_an_expiry_older_than_the_icon_is_due_at_once(self):
        # auth.since says it has lasted 15 minutes already.
        self.assertEqual(self.at(0).feed("session-expired"), [("notify", "sign_in", "iCloud session expired")])

    def test_not_responding_must_last_2_min(self):
        # The heartbeat just went stale (30 s old).
        sent = self.run_until("not-responding", 300, heartbeat_mono=NOW_MONO - 31)
        self.assertEqual(sent, {120: [("notify", "service", "iCloud Drive isn't responding")]})

    def test_not_responding_for_long_is_due_at_once(self):
        sent = self.run_until("not-responding", 10, heartbeat_mono=NOW_MONO - 200)
        self.assertEqual(sent, {0: [("notify", "service", "iCloud Drive isn't responding")]})

    def test_started_offline_waits_for_the_network_and_2_min(self):
        fresh = {"auth__since": NOW}
        self.assertEqual(self.run_until("started-offline", 300, network=False, **fresh), {})
        self.assertEqual(self.at(302).run_until("started-offline", 400, network=None, **fresh), {})
        sent = self.at(402).run_until("started-offline", 600, network=True, **fresh)
        self.assertEqual(sent, {402: [("notify", "sign_in", "iCloud Drive started offline")]})

    def test_started_offline_with_the_network_back_early(self):
        sent = self.run_until("started-offline", 300, network=True, auth__since=NOW)
        self.assertEqual(sent, {120: [("notify", "sign_in", "iCloud Drive started offline")]})


class EpisodeTests(PolicyTestCase):
    def setUp(self):
        super().setUp()
        self.policy = tray_model.NotificationPolicy(NOW_MONO - 1000)

    def test_once_per_episode(self):
        sent = self.run_until("failed", 3600, step=10)
        self.assertEqual(list(sent), [0])

    def test_withdrawn_on_recovery_with_no_fixed_message(self):
        self.assertEqual(self.at(0).feed("sign-in-required"), [("notify", "sign_in", "iCloud Drive is read-only")])
        self.assertEqual(self.at(10).feed("idle"), [("close", "sign_in")])
        self.assertEqual(self.at(20).run_until("idle", 200), {})

    def test_service_notification_is_withdrawn_when_it_runs_again(self):
        self.at(0).feed("needs-restart")
        self.assertEqual(self.at(10).feed("starting"), [("close", "service")])

    def test_a_new_episode_after_recovery_notifies_again(self):
        self.at(0).feed("failed")
        self.at(10).feed("idle")
        self.assertEqual(self.at(40).feed("failed"), [("notify", "service", "iCloud Drive stopped with an error")])

    def test_another_kind_of_problem_replaces_the_notification(self):
        self.at(0).feed("session-expired")
        # A replacement is a notify for the same category; tray.Notifier reuses the id.
        self.assertEqual(self.at(40).feed("terms-changed"), [("notify", "sign_in", "Apple updated the iCloud terms")])

    def test_states_that_cant_tell_keep_the_episode(self):
        self.at(0).feed("session-expired")
        for second, name in ((10, "status-unavailable"), (20, "not-responding"), (30, "session-expired")):
            self.assertEqual(self.at(second).feed(name), [], name)

    def test_sign_in_buttons_that_cant_run_are_withdrawn_until_it_runs_again(self):
        self.at(0).feed("session-expired")
        # Reconnect from a terminal: the driver restarts. Reconnect and Sign
        # In Again aren't in the menu meanwhile, so the notification goes.
        self.assertEqual(self.at(10).feed("restarting"), [("close", "sign_in")])
        for second, name in ((20, "starting"), (30, "stopped"), (40, "failed"), (45, "not-set-up"),
                             (50, "status-unavailable"), (55, "waiting-for-network")):
            commands = self.at(second).feed(name)
            self.assertEqual([command for command in commands if command[1] == "sign_in"], [], name)
        # Running again and still expired: the same episode goes out once more
        # (at least 30 s after the "stopped with an error" one).
        self.assertEqual(self.at(60).feed("session-expired"), [])
        self.assertEqual(self.at(70).feed("session-expired"), [("notify", "sign_in", "iCloud session expired")])
        self.assertEqual(self.at(110).feed("session-expired"), [])

    def test_a_withdrawn_sign_in_problem_that_is_gone_after_a_start_says_nothing(self):
        self.at(0).feed("session-expired")
        self.assertEqual(self.at(10).feed("stopped"), [("close", "sign_in")])
        self.assertEqual(self.at(20).feed("starting"), [])
        self.assertEqual(self.at(60).run_until("idle", 200), {})

    def test_after_your_start_a_withdrawn_sign_in_problem_is_not_sent_again(self):
        self.at(0).feed("session-expired")
        self.assertEqual(self.at(10).feed("stopped"), [("close", "sign_in")])
        self.policy.note_action(NOW_MONO + 20)  # you chose Start
        self.assertEqual(self.at(30).run_until("session-expired", 400), {})

    def test_keeps_stopping_only_while_the_driver_is_down(self):
        _, _, unit = inputs("keeps-stopping", NOW, NOW_MONO)
        running = dict(unit, ActiveState="active", SubState="running")
        # It recovered: the state lasts 10 minutes, but nothing is said.
        self.assertEqual(self.at(0).run_until("keeps-stopping", 120, step=10, unit=running), {})
        # It crashes again within the 10 minutes: now it's due.
        commands = self.policy.update(*self.keeps_stopping_inputs(130, unit), NOW_MONO + 130, NOW + 130)
        self.assertEqual(summarize(commands), [("notify", "service", "iCloud Drive keeps stopping")])
        self.assertIn("The iCloud Drive folder isn't available.", commands[0]["body"])

    def test_keeps_stopping_names_the_folder_only_when_it_is_down(self):
        state, _, unit = inputs("keeps-stopping", NOW, NOW_MONO)
        command = self.policy._command("service", "keeps_stopping", state, dict(unit, ActiveState="active"))
        self.assertEqual(command["body"], "It exited with an error 2 times in 10 minutes.")

    def keeps_stopping_inputs(self, second, unit):
        state, snapshot, _ = inputs("keeps-stopping", NOW + second, NOW_MONO + second)
        return state, snapshot, unit

    def test_a_sign_in_problem_hidden_by_a_full_disk_stays(self):
        # A full disk comes before "started offline" in the icon.
        self.assertEqual(self.at(0).feed("started-offline", network=True),
                         [("notify", "sign_in", "iCloud Drive started offline")])
        self.assertEqual(self.at(10).feed("disk-full", auth=lambda now, mono: {
            "state": "signed_out", "reason": "offline_at_startup", "since": now - 900, "last_ok_at": None}), [])
        self.assertEqual(self.at(20).feed("disk-full"), [("close", "sign_in")])

    def test_needs_restart_hides_sign_in_until_restarted(self):
        signed_out = {"auth": lambda now, mono: {
            "state": "signed_out", "reason": "reauth_required", "since": now - 60, "last_ok_at": None}}
        self.assertEqual(self.at(0).feed("needs-restart", **signed_out),
                         [("notify", "service", "iCloud Drive needs a restart")])
        self.assertEqual(self.at(10).feed("starting"), [("close", "service")])
        self.assertEqual(self.at(40).feed("sign-in-required"), [("notify", "sign_in", "iCloud Drive is read-only")])

    def test_sign_in_failing_on_a_server_error_closes_the_older_notification(self):
        self.at(0).feed("session-expired")
        commands = self.at(40).feed("idle", auth=lambda now, mono: {
            "state": "signed_out", "reason": "server_error", "since": now, "last_ok_at": None})
        self.assertEqual(commands, [("close", "sign_in")])

    def test_keeps_stopping_then_failed_are_two_episodes(self):
        self.assertEqual(self.at(0).feed("keeps-stopping"), [("notify", "service", "iCloud Drive keeps stopping")])
        self.assertEqual(self.at(10).feed("failed"), [("close", "service")])  # due, but within 30 s
        self.assertEqual(self.at(30).feed("failed"), [("notify", "service", "iCloud Drive stopped with an error")])


class RateLimitTests(PolicyTestCase):
    def setUp(self):
        super().setUp()
        self.policy = tray_model.NotificationPolicy(NOW_MONO - 1000)

    def feed_both(self, second):
        """A driver that needs a restart and whose status file says sign-in is needed."""
        now, now_mono = NOW + second, NOW_MONO + second
        restart_state, restart_snapshot, restart_unit = inputs("needs-restart", now, now_mono)
        _, snapshot, unit = inputs("sign-in-required", now, now_mono)
        sign_in_state, _, _ = inputs("sign-in-required", now, now_mono)
        commands = self.policy.update(sign_in_state, snapshot, unit, now_mono, now)
        commands += self.policy.update(restart_state, restart_snapshot, restart_unit, now_mono, now)
        return summarize(commands)

    def test_at_most_one_new_notification_every_30_s(self):
        self.assertEqual(self.feed_both(0), [("notify", "sign_in", "iCloud Drive is read-only")])
        self.assertEqual(self.feed_both(28), [])
        self.assertEqual(self.feed_both(30), [("notify", "service", "iCloud Drive needs a restart")])


class ManualStopTests(PolicyTestCase):
    def setUp(self):
        super().setUp()
        self.policy = tray_model.NotificationPolicy(NOW_MONO - 1000)

    def test_stops_you_asked_for_never_notify(self):
        for name in ("stopped", "stopped-after-timeout"):
            self.assertEqual(self.run_until(name, 600, step=30), {}, name)

    def test_a_failed_unit_whose_result_is_success_or_timeout_never_notifies(self):
        for result in ("success", "timeout"):
            state, snapshot, unit = inputs("failed", NOW, NOW_MONO)
            self.assertEqual(state["id"], "failed")
            commands = self.policy.update(state, snapshot, dict(unit, Result=result), NOW_MONO, NOW)
            self.assertEqual(commands, [], result)

    def test_nothing_due_within_3_min_of_your_action(self):
        self.policy.note_action(NOW_MONO)
        # You chose Restart; it failed. Never notified for this episode.
        self.assertEqual(self.run_until("failed", 600, step=10), {})
        self.at(610).feed("idle")
        # A later, separate failure does notify.
        self.assertEqual(self.at(620).feed("failed"), [("notify", "service", "iCloud Drive stopped with an error")])

    def test_your_action_withdraws_nothing_already_shown(self):
        self.at(0).feed("session-expired")
        self.policy.note_action(NOW_MONO + 5)
        self.assertEqual(self.at(10).feed("session-expired"), [])
        # Reconnect didn't help: the restarted driver says read-only. Dropped,
        # and the stale expiry notification goes.
        self.assertEqual(self.at(60).feed("sign-in-required"), [("close", "sign_in")])
        self.assertEqual(self.at(400).feed("sign-in-required"), [])

    def test_expiry_due_after_your_reconnect_is_dropped(self):
        self.at(0).feed("session-expired", auth__since=NOW)
        self.policy.note_action(NOW_MONO + 30)
        self.assertEqual(self.at(32).run_until("session-expired", 400, auth__since=NOW), {})


# -- The controller runs the policy's commands -----------------------------------------


class Clock:
    def __init__(self):
        self.now = NOW
        self.mono = NOW_MONO

    def time(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds


class FakeUI:
    def __init__(self):
        self.view = None

    def update(self, view):
        self.view = view

    def quit(self):
        pass


class FakeNotifier:
    def __init__(self):
        self.calls = []

    def show(self, command):
        self.calls.append(("show", command["category"], command["title"], command["body"]))

    def close(self, category):
        self.calls.append(("close", category))


class FakeActions:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="icloud-tray-notify-test-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.clock = Clock()
        self.notifier = FakeNotifier()
        self.actions = FakeActions()
        self.ui = FakeUI()
        self.status = mock.Mock()
        self.unit = None
        self.network = True
        self.controller = self.make()

    def make(self, demo=None, notifier=True, actions=None):
        return tray.TrayController(
            self.ui, actions or self.actions, systemd=None, status=self.status,
            reauth_path=os.path.join(self.dir, "reauth.pid"), monotonic=self.clock.monotonic,
            clock=self.clock.time, demo=demo, notifier=self.notifier if notifier else None,
            network=lambda: self.network,
        )

    def show(self, name, **changes):
        """Tick with fixture *name*'s status file (systemd unavailable: the writer's pid decides)."""
        state, snapshot, unit = inputs(name, self.clock.now, self.clock.mono, **changes)
        if snapshot is not None:
            snapshot["pid"] = os.getpid()
        self.status.poll.return_value = snapshot
        self.controller.tick()
        return self.ui.view

    def test_sends_after_the_grace_and_withdraws_on_recovery(self):
        self.assertEqual(self.show("sign-in-required")["state_id"], "sign_in")
        self.assertEqual(self.notifier.calls, [])
        self.clock.advance(20)
        self.show("sign-in-required")
        self.assertEqual(self.notifier.calls, [("show", "sign_in", "iCloud Drive is read-only",
                                                "It started without a valid iCloud session. Sign in to sync again.")])
        self.clock.advance(2)
        self.show("idle")
        self.assertEqual(self.notifier.calls[-1], ("close", "sign_in"))

    def test_no_notifier_no_policy(self):
        controller = self.make(notifier=False)
        self.assertIsNone(controller.policy)
        self.clock.advance(1000)
        self.status.poll.return_value = None
        controller.tick()
        self.assertEqual(self.notifier.calls, [])

    def test_buttons_run_the_menu_action_with_the_activation_token(self):
        self.clock.advance(100)
        self.show("session-expired")
        self.controller.notification_action("sign_in", "token-1")
        self.assertEqual(self.actions.calls[-1], ("sign_in", (), {"accept_terms": False, "activation_token": "token-1"}))
        self.controller.notification_action("reconnect", "token-2")
        self.assertEqual(self.actions.calls[-1][0], "restart")
        self.assertEqual(self.controller.reconnect_at, self.clock.now)
        self.controller.notification_action("view_log", None)
        self.assertEqual(self.actions.calls[-1], ("view_log", (), {}))

    def test_a_button_for_a_problem_that_is_over_does_nothing(self):
        self.show("idle")
        with self.assertLogs("icloud-tray", "INFO") as logs:
            self.controller.notification_action("reconnect", None)
            self.controller.notification_action("bogus", None)
        self.assertEqual(self.actions.calls, [])
        self.assertIn("not available right now", logs.output[0])

    def test_your_actions_quiet_the_policy(self):
        self.clock.advance(200)
        self.show("session-expired")
        self.controller.activate("primary1")  # Reconnect
        self.assertEqual(self.controller.policy.last_action_mono, self.clock.mono)
        self.controller.policy.last_action_mono = None
        self.controller.activate("view_log")  # doesn't touch the service
        self.assertIsNone(self.controller.policy.last_action_mono)

    def test_notifier_errors_stay_out_of_the_menu(self):
        self.notifier.show = mock.Mock(side_effect=RuntimeError("bus gone"))
        self.clock.advance(200)
        with self.assertLogs("icloud-tray", "ERROR") as logs:
            self.show("needs-restart")
        self.assertIn("Couldn't update the notifications", logs.output[0])
        self.assertEqual(self.controller.consecutive_errors, 0)
        self.assertNotEqual(self.ui.view["state_id"], "tray_error")

    def test_demo_shows_its_notification_at_once_and_says_so(self):
        actions = tray.DemoActions()
        controller = self.make(demo=["session-expired"], actions=actions)
        controller.tick()
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertTrue(self.notifier.calls[0][3].endswith(tray.DEMO_NOTIFICATION_NOTE))
        with self.assertLogs("icloud-tray", "INFO"):
            controller.notification_action("sign_in", "token")
        self.assertEqual(actions.calls, ["open a terminal running ./icloudctl reauth (with an activation token)"])

    def test_activation_token_reaches_the_terminal(self):
        spawned = []
        actions = tray.Actions(mock.Mock(), lambda *args: spawned.append(args), None,
                               which=lambda name: "/usr/bin/kgx" if name == "kgx" else None)
        actions.view_log(activation_token="abc")
        argv, environ = spawned[-1]
        self.assertEqual(argv[6:8], ["/usr/bin/kgx", "--"])
        self.assertEqual(environ, {"XDG_ACTIVATION_TOKEN": "abc", "DESKTOP_STARTUP_ID": "abc"})
        actions.sign_in()
        self.assertEqual(len(spawned[-1]), 1)


# -- tray.Notifier against a fake bus ----------------------------------------------------


class FakeVariant:
    def __init__(self, signature, value):
        self.signature = signature
        self.value = value

    def unpack(self):
        return self.value


class FakeGLib:
    Variant = FakeVariant

    class VariantType:
        @staticmethod
        def new(signature):
            return signature

    @staticmethod
    def markup_escape_text(text, length=-1):
        return html.escape(text)


class FakeBus:
    """Records calls; reply() answers the oldest pending one.

    emit_<Signal>(*args, sender=SERVER) delivers a signal to the subscriber.
    """

    SERVER = ":1.9"

    def __init__(self):
        self.calls = []
        self.pending = []
        self.subscriptions = []

    def call(self, name, path, interface, method, params, reply_type, flags, timeout, cancellable, callback, data):
        self.calls.append((method, params.value if params is not None else None))
        self.pending.append(callback)

    def call_sync(self, name, path, interface, method, params, *rest):
        self.calls.append((method + " (sync)", params.value))

    def call_finish(self, result):
        if isinstance(result, Exception):
            raise result
        return FakeVariant("", result)

    def reply(self, value):
        self.pending.pop(0)(self, value, None)

    def signal_subscribe(self, sender, interface, member, path, arg0, flags, callback):
        self.subscriptions.append((sender, interface, member, path))
        setattr(self, "emit_" + member, lambda *args, sender=self.SERVER: callback(
            self, sender, path, interface, member, FakeVariant("", args)))
        return len(self.subscriptions)


def notify_command(category="sign_in", title="iCloud session expired"):
    return {"op": "notify", "category": category, "kind": "x", "title": title,
            "body": "Downloaded files still open & more.", "icon": "dialog-warning-symbolic",
            "actions": [("reconnect", "Reconnect"), ("sign_in", "Sign In Again…")]}


class NotifierTests(unittest.TestCase):
    def setUp(self):
        ns = mock.Mock()
        ns.GLib = FakeGLib
        self.watch = {}
        ns.Gio.bus_watch_name_on_connection.side_effect = lambda bus, name, flags, appeared, vanished: (
            self.watch.update(appeared=appeared, vanished=vanished) or 7)
        self.bus = FakeBus()
        self.actions = []
        self.notifier = tray.Notifier(ns, self.bus, lambda action, token: self.actions.append((action, token)))
        self.notifier.start()
        # As if the name watch had seen the server; appeared() would also ask GetCapabilities.
        self.notifier.owner = FakeBus.SERVER

    def notify_args(self, index=-1):
        method, args = [call for call in self.bus.calls if call[0] == "Notify"][index]
        return dict(zip(("app", "replaces", "icon", "title", "body", "actions", "hints", "timeout"), args))

    def test_subscribes_to_the_servers_signals(self):
        self.assertEqual(sorted(member for _, _, member, _ in self.bus.subscriptions),
                         ["ActionInvoked", "ActivationToken", "NotificationClosed"])
        for sender, interface, _, path in self.bus.subscriptions:
            self.assertEqual((sender, interface, path), (tray.NOTIFICATIONS_NAME, tray.NOTIFICATIONS_INTERFACE,
                                                         tray.NOTIFICATIONS_PATH))

    def test_notify_then_replace_then_close(self):
        self.notifier.show(notify_command())
        args = self.notify_args()
        self.assertEqual((args["app"], args["replaces"], args["title"], args["timeout"]),
                         ("iCloud Drive", 0, "iCloud session expired", -1))
        self.assertEqual(args["actions"], ["reconnect", "Reconnect", "sign_in", "Sign In Again…"])
        self.assertEqual(args["hints"]["urgency"].signature, "y")
        self.assertEqual(args["hints"]["urgency"].value, 1)
        self.bus.reply((41,))
        self.notifier.show(notify_command(title="Apple updated the iCloud terms"))
        self.assertEqual(self.notify_args()["replaces"], 41)
        self.bus.reply((41,))
        self.notifier.close("sign_in")
        self.assertEqual(self.bus.calls[-1], ("CloseNotification", (41,)))
        self.notifier.close("sign_in")  # nothing up: no call
        self.assertEqual(len(self.bus.calls), 3)

    def test_commands_wait_for_the_reply_to_notify(self):
        self.notifier.show(notify_command())
        self.notifier.close("sign_in")
        self.notifier.show(notify_command(title="later"))
        self.assertEqual(len(self.bus.calls), 1)
        self.bus.reply((5,))
        # Only the last queued command runs, replacing the first notification.
        self.assertEqual(self.notify_args()["title"], "later")
        self.assertEqual(self.notify_args()["replaces"], 5)
        self.bus.reply((5,))
        self.notifier.show(notify_command())
        self.notifier.close("sign_in")
        self.bus.reply((5,))
        self.assertEqual(self.bus.calls[-1], ("CloseNotification", (5,)))

    def test_works_without_a_notification_server(self):
        self.watch["vanished"](self.bus, tray.NOTIFICATIONS_NAME)
        self.notifier.show(notify_command())
        with self.assertLogs("icloud-tray", "ERROR") as logs:
            self.bus.reply(RuntimeError("The name org.freedesktop.Notifications was not provided"))
        self.assertIn("Couldn't show a notification", logs.output[0])
        self.notifier.show(notify_command())
        self.assertEqual(self.notify_args()["replaces"], 0)

    def test_buttons_and_tokens_only_for_its_own_notifications(self):
        self.notifier.show(notify_command())
        self.bus.reply((12,))
        self.bus.emit_ActivationToken(99, "someone-elses")
        self.bus.emit_ActionInvoked(99, "reconnect")
        self.bus.emit_ActionInvoked(12, "delete-everything")
        self.assertEqual(self.actions, [])
        self.bus.emit_ActivationToken(12, "token-12")
        self.bus.emit_ActionInvoked(12, "sign_in")
        self.assertEqual(self.actions, [("sign_in", "token-12")])
        self.bus.emit_ActionInvoked(12, "reconnect")  # the token was used up
        self.assertEqual(self.actions[-1], ("reconnect", None))
        self.bus.emit_NotificationClosed(12, 2)
        self.bus.emit_ActionInvoked(12, "reconnect")
        self.assertEqual(len(self.actions), 2)
        # Closed: the next one is new rather than a replacement.
        self.notifier.show(notify_command())
        self.assertEqual(self.notify_args()["replaces"], 0)

    def test_signals_count_only_from_the_servers_current_name(self):
        self.notifier.show(notify_command())
        self.bus.reply((12,))
        # Another program on the bus sends the server's signals for its id.
        self.bus.emit_ActivationToken(12, "impostor-token", sender=":1.66")
        self.bus.emit_ActionInvoked(12, "reconnect", sender=":1.66")
        self.bus.emit_NotificationClosed(12, 2, sender=":1.66")
        self.assertEqual(self.actions, [])
        self.assertEqual(self.notifier.tokens, {})
        self.assertEqual(self.notifier.slots["sign_in"]["id"], 12)
        # A token for another program's notification is not kept.
        self.bus.emit_ActivationToken(99, "someone-elses")
        self.assertEqual(self.notifier.tokens, {})
        self.bus.emit_ActivationToken(12, "token-12")
        self.bus.emit_ActionInvoked(12, "reconnect")
        self.assertEqual(self.actions, [("reconnect", "token-12")])

    def test_the_server_name_follows_the_name_watch(self):
        self.watch["vanished"](self.bus, tray.NOTIFICATIONS_NAME)
        self.assertIsNone(self.notifier.owner)
        self.notifier.show(notify_command())
        self.bus.reply((12,))
        self.bus.emit_ActionInvoked(12, "reconnect")
        self.assertEqual(self.actions, [], "no server: nothing counts")
        self.watch["appeared"](self.bus, tray.NOTIFICATIONS_NAME, ":1.20")
        self.assertEqual(self.notifier.owner, ":1.20")
        self.bus.emit_ActionInvoked(12, "reconnect")
        self.assertEqual(self.actions, [], "from the old server's name")
        self.bus.emit_ActionInvoked(12, "reconnect", sender=":1.20")
        self.assertEqual(self.actions, [("reconnect", None)])

    def test_follows_the_servers_capabilities(self):
        self.watch["appeared"](self.bus, tray.NOTIFICATIONS_NAME, FakeBus.SERVER)
        self.assertEqual(self.bus.calls[-1], ("GetCapabilities", None))
        self.bus.reply((["body", "body-markup"],))
        self.notifier.show(notify_command())
        args = self.notify_args()
        self.assertEqual(args["actions"], [])
        self.assertEqual(args["body"], "Downloaded files still open &amp; more. In the iCloud Drive menu, choose "
                                       "Reconnect or Sign In Again….")
        self.bus.reply((3,))
        self.bus.emit_ActionInvoked(3, "reconnect")
        self.assertEqual(self.actions, [])
        # A new server knows none of the old ids and is asked again.
        self.watch["vanished"](self.bus, tray.NOTIFICATIONS_NAME)
        self.assertIsNone(self.notifier.capabilities)
        self.notifier.show(notify_command())
        self.assertEqual(self.notify_args()["replaces"], 0)
        self.assertEqual(self.notify_args()["actions"][0], "reconnect")

    def test_withdraws_everything_at_exit(self):
        self.notifier.show(notify_command())
        self.bus.reply((8,))
        self.notifier.show(notify_command(category="service", title="iCloud Drive needs a restart"))
        self.bus.reply((9,))
        self.notifier.withdraw_all()
        self.assertEqual(sorted(call for call in self.bus.calls if "sync" in call[0]),
                         [("CloseNotification (sync)", (8,)), ("CloseNotification (sync)", (9,))])

    def test_a_failing_handler_is_contained(self):
        self.notifier.on_action = mock.Mock(side_effect=RuntimeError("boom"))
        self.notifier.show(notify_command())
        self.bus.reply((4,))
        with self.assertLogs("icloud-tray", "ERROR"):
            self.bus.emit_ActionInvoked(4, "reconnect")


if __name__ == "__main__":
    unittest.main()
