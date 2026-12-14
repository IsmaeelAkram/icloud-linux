"""Tests for tray.py's parts that don't need gi: the controller, the status
source, the actions and the GTK wrapper (against a fake gi namespace).

Standard library only; runs under the venv Python and /usr/bin/python3.
"""

import contextlib
import copy
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import icloud_status
import status_fixtures
import tray
import tray_model


class Clock:
    def __init__(self, now=1796998620.0, mono=100000.0):
        self.now = now
        self.mono = mono

    def time(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds


class FakeUI:
    def __init__(self):
        self.views = []
        self.quits = 0
        self.fail = 0

    def update(self, view):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("drawing failed")
        self.views.append(view)

    def quit(self):
        self.quits += 1

    @property
    def view(self):
        return self.views[-1]


class FakeSystemd:
    available = True

    def __init__(self):
        self.callbacks = []

    def refresh(self, callback):
        self.callbacks.append(callback)

    def reply(self, unit):
        self.callbacks.pop(0)(unit)


class FakeActions:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


class ControllerTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="icloud-tray-test-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.status_path = os.path.join(self.dir, "status.json")
        self.reauth_path = os.path.join(self.dir, "reauth.pid")
        self.clock = Clock()
        self.ui = FakeUI()
        self.systemd = FakeSystemd()
        self.actions = FakeActions()
        self.controller = tray.TrayController(
            self.ui, self.actions, systemd=self.systemd,
            status=tray.StatusSource(self.status_path, monotonic=self.clock.monotonic),
            reauth_path=self.reauth_path, monotonic=self.clock.monotonic, clock=self.clock.time,
        )

    def scenario(self, name):
        return status_fixtures.scenarios(self.clock.now, self.clock.mono)[name]

    def write_reauth_pid(self):
        """Write reauth.pid for a live process that looks like 'bash .../icloudctl reauth'."""
        script = os.path.join(self.dir, "icloudctl")
        with open(script, "w") as handle:
            handle.write("import time\ntime.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, script, "reauth"], stdin=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        with open(self.reauth_path, "w") as handle:
            handle.write("%d\n" % proc.pid)

    def write_status(self, snapshot):
        fd = os.open(self.status_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(snapshot, handle)
        os.replace(self.status_path + ".tmp", self.status_path)

    def show(self, name):
        """Write scenario *name*'s status file, tick, and answer with its unit."""
        scenario = self.scenario(name)
        if scenario["snapshot"] is not None:
            self.write_status(scenario["snapshot"])
        self.controller.tick()
        self.systemd.reply(scenario["unit"])
        return self.ui.view


class StatusSourceTests(ControllerTestCase):
    def test_reads_again_only_when_the_file_changes(self):
        source = tray.StatusSource(self.status_path, monotonic=self.clock.monotonic)
        self.assertIsNone(source.poll())
        snapshot = self.scenario("idle")["snapshot"]
        self.write_status(snapshot)
        self.assertEqual(source.poll()["pid"], status_fixtures.DEMO_PID)
        for _ in range(3):
            source.poll()
        self.assertEqual(source.reads, 1)
        snapshot["seq"] += 1
        snapshot["phase"] = "stopping"
        self.write_status(snapshot)
        self.assertEqual(source.poll()["phase"], "stopping")
        self.assertEqual(source.reads, 2)
        os.unlink(self.status_path)
        self.assertIsNone(source.poll())

    def test_rejects_an_unsafe_file(self):
        self.write_status(self.scenario("idle")["snapshot"])
        os.chmod(self.status_path, 0o644)
        self.assertIsNone(tray.StatusSource(self.status_path).poll())


class TickTests(ControllerTestCase):
    def test_shows_the_state_after_systemd_answers(self):
        self.write_status(self.scenario("idle")["snapshot"])
        self.assertIs(self.controller.tick(), tray.SOURCE_CONTINUE)
        self.assertEqual(self.ui.views, [])  # waits for the asynchronous reply
        self.systemd.reply(self.scenario("idle")["unit"])
        self.assertEqual(self.ui.view["state_id"], "up_to_date")
        self.assertEqual(tray_model.visible_labels(self.ui.view)[:2], [
            "iCloud Drive is up to date", "Signed in \u00b7 last checked 4 min ago",
        ])

    def test_follows_a_stop(self):
        self.show("idle")
        self.assertEqual(self.show("stopped")["state_id"], "stopped")

    def test_restart_history_detects_keeps_stopping(self):
        unit = dict(self.scenario("restarting")["unit"])
        for count in (0, 1, 2):
            unit["NRestarts"] = count
            self.controller.tick()
            self.systemd.reply(dict(unit))
            self.clock.advance(60)
        self.assertEqual(self.ui.view["state_id"], "keeps_stopping")
        # A decrease (the unit was reset) starts the count again.
        unit["NRestarts"] = 0
        self.controller.tick()
        self.systemd.reply(dict(unit))
        self.assertEqual(self.ui.view["state_id"], "restarting")

    def test_without_systemd_the_writer_pid_decides(self):
        self.systemd.available = False
        snapshot = self.scenario("idle")["snapshot"]
        snapshot["pid"] = os.getpid()
        self.write_status(snapshot)
        self.controller.tick()
        self.assertEqual(self.ui.view["state_id"], "up_to_date")
        snapshot["pid"] = 2 ** 22 + 12345  # not running
        snapshot["seq"] += 1
        self.write_status(snapshot)
        self.controller.tick()
        self.assertEqual(self.ui.view["state_id"], "status_unavailable")

    def test_reauth_pid_file_shows_signing_in(self):
        self.write_reauth_pid()
        self.assertEqual(self.show("stopped")["state_id"], "signing_in")

    def test_a_reauth_pid_file_naming_another_program_is_ignored(self):
        with open(self.reauth_path, "w") as handle:
            handle.write("%d\n" % os.getpid())
        self.assertEqual(self.show("stopped")["state_id"], "stopped")

    def test_errors_never_stop_the_tick_and_show_after_three(self):
        self.show("idle")
        self.ui.fail = 3
        with self.assertLogs("icloud-tray", "ERROR") as logs:
            for _ in range(3):
                self.assertIs(self.controller.tick(), tray.SOURCE_CONTINUE)
                self.systemd.reply(self.scenario("idle")["unit"])
        # Logged once; the other two were rate-limited.
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.ui.view["rows"]["detail2"]["label"], tray_model.ERROR_HEADLINE)
        self.assertEqual(self.ui.view["rows"]["headline"]["label"], "iCloud Drive is up to date")
        # The next good refresh clears it.
        self.show("idle")
        self.show("idle")
        self.assertFalse(self.ui.view["rows"]["detail2"]["visible"])

    def test_a_failing_status_source_is_contained(self):
        self.controller.status = mock.Mock(poll=mock.Mock(side_effect=OSError("boom")))
        with self.assertLogs("icloud-tray", "ERROR"):
            for _ in range(3):
                self.assertIs(self.controller.tick(), tray.SOURCE_CONTINUE)
        self.assertEqual(self.ui.view["state_id"], "tray_error")


class ActionTests(ControllerTestCase):
    def test_actions_run_what_the_menu_shows(self):
        self.show("session-expired")
        self.controller.activate("primary1")  # Reconnect
        self.assertEqual(self.actions.calls[-1][0], "restart")
        self.assertEqual(self.controller.reconnect_at, self.clock.now)
        self.controller.activate("primary2")  # Sign In Again...
        self.assertEqual(self.actions.calls[-1], ("sign_in", (), {"accept_terms": False}))
        self.controller.activate("view_log")
        self.assertEqual(self.actions.calls[-1][0], "view_log")
        self.controller.activate("open_folder")
        self.assertEqual(self.actions.calls[-1], ("open_folder", ("/home/user/iCloud",), {}))

    def test_accept_terms(self):
        self.show("terms-changed")
        self.controller.activate("primary1")
        self.assertEqual(self.actions.calls[-1], ("sign_in", (), {"accept_terms": True}))

    def test_check_now_greys_until_the_driver_reports_it(self):
        self.show("idle")
        self.controller.activate("check_now")
        self.assertEqual(self.actions.calls[-1][0], "check_now")
        self.assertFalse(self.ui.view["rows"]["check_now"]["sensitive"])
        self.controller.activate("check_now")  # greyed: ignored
        self.assertEqual(len(self.actions.calls), 1)
        self.clock.advance(tray.CHECK_REQUEST_SECONDS + 1)
        self.assertTrue(self.show("idle")["rows"]["check_now"]["sensitive"])

    def test_start_when_stopped(self):
        self.show("stopped")
        self.controller.activate("restart")
        self.assertEqual(self.actions.calls[-1][0], "start")

    def test_stale_or_hidden_rows_do_nothing(self):
        self.write_reauth_pid()
        self.assertEqual(self.show("signing-in")["state_id"], "signing_in")
        for key in ("restart", "check_now", "open_folder", "primary1", "headline", "nonsense"):
            self.controller.activate(key)
        self.assertEqual(self.actions.calls, [])

    def test_quit_stops_icloud_drive_first(self):
        self.show("idle")
        self.controller.activate("quit")
        (name, (done,), _), = self.actions.calls
        self.assertEqual((name, self.ui.quits), ("stop", 0))
        done(True)
        self.assertEqual(self.ui.quits, 1)

    def test_quit_keeps_the_icon_if_the_stop_fails(self):
        self.show("idle")
        self.controller.activate("quit")
        with self.assertLogs("icloud-tray", "ERROR"):
            self.actions.calls[0][1][0](False)
        self.assertEqual(self.ui.quits, 0)
        self.assertEqual(self.ui.view["rows"]["detail2"]["label"], tray_model.STOP_FAILED)

    def test_quit_when_icloud_drive_isnt_running(self):
        for name in ("stopped", "failed", "not-set-up"):
            self.ui.quits = 0
            self.show(name)
            self.controller.activate("quit")
            self.assertEqual((self.ui.quits, self.actions.calls), (1, []), name)

    def test_a_failing_action_is_contained(self):
        self.show("idle")
        self.controller.actions = mock.Mock(view_log=mock.Mock(side_effect=OSError("no")))
        with self.assertLogs("icloud-tray", "ERROR"):
            self.controller.activate("view_log")

    def test_real_actions_backend(self):
        systemd = mock.Mock()
        spawned = []
        opened = []
        actions = tray.Actions(systemd, spawned.append, opened.append,
                               which=lambda name: "/usr/bin/" + name if name == "gnome-terminal" else None)
        actions.check_now()
        systemd.kill_main.assert_called_once_with(signal.SIGUSR1)
        actions.restart()
        actions.start()
        self.assertEqual([c.args for c in systemd.unit_job.call_args_list], [("RestartUnit",), ("StartUnit",)])
        actions.open_folder("/home/user/iCloud")
        actions.open_folder(None)
        self.assertEqual(opened, ["/home/user/iCloud"])
        actions.sign_in(accept_terms=True)
        self.assertEqual(spawned[-1], [
            "systemd-run", "--user", "--scope", "--collect", "--quiet", "--",
            "/usr/bin/gnome-terminal", "--", "sh", "-c", tray.TERMINAL_SCRIPT, tray.ICLOUDCTL,
            "reauth", "--accept-terms",
        ])
        actions.view_log()
        self.assertEqual(spawned[-1][-2:], [tray.ICLOUDCTL, "logs"])

    def test_no_terminal_logs_the_command(self):
        spawned = []
        actions = tray.Actions(mock.Mock(), spawned.append, None, which=lambda name: None)
        with self.assertLogs("icloud-tray", "WARNING") as logs:
            actions.sign_in()
        self.assertEqual(spawned, [])
        self.assertIn("icloudctl reauth", logs.output[0])

    def test_terminal_order(self):
        available = {"xterm", "konsole", "gnome-terminal"}
        command = tray.terminal_command(["true"], which=lambda name: name if name in available else None)
        self.assertEqual(command[6:], ["gnome-terminal", "--", "true"])
        available = {"x-terminal-emulator", "xterm"}
        command = tray.terminal_command(["true"], which=lambda name: name if name in available else None)
        self.assertEqual(command[6:], ["x-terminal-emulator", "-e", "true"])
        command = tray.terminal_command(["true"], which=lambda name: name if name == "xdg-terminal-exec" else None)
        self.assertEqual(command[6:], ["xdg-terminal-exec", "true"])

    def test_terminal_script_passes_arguments_without_interpolating(self):
        argv = tray.icloudctl_in_terminal("reauth", ["--accept-terms"], which=lambda name: None, icloudctl="/x")
        self.assertIsNone(argv)
        # Run the same sh -c script directly: "$0" is the program, "$@" its arguments.
        stub = os.path.join(self.dir, "fake icloudctl")
        with open(stub, "w") as handle:
            handle.write("#!/bin/sh\nprintf '%s|' \"$@\" > \"$(dirname \"$0\")/args\"\n")
        os.chmod(stub, 0o755)
        import subprocess
        subprocess.run(["sh", "-c", tray.TERMINAL_SCRIPT, stub, "reauth", "$(touch pwned) ; x"],
                       input="\n", universal_newlines=True, stdout=subprocess.DEVNULL, timeout=10, check=True)
        with open(os.path.join(self.dir, "args")) as handle:
            self.assertEqual(handle.read(), "reauth|$(touch pwned) ; x|")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "pwned")))


class SystemdClientTests(unittest.TestCase):
    """The parts of SystemdClient that need no bus (see test_tray_dbus for the rest)."""

    def make(self):
        clock = Clock()
        ns = mock.Mock()
        bus = mock.Mock()
        client = tray.SystemdClient(ns, bus, monotonic=clock.monotonic)
        return client, bus, clock

    def test_one_request_at_a_time_and_a_lost_reply_is_given_up(self):
        client, bus, clock = self.make()
        answers = []
        client.refresh(answers.append)
        client.refresh(answers.append)
        self.assertEqual(bus.call.call_count, 1)  # LoadUnit, still pending
        lost_reply = bus.call.call_args[0][9]
        clock.advance(tray.STUCK_REFRESH_SECONDS)
        with self.assertLogs("icloud-tray", "ERROR"):
            client.refresh(answers.append)
        self.assertEqual(bus.call.call_count, 2)
        # The late answer to the first request is ignored; the new one counts.
        bus.call_finish.side_effect = RuntimeError("late")
        with self.assertLogs("icloud-tray", "ERROR"):
            lost_reply(bus, mock.Mock(), None)
        self.assertEqual(answers, [])
        self.assertTrue(client.pending)
        bus.call.call_args[0][9](bus, mock.Mock(), None)
        self.assertEqual(answers, [None])
        self.assertFalse(client.pending)

    def test_a_failing_callback_still_ends_the_request(self):
        client, bus, clock = self.make()
        answers = []
        client.refresh(answers.append)
        bus.call_finish.return_value.unpack.side_effect = ValueError("odd reply")
        with self.assertLogs("icloud-tray", "ERROR"):
            bus.call.call_args[0][9](bus, mock.Mock(), None)
        self.assertEqual(answers, [None])
        self.assertFalse(client.pending)


class DemoTests(ControllerTestCase):
    def make(self, names):
        actions = tray.DemoActions()
        controller = tray.TrayController(
            self.ui, actions, systemd=None, status=mock.Mock(), reauth_path=self.reauth_path,
            monotonic=self.clock.monotonic, clock=self.clock.time, demo=names,
        )
        return controller, actions

    def test_demo_actions_only_log(self):
        controller, actions = self.make(["session-expired"])
        controller.tick()
        self.assertEqual(self.ui.view["state_id"], "sign_in")
        with self.assertLogs("icloud-tray", "INFO") as logs:
            for key in ("primary1", "primary2", "open_folder", "check_now", "view_log"):
                controller.activate(key)
        self.assertEqual(actions.calls, [
            "restart icloud.service", "open a terminal running ./icloudctl reauth",
            "open the iCloud Drive folder", "send SIGUSR1 to icloud.service",
            "open a terminal running ./icloudctl logs",
        ])
        self.assertTrue(all("Demo: would" in line for line in logs.output))
        controller.status.poll.assert_not_called()

    def test_all_advances_on_a_timer_and_with_next(self):
        controller, _ = self.make(["idle", "stopped", "failed"])
        controller.tick()
        self.assertEqual(self.ui.view["state_id"], "up_to_date")
        self.clock.advance(tray.DEMO_ADVANCE_SECONDS)
        controller.tick()
        self.assertEqual(self.ui.view["state_id"], "stopped")
        controller.activate("demo_next")
        self.assertEqual(self.ui.view["state_id"], "failed")
        self.assertIn("Demo: failed (3 of 3)", self.ui.view["rows"]["demo_info"]["label"])

    def test_demo_heartbeat_stays_fresh(self):
        controller, _ = self.make(["idle"])
        for _ in range(30):
            self.clock.advance(tray.TICK_SECONDS)
            controller.tick()
        self.assertEqual(self.ui.view["state_id"], "up_to_date")


class CheckTests(unittest.TestCase):
    def test_missing_dependencies_exit_78_with_a_hint(self):
        output = io.StringIO()
        with mock.patch.object(tray, "load_gi", side_effect=tray.MissingDependency("no indicator")), \
                mock.patch.object(tray, "read_os_release", return_value={"ID": "ubuntu"}), \
                contextlib.redirect_stdout(output):
            self.assertEqual(tray.main(["--check"]), tray.EXIT_MISSING_DEPENDENCIES)
        self.assertIn("MISSING: no indicator", output.getvalue())
        self.assertIn("sudo apt install", output.getvalue())

    def test_run_exits_78_without_dependencies(self):
        with mock.patch.object(tray, "load_gi", side_effect=tray.MissingDependency("no gi")), \
                mock.patch.object(tray, "read_os_release", return_value={}), \
                self.assertLogs("icloud-tray", "ERROR"):
            self.assertEqual(tray.run(mock.Mock(demo=None)), tray.EXIT_MISSING_DEPENDENCIES)

    def test_check_ok(self):
        output = io.StringIO()
        fake = mock.Mock(versions="PyGObject 3.48.2, GTK 3.24, AyatanaAppIndicator3 0.1")
        with mock.patch.object(tray, "load_gi", return_value=fake), contextlib.redirect_stdout(output):
            self.assertEqual(tray.main(["--check"]), 0)
        self.assertEqual(output.getvalue(), "OK (PyGObject 3.48.2, GTK 3.24, AyatanaAppIndicator3 0.1)\n")

    def test_list_demos(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(tray.main(["--list-demos"]), 0)
        self.assertEqual(output.getvalue().split(), list(tray_model.DEMO_SCENARIOS))


# -- GtkUI against a fake gi namespace ------------------------------------------------


class FakeWidget:
    log = None

    def __init__(self, label=None):
        self.label = label
        self.visible = None
        self.sensitive = True
        self.handlers = []

    def __getattr__(self, name):
        if name.startswith("set_"):
            def setter(value):
                FakeWidget.log.append((id(self), name, value))
                setattr(self, name[4:], value)
            return setter
        raise AttributeError(name)

    def connect(self, signal_name, handler):
        self.handlers.append(handler)

    def append(self, item):
        self.children.append(item)

    def show(self):
        pass


class FakeMenu(FakeWidget):
    def __init__(self):
        super().__init__()
        self.children = []


class FakeIndicator:
    def __init__(self, **properties):
        self.properties = properties
        self.calls = []

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name,) + args)


class FakeNamespace:
    def __init__(self):
        Gtk = mock.Mock()
        Gtk.Menu = FakeMenu
        Gtk.MenuItem = FakeWidget
        Gtk.SeparatorMenuItem = FakeWidget
        self.Gtk = Gtk
        AppIndicator = mock.Mock()
        AppIndicator.Indicator = FakeIndicator
        AppIndicator.IndicatorStatus.ACTIVE = "ACTIVE"
        AppIndicator.IndicatorStatus.ATTENTION = "ATTENTION"
        self.AppIndicator = AppIndicator


class GtkUITests(unittest.TestCase):
    def setUp(self):
        FakeWidget.log = []
        self.activated = []
        self.quit_codes = []
        self.ui = tray.GtkUI(FakeNamespace(), "icloud-linux-test", self.activated.append, self.quit_codes.append)
        now, mono = 1796998620.0, 100000.0
        self.views = {
            name: tray_model.build_view(*tray_model.demo_inputs(name, now, mono)[:3], now)
            for name in ("idle", "session-expired", "syncing")
        }

    def test_indicator_properties_and_middle_click(self):
        indicator = self.ui.indicator
        self.assertEqual(indicator.properties["id"], "icloud-linux-test")
        self.assertEqual(indicator.properties["category"], "ApplicationStatus")
        self.assertEqual(indicator.properties["title"], "iCloud Drive")
        self.assertIn(("set_menu", self.ui.menu), indicator.calls)
        self.assertIn(("set_secondary_activate_target", self.ui.items["open_folder"]), indicator.calls)
        self.assertEqual(len(self.ui.menu.children), len(tray_model.SLOTS))

    def test_icon_then_attention_icon_then_status(self):
        self.ui.indicator.calls = []
        self.ui.update(self.views["session-expired"])
        self.assertEqual(self.ui.indicator.calls, [
            ("set_icon_full", "dialog-warning-symbolic", "iCloud session expired"),
            ("set_attention_icon_full", "dialog-warning-symbolic", "iCloud session expired"),
            ("set_status", "ATTENTION"),
        ])
        self.ui.indicator.calls = []
        self.ui.update(self.views["session-expired"])
        self.assertEqual(self.ui.indicator.calls, [])
        self.ui.update(self.views["idle"])
        self.assertEqual(self.ui.indicator.calls[-1], ("set_status", "ACTIVE"))

    def test_updates_only_what_changed(self):
        self.ui.update(self.views["idle"])
        self.assertEqual(self.ui.items["headline"].label, "iCloud Drive is up to date")
        self.assertFalse(self.ui.items["headline"].sensitive)
        self.assertTrue(self.ui.items["restart"].visible)
        FakeWidget.log = []
        self.ui.update(self.views["idle"])
        self.assertEqual(FakeWidget.log, [])
        self.ui.update(self.views["session-expired"])
        changed = {name for _, name, _ in FakeWidget.log}
        self.assertLessEqual(changed, {"set_label", "set_visible", "set_sensitive"})
        self.assertFalse(self.ui.items["restart"].visible)
        self.assertEqual(self.ui.items["primary1"].label, "Reconnect (restarts iCloud Drive; usually fixes this)")

    def test_submenus_have_fixed_rows_updated_in_place(self):
        activity = self.ui.items["activity"]
        self.assertIsInstance(activity.submenu, FakeMenu)
        self.assertEqual(len(activity.submenu.children), tray_model.SUBMENU_ROWS["activity"])
        self.assertEqual(len(self.ui.items["problems"].submenu.children), tray_model.SUBMENU_ROWS["problems"])
        for child in activity.submenu.children:
            self.assertEqual((child.sensitive, child.visible, child.handlers), (False, False, []))
        syncing = self.views["syncing"]
        self.ui.update(syncing)
        self.assertTrue(activity.visible)
        self.assertEqual([child.label for child in activity.submenu.children if child.visible],
                         syncing["rows"]["activity"]["children"])
        FakeWidget.log = []
        self.ui.update(syncing)
        self.assertEqual(FakeWidget.log, [])
        fewer = copy.deepcopy(syncing)
        fewer["rows"]["activity"]["children"] = fewer["rows"]["activity"]["children"][:2]
        self.ui.update(fewer)
        hidden = activity.submenu.children[2:8]
        self.assertEqual(FakeWidget.log, [(id(child), "set_visible", False) for child in hidden])
        self.ui.update(self.views["session-expired"])
        self.assertFalse(activity.visible)
        self.assertFalse(self.ui.items["problems"].visible)

    def test_activation_names_the_slot(self):
        self.ui.items["primary1"].handlers[0](self.ui.items["primary1"])
        self.assertEqual(self.activated, ["primary1"])
        self.assertEqual(self.ui.items["headline"].handlers, [])
        self.ui.quit()
        self.assertEqual(self.quit_codes, [0])


if __name__ == "__main__":
    unittest.main()
