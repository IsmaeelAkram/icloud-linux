"""D-Bus tests for the menu bar icon, on a private bus.

Each test runs this file again as a helper under dbus-run-session, with a bus
configuration that can't start any service, a temporary HOME and
XDG_RUNTIME_DIR, stub system commands first on PATH and no display of the
caller's. The helper fakes the services tray.py talks to with Gio and prints
what it saw as one JSON line.

- SystemdTests: tray.SystemdClient reads icloud.service's properties from a
  fake systemd manager and sends it KillUnit, RestartUnit, StartUnit and StopUnit; the
  folder opens through a fake FileManager1, or 'gio open' without one.
  Needs /usr/bin/python3 with PyGObject and dbus-run-session.
- NotificationsTests: tray.Notifier talks to a fake notification server
  (capabilities, Notify with replaces_id, CloseNotification, buttons with
  activation tokens, no server at all), and 'tray.py --demo NAME' sends
  its notification and runs a button's demo action, or sends none with
  --no-notifications. Needs the same as SystemdTests.
- StatusNotifierTests: 'tray.py --demo' registers with a fake
  org.kde.StatusNotifierWatcher; the test checks IconName, AttentionIconName,
  Status and the dbusmenu GetLayout labels, that a click on a demo menu does
  nothing, and that a second instance replaces the first. Also needs xvfb-run
  and the AyatanaAppIndicator3 (or AppIndicator3) typelib.

Run it by hand with:
  /usr/bin/python3 -m unittest test_tray_dbus -v
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SYSTEM_PYTHON = "/usr/bin/python3"
RESULT_PREFIX = "RESULT "

BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:dir={dir}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""

LOGGING_STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$FAKE_EVENTS"
exit 0
"""
STUBS = ("systemctl", "busctl", "loginctl", "journalctl", "fusermount", "gnome-extensions", "systemd-run",
         "gio", "xdg-terminal-exec", "x-terminal-emulator", "gnome-terminal")


def _system_python_has(*modules):
    if not os.access(SYSTEM_PYTHON, os.X_OK):
        return False
    code = (
        "import gi, sys\n"
        "gi.require_version('Gio', '2.0')\n"
        "from gi.repository import Gio\n"
        "need = sys.argv[1:]\n"
        "if 'Gtk' in need:\n"
        "    gi.require_version('Gtk', '3.0')\n"
        "    from gi.repository import Gtk\n"
        "if 'indicator' in need:\n"
        "    for name in ('AyatanaAppIndicator3', 'AppIndicator3'):\n"
        "        try:\n"
        "            gi.require_version(name, '0.1')\n"
        "            break\n"
        "        except ValueError:\n"
        "            pass\n"
        "    else:\n"
        "        sys.exit(1)\n"
    )
    try:
        result = subprocess.run(
            [SYSTEM_PYTHON, "-sE", "-c", code] + list(modules), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
            env={"PATH": "/usr/bin:/bin", "HOME": tempfile.gettempdir()},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _skip_reason(display):
    if not shutil.which("dbus-run-session"):
        return "dbus-run-session is missing"
    if not _system_python_has():
        return "%s can't import PyGObject (sudo apt install python3-gi)" % SYSTEM_PYTHON
    if display:
        if not shutil.which("xvfb-run"):
            return "xvfb-run is missing (sudo apt install xvfb)"
        if not _system_python_has("Gtk", "indicator"):
            return "the AyatanaAppIndicator3 typelib is missing (sudo apt install gir1.2-ayatanaappindicator3-0.1)"
    return None


class HelperTestCase(unittest.TestCase):
    display = False

    def setUp(self):
        reason = _skip_reason(self.display)
        if reason:
            self.skipTest(reason)
        self.root = tempfile.mkdtemp(prefix="icloud-tray-dbus-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = os.path.join(self.root, "home")
        self.runtime = os.path.join(self.root, "runtime")
        self.stubs = os.path.join(self.root, "stubs")
        self.bus_dir = os.path.join(self.root, "bus")
        for path in (self.home, self.runtime, self.stubs, self.bus_dir):
            os.makedirs(path, mode=0o700)
        for name in STUBS:
            path = os.path.join(self.stubs, name)
            with open(path, "w") as handle:
                handle.write(LOGGING_STUB)
            os.chmod(path, 0o755)
        self.bus_config = os.path.join(self.root, "bus.conf")
        with open(self.bus_config, "w") as handle:
            handle.write(BUS_CONFIG.format(dir=self.bus_dir))
        self.events = os.path.join(self.root, "events.log")

    def run_helper(self, mode, *args):
        env = {
            "HOME": self.home,
            "XDG_RUNTIME_DIR": self.runtime,
            "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
            "XDG_CACHE_HOME": os.path.join(self.home, ".cache"),
            "XDG_DATA_HOME": os.path.join(self.home, ".local", "share"),
            "PATH": self.stubs + os.pathsep + "/usr/bin:/bin",
            # Replaced by dbus-run-session; never the caller's bus.
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
            "NO_AT_BRIDGE": "1",
            "GSETTINGS_BACKEND": "memory",
            "LC_ALL": "C.UTF-8",
            "FAKE_EVENTS": self.events,
        }
        command = ["dbus-run-session", "--config-file=" + self.bus_config, "--"]
        if self.display:
            command += ["xvfb-run", "-a"]
        command += [SYSTEM_PYTHON, "-sE", os.path.join(HERE, "test_tray_dbus.py"), "--helper", mode] + list(args)
        result = subprocess.run(
            command, env=env, cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, universal_newlines=True, timeout=180,
        )
        lines = [line for line in result.stdout.splitlines() if line.startswith(RESULT_PREFIX)]
        self.assertTrue(lines, "helper printed no result (exit %d):\n%s" % (result.returncode, result.stdout))
        return json.loads(lines[-1][len(RESULT_PREFIX):]), result.stdout

    def stub_events(self):
        if not os.path.exists(self.events):
            return []
        with open(self.events) as handle:
            return handle.read().splitlines()


class SystemdTests(HelperTestCase):
    def test_unit_properties_and_actions(self):
        result, output = self.run_helper("systemd")
        self.assertEqual(result.get("error"), None, output)
        self.assertEqual(result["unit"], {
            "LoadState": "loaded", "ActiveState": "active", "SubState": "running", "Result": "success",
            "MainPID": 4242, "NRestarts": 3, "ExecMainStatus": 0, "ActiveEnterTimestampMonotonic": 123456789,
        })
        # Two refreshes at once give one answer; the unit is looked up once.
        self.assertEqual(result["refresh_answers"], 2)
        self.assertEqual(result["calls"], [
            ["LoadUnit", ["icloud.service"]],
            ["KillUnit", ["icloud.service", "main", int(signal.SIGUSR1)]],
            ["RestartUnit", ["icloud.service", "replace"]],
            ["StartUnit", ["icloud.service", "replace"]],
            ["StopUnit", ["icloud.service", "replace"]],
            ["StopUnit", ["missing.service", "replace"]],
        ])
        self.assertEqual(result["missing_unit"], None)
        self.assertEqual(result["stops"], [True, False])
        self.assertEqual(result["owners"], {"org.freedesktop.systemd1": True, "org.kde.StatusNotifierWatcher": False})

    def test_open_folder(self):
        result, output = self.run_helper("open-folder")
        self.assertEqual(result.get("error"), None, output)
        self.assertEqual(result["show_folders"], [[["file:///home/user/My%20Drive%20100%25"], ""]])
        # Without a file manager on the bus: gio open, in a scope of its own.
        self.assertEqual(result["spawned"], [[
            "systemd-run", "--user", "--scope", "--collect", "--quiet", "--",
            "gio", "open", "file:///home/user/My%20Drive%20100%25",
        ]])


class LifecycleTests(HelperTestCase):
    """tray.run() with a fake GTK and indicator: no display needed."""

    def test_single_instance_replacement_and_signals(self):
        result, output = self.run_helper("lifecycle")
        self.assertEqual(result.get("error"), None, output)
        self.assertIn("FAKE icon dialog-warning-symbolic iCloud Drive: Apple's iCloud terms changed ATTENTION",
                      result["first"])
        # The second demo took the name over; the first exited 0.
        self.assertEqual(result["first_exit"], 0, output)
        self.assertTrue(any("Another status icon took over" in line for line in result["first"]), output)
        self.assertIn("FAKE icon weather-overcast-symbolic iCloud Drive: iCloud Drive is up to date ACTIVE",
                      result["second"])
        self.assertEqual(result["second_exit"], 0, output)
        # The real mode, with no systemd and no status file on the bus: neutral, still running.
        self.assertIn("FAKE icon weather-overcast-symbolic iCloud Drive: iCloud Drive status unavailable ACTIVE",
                      result["real"])
        self.assertEqual(result["real_exit"], 0, output)
        self.assertTrue(any("panel shows the icon" in line for line in result["real"]), output)
        self.assertEqual(self.stub_events(), [])


class NotificationsTests(HelperTestCase):
    def test_notify_replace_buttons_and_close(self):
        result, output = self.run_helper("notifications", "actions,body,body-markup,persistence")
        self.assertEqual(result.get("error"), None, output)
        self.assertEqual(result["capabilities"], ["actions", "body", "body-markup", "persistence"])
        calls = result["calls"]
        self.assertEqual(calls[0][0], "GetCapabilities")
        notify = calls[1]
        self.assertEqual(notify[0], "Notify")
        self.assertEqual(notify[1], [
            "iCloud Drive", 0, "dialog-warning-symbolic", "Apple updated the iCloud terms",
            "Accept &amp; keep &lt;syncing&gt;.", ["accept_terms", "Review and Accept\u2026"], {"urgency": 1}, -1,
        ])
        # The replacement reuses the id; closing and withdrawing at exit use it too.
        self.assertEqual([call[0] for call in calls[2:]], ["Notify", "CloseNotification", "Notify",
                                                           "CloseNotification"])
        self.assertEqual(calls[2][1][1], 100)
        self.assertEqual(calls[3][1], [100])
        self.assertEqual(calls[5][1], [101])
        # Only its own notification's button ran, with the token sent just before.
        self.assertEqual(result["actions"], [["accept_terms", "token-1"]])

    def test_without_buttons_the_body_names_the_menu_items(self):
        result, output = self.run_helper("notifications", "body")
        self.assertEqual(result.get("error"), None, output)
        notify = result["calls"][1]
        self.assertEqual(notify[1][4], "Accept & keep <syncing>. In the iCloud Drive menu, choose "
                                       "Review and Accept\u2026.")
        self.assertEqual(notify[1][5], [])

    def test_without_a_notification_server(self):
        result, output = self.run_helper("notifications", "none")
        self.assertEqual(result.get("error"), None, output)
        self.assertEqual(result["calls"], [])
        self.assertTrue(result["logged"], output)
        self.assertIsNone(result["capabilities"])

    def test_demo_notification_and_its_button(self):
        result, output = self.run_helper("demo-notification")
        self.assertEqual(result.get("error"), None, output)
        title, body, buttons = result["notify"]
        self.assertEqual(title, "iCloud session expired")
        self.assertTrue(body.endswith("(Demo: its buttons only log what they would do.)"), body)
        self.assertEqual(buttons, ["reconnect", "Reconnect", "sign_in", "Sign In Again\u2026"])
        self.assertTrue(result["clicked_logged"], output)
        self.assertTrue(result["withdrawn_at_exit"], output)
        self.assertEqual(result["exit"], 0, output)
        # With --no-notifications nothing reaches the server.
        self.assertEqual(result["quiet_notifies"], 0, output)
        self.assertTrue(result["quiet_logged"], output)
        self.assertEqual(result["quiet_exit"], 0, output)
        self.assertEqual(self.stub_events(), [])


class StatusNotifierTests(HelperTestCase):
    display = True

    def expected_labels(self, name):
        import tray_model
        now, now_mono = time.time(), time.monotonic()
        state, snapshot, unit, context = tray_model.demo_inputs(name, now, now_mono)
        context["demo"] = {"name": name, "index": 0, "total": 1}
        return tray_model.visible_labels(tray_model.build_view(state, snapshot, unit, now, context))

    def test_registration_icon_status_and_menu(self):
        result, output = self.run_helper("sni")
        self.assertEqual(result.get("error"), None, output)
        first, second = result["first"], result["second"]
        # terms-changed: an attention state.
        self.assertEqual(first["IconName"], "dialog-warning-symbolic", output)
        self.assertEqual(first["AttentionIconName"], first["IconName"])
        self.assertEqual(first["Status"], "NeedsAttention")
        self.assertEqual(first["Title"], "iCloud Drive")
        self.assertEqual(first["Id"], "icloud-linux-demo")
        self.assertEqual(first["labels"], self.expected_labels("terms-changed"))
        # The demo click only logged.
        self.assertTrue(result["clicked_logged"], output)
        self.assertEqual(self.stub_events(), [])
        # A second instance replaced the first, which exited 0.
        self.assertEqual(result["first_exit"], 0, output)
        self.assertEqual(second["IconName"], "weather-overcast-symbolic")
        self.assertEqual(second["AttentionIconName"], second["IconName"])
        self.assertEqual(second["Status"], "Active")
        self.assertEqual(second["labels"], self.expected_labels("idle"))
        self.assertEqual(result["second_exit"], 0, output)


# -- Helpers (run under dbus-run-session with the system Python) ------------------------


def _helper_systemd():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    import tray

    ns = _namespace(Gio, GLib)
    server = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    calls = []
    unit_path = "/org/freedesktop/systemd1/unit/icloud_2eservice"
    properties = {
        "org.freedesktop.systemd1.Unit": {
            "LoadState": GLib.Variant("s", "loaded"), "ActiveState": GLib.Variant("s", "active"),
            "SubState": GLib.Variant("s", "running"),
            "ActiveEnterTimestampMonotonic": GLib.Variant("t", 123456789),
            "Description": GLib.Variant("s", "ignored"),
        },
        "org.freedesktop.systemd1.Service": {
            "Result": GLib.Variant("s", "success"), "MainPID": GLib.Variant("u", 4242),
            "NRestarts": GLib.Variant("u", 3), "ExecMainStatus": GLib.Variant("i", 0),
        },
    }
    xml = "<node>%s</node>" % "".join(
        "<interface name='%s'>%s</interface>" % (
            iface, "".join("<property name='%s' type='%s' access='read'/>" % (name, value.get_type_string())
                           for name, value in props.items()))
        for iface, props in properties.items()
    )
    manager_xml = """<node><interface name="org.freedesktop.systemd1.Manager">
      <method name="LoadUnit"><arg type="s" direction="in"/><arg type="o" direction="out"/></method>
      <method name="KillUnit"><arg type="s" direction="in"/><arg type="s" direction="in"/>
        <arg type="i" direction="in"/></method>
      <method name="RestartUnit"><arg type="s" direction="in"/><arg type="s" direction="in"/>
        <arg type="o" direction="out"/></method>
      <method name="StopUnit"><arg type="s" direction="in"/><arg type="s" direction="in"/>
        <arg type="o" direction="out"/></method>
      <method name="StartUnit"><arg type="s" direction="in"/><arg type="s" direction="in"/>
        <arg type="o" direction="out"/></method>
    </interface></node>"""

    def on_manager(connection, sender, path, iface, method, params, invocation):
        args = list(params.unpack())
        calls.append([method, args])
        if method in ("LoadUnit", "StopUnit"):
            if args[0] != "icloud.service":
                invocation.return_dbus_error("org.freedesktop.systemd1.NoSuchUnit", "no such unit")
                return
            path = unit_path if method == "LoadUnit" else "/org/freedesktop/systemd1/job/2"
            invocation.return_value(GLib.Variant("(o)", (path,)))
        elif method == "KillUnit":
            invocation.return_value(None)
        else:
            invocation.return_value(GLib.Variant("(o)", ("/org/freedesktop/systemd1/job/1",)))

    def on_property(connection, sender, path, iface, name):
        return properties[iface][name]

    server.register_object("/org/freedesktop/systemd1", Gio.DBusNodeInfo.new_for_xml(manager_xml).interfaces[0],
                           on_manager, None, None)
    for info in Gio.DBusNodeInfo.new_for_xml(xml).interfaces:
        server.register_object(unit_path, info, None, on_property, None)
    _request_name(server, GLib, "org.freedesktop.systemd1")

    client_bus = _client_connection(Gio)
    loop = GLib.MainLoop()
    result = {"refresh_answers": 0, "stops": []}
    client = tray.SystemdClient(ns, client_bus)

    def step(name, function):
        def run():
            function()
            return GLib.SOURCE_REMOVE
        GLib.idle_add(run)

    def first_answer(unit):
        result["refresh_answers"] += 1
        result["unit"] = unit
        # Again, with the unit path known: no second LoadUnit.
        client.refresh(second_answer)

    def second_answer(unit):
        result["refresh_answers"] += 1
        client.kill_main(signal.SIGUSR1)
        client.unit_job("RestartUnit")
        client.unit_job("StartUnit")
        client.unit_job("StopUnit", lambda accepted: result["stops"].append(accepted))
        missing = tray.SystemdClient(ns, client_bus, unit_name="missing.service")
        missing.unit_job("StopUnit", lambda accepted: result["stops"].append(accepted))
        missing.refresh(missing_answer)

    def missing_answer(unit):
        result["missing_unit"] = unit
        GLib.timeout_add(300, loop.quit)

    client.refresh(first_answer)
    client.refresh(first_answer)  # ignored while the first is pending
    GLib.timeout_add_seconds(20, loop.quit)
    loop.run()
    result["calls"] = [call for call in calls if call[0] != "LoadUnit" or call[1] == ["icloud.service"]]
    result["owners"] = {name: tray._name_has_owner(ns, client_bus, name)
                        for name in ("org.freedesktop.systemd1", "org.kde.StatusNotifierWatcher")}
    return result


def _helper_open_folder():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    import tray

    ns = _namespace(Gio, GLib)
    server = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    client_bus = _client_connection(Gio)
    loop = GLib.MainLoop()
    result = {"show_folders": [], "spawned": []}
    path = "/home/user/My Drive 100%"

    # No file manager yet: falls back to gio open.
    launcher = tray.GioLauncher(ns, client_bus)
    launcher.spawn = result["spawned"].append
    launcher.open_uri(path)

    def with_file_manager():
        xml = """<node><interface name="org.freedesktop.FileManager1">
          <method name="ShowFolders"><arg type="as" direction="in"/><arg type="s" direction="in"/></method>
        </interface></node>"""

        def on_call(connection, sender, object_path, iface, method, params, invocation):
            result["show_folders"].append(list(params.unpack()))
            invocation.return_value(None)
            GLib.timeout_add(300, loop.quit)

        server.register_object("/org/freedesktop/FileManager1", Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0],
                               on_call, None, None)
        _request_name(server, GLib, "org.freedesktop.FileManager1")
        launcher.open_uri(path)
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(500, with_file_manager)
    GLib.timeout_add_seconds(20, loop.quit)
    loop.run()
    return result


def _helper_sni():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    import tray_model

    server = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    registered = []
    xml = """<node><interface name="org.kde.StatusNotifierWatcher">
      <method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
      <method name="RegisterStatusNotifierHost"><arg type="s" direction="in"/></method>
      <property name="RegisteredStatusNotifierItems" type="as" access="read"/>
      <property name="IsStatusNotifierHostRegistered" type="b" access="read"/>
      <property name="ProtocolVersion" type="i" access="read"/>
      <signal name="StatusNotifierItemRegistered"><arg type="s"/></signal>
      <signal name="StatusNotifierItemUnregistered"><arg type="s"/></signal>
      <signal name="StatusNotifierHostRegistered"/>
    </interface></node>"""

    def on_call(connection, sender, path, iface, method, params, invocation):
        if method == "RegisterStatusNotifierItem":
            service = params.unpack()[0]
            if service.startswith("/"):
                registered.append((sender, service))
            else:
                registered.append((service, "/StatusNotifierItem"))
        invocation.return_value(None)

    def on_property(connection, sender, path, iface, name):
        if name == "RegisteredStatusNotifierItems":
            return GLib.Variant("as", [s + p for s, p in registered])
        if name == "IsStatusNotifierHostRegistered":
            return GLib.Variant("b", True)
        return GLib.Variant("i", 0)

    server.register_object("/StatusNotifierWatcher", Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0],
                           on_call, on_property, None)
    _request_name(server, GLib, "org.kde.StatusNotifierWatcher")
    client = _client_connection(Gio)
    context = GLib.MainContext.default()

    def wait_for(predicate, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            context.iteration(False)
            time.sleep(0.02)
        return predicate()

    def start(name):
        process = subprocess.Popen(
            [sys.executable, "-sEu", os.path.join(HERE, "tray.py"), "--demo", name],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True,
        )
        lines = []
        reader = threading.Thread(target=lambda: lines.extend(process.stderr), daemon=True)
        reader.start()
        return process, lines

    def item(index):
        service, path = registered[index]
        props = client.call_sync(service, path, "org.freedesktop.DBus.Properties", "GetAll",
                                 GLib.Variant("(s)", ("org.kde.StatusNotifierItem",)), None,
                                 Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
        info = {key: props.get(key) for key in ("IconName", "AttentionIconName", "Status", "Title", "Id")}
        layout = client.call_sync(service, props["Menu"], "com.canonical.dbusmenu", "GetLayout",
                                  GLib.Variant("(iias)", (0, -1, [])), None, Gio.DBusCallFlags.NONE, 5000,
                                  None).unpack()[1]
        labels, ids = [], {}
        for child in layout[2]:
            child_id, child_props = child[0], child[1]
            if child_props.get("visible", True) is False:
                continue
            if child_props.get("type") == "separator":
                labels.append("--")
            elif child_props.get("children-display") == "submenu":
                # Written the way tray_model.visible_labels() writes a submenu.
                labels.append(child_props.get("label", "") + tray_model.SUBMENU_MARK)
                labels.extend("    " + row[1].get("label", "") for row in child[2]
                              if row[1].get("visible", True) is not False)
            else:
                labels.append(child_props.get("label", ""))
                ids[child_props.get("label", "")] = child_id
        info["labels"] = labels
        return info, service, props["Menu"], ids

    result = {}
    first, first_lines = start("terms-changed")
    try:
        if not wait_for(lambda: len(registered) >= 1, 60):
            return {"error": "no registration", "stderr": first_lines}
        wait_for(lambda: False, 1.5)  # let the first update arrive
        result["first"], service, menu, ids = item(0)
        client.call_sync(service, menu, "com.canonical.dbusmenu", "Event",
                         GLib.Variant("(isvu)", (ids.get("View Log\u2026", 0), "clicked", GLib.Variant("i", 0), 0)),
                         None, Gio.DBusCallFlags.NONE, 5000, None)
        result["clicked_logged"] = wait_for(
            lambda: any("Demo: would open a terminal running ./icloudctl logs" in line for line in first_lines), 10)
        second, second_lines = start("idle")
        try:
            wait_for(lambda: first.poll() is not None and len(registered) >= 2, 60)
            result["first_exit"] = first.poll()
            if len(registered) < 2:
                return dict(result, error="second instance didn't register", stderr=second_lines)
            wait_for(lambda: False, 1.5)
            result["second"] = item(1)[0]
            second.send_signal(signal.SIGTERM)
            result["second_exit"] = second.wait(timeout=20)
        finally:
            if second.poll() is None:
                second.kill()
                second.wait()
        result["stderr"] = first_lines + second_lines
    finally:
        if first.poll() is None:
            first.kill()
            first.wait()
    return result


NOTIFICATIONS_XML = """<node><interface name="org.freedesktop.Notifications">
  <method name="GetCapabilities"><arg type="as" direction="out"/></method>
  <method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
    <arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="as" direction="in"/>
    <arg type="a{sv}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/></method>
  <method name="CloseNotification"><arg type="u" direction="in"/></method>
  <method name="GetServerInformation"><arg type="s" direction="out"/><arg type="s" direction="out"/>
    <arg type="s" direction="out"/><arg type="s" direction="out"/></method>
  <signal name="NotificationClosed"><arg type="u"/><arg type="u"/></signal>
  <signal name="ActionInvoked"><arg type="u"/><arg type="s"/></signal>
  <signal name="ActivationToken"><arg type="u"/><arg type="s"/></signal>
</interface></node>"""


class _FakeNotificationServer:
    """org.freedesktop.Notifications on the private bus; records every call."""

    def __init__(self, Gio, GLib, capabilities):
        self.GLib = GLib
        self.capabilities = capabilities
        self.calls = []
        self.next_id = 100
        self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.connection.register_object(
            "/org/freedesktop/Notifications", Gio.DBusNodeInfo.new_for_xml(NOTIFICATIONS_XML).interfaces[0],
            self._on_call, None, None,
        )
        _request_name(self.connection, GLib, "org.freedesktop.Notifications")

    def _on_call(self, connection, sender, path, interface, method, params, invocation):
        GLib = self.GLib
        args = list(params.unpack())
        self.calls.append([method, args])
        if method == "GetCapabilities":
            invocation.return_value(GLib.Variant("(as)", (self.capabilities,)))
        elif method == "Notify":
            notification_id = args[1]
            if not notification_id:
                notification_id = self.next_id
                self.next_id += 1
            invocation.return_value(GLib.Variant("(u)", (notification_id,)))
        elif method == "CloseNotification":
            invocation.return_value(None)
            self.emit("NotificationClosed", "(uu)", (args[0], 3))
        else:
            invocation.return_value(GLib.Variant("(ssss)", ("fake", "test", "1", "1.2")))

    def emit(self, member, signature, values):
        self.connection.emit_signal(None, "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                                    member, self.GLib.Variant(signature, values))

    def notifies(self):
        return [args for method, args in self.calls if method == "Notify"]


def _pump(GLib, predicate, seconds=20):
    """Run the main context until *predicate()* is true or *seconds* pass; return predicate()."""
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _helper_notifications(capabilities):
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    import logging
    import tray

    logged = []

    class Collect(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())

    logging.getLogger("icloud-tray").addHandler(Collect())
    server = None
    if capabilities != "none":
        server = _FakeNotificationServer(Gio, GLib, capabilities.split(","))
    ns = _namespace(Gio, GLib)
    actions = []
    notifier = tray.Notifier(ns, _client_connection(Gio), lambda action, token: actions.append([action, token]))
    notifier.start()
    slot = notifier.slots["sign_in"]
    command = {"op": "notify", "category": "sign_in", "kind": "terms_required",
               "title": "Apple updated the iCloud terms", "body": "Accept & keep <syncing>.",
               "icon": "dialog-warning-symbolic", "actions": [("accept_terms", "Review and Accept\u2026")]}
    result = {"logged": False}
    if server is None:
        notifier.show(command)
        _pump(GLib, lambda: not slot["busy"])
        result.update(calls=[], logged=any("Couldn't show a notification" in line for line in logged),
                      capabilities=notifier.capabilities)
        return result
    if not _pump(GLib, lambda: notifier.capabilities is not None):
        return {"error": "no capabilities"}
    notifier.show(command)
    if not _pump(GLib, lambda: slot["id"] and not slot["busy"]):
        return {"error": "no Notify reply", "calls": server.calls}
    first = slot["id"]
    # Another program's notification, a program that isn't the server, then
    # this one's token and button.
    server.emit("ActionInvoked", "(us)", (first + 50, "accept_terms"))
    impostor = _client_connection(Gio)
    impostor.emit_signal(None, "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                         "ActivationToken", GLib.Variant("(us)", (first, "impostor-token")))
    impostor.emit_signal(None, "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                         "ActionInvoked", GLib.Variant("(us)", (first, "accept_terms")))
    impostor.flush_sync(None)
    server.emit("ActivationToken", "(us)", (first, "token-1"))
    server.emit("ActionInvoked", "(us)", (first, "accept_terms"))
    _pump(GLib, lambda: actions)
    notifier.show(dict(command, title="Apple updated the iCloud terms again"))
    _pump(GLib, lambda: len(server.notifies()) == 2 and not slot["busy"])
    notifier.close("sign_in")
    _pump(GLib, lambda: server.calls[-1][0] == "CloseNotification")
    notifier.show(command)
    _pump(GLib, lambda: len(server.notifies()) == 3 and slot["id"] and not slot["busy"])
    notifier.withdraw_all()
    _pump(GLib, lambda: server.calls[-1][0] == "CloseNotification")
    result.update(calls=server.calls, actions=actions, capabilities=sorted(notifier.capabilities))
    return result


def _helper_demo_notification():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    server = _FakeNotificationServer(Gio, GLib, ["actions", "body"])

    def start(*args):
        process = subprocess.Popen(
            [sys.executable, "-sEu", os.path.abspath(__file__), "--helper", "fake-tray"] + list(args),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True,
        )
        lines = []
        threading.Thread(target=lambda: lines.extend(line.rstrip("\n") for line in process.stderr),
                         daemon=True).start()
        return process, lines

    def has(lines, text):
        return any(text in line for line in lines)

    result = {}
    processes = []
    try:
        tray_process, lines = start("--demo", "session-expired")
        processes.append(tray_process)
        if not _pump(GLib, lambda: server.notifies(), 30):
            return {"error": "no notification", "lines": lines}
        notify = server.notifies()[0]
        result["notify"] = [notify[3], notify[4], notify[5]]
        server.emit("ActivationToken", "(us)", (100, "token-9"))
        server.emit("ActionInvoked", "(us)", (100, "sign_in"))
        result["clicked_logged"] = _pump(GLib, lambda: has(
            lines, "Demo: would open a terminal running ./icloudctl reauth (with an activation token)"))
        tray_process.send_signal(signal.SIGTERM)
        _pump(GLib, lambda: tray_process.poll() is not None)
        result["exit"] = tray_process.poll()
        result["withdrawn_at_exit"] = ["CloseNotification", [100]] in server.calls
        before = len(server.notifies())
        quiet, quiet_lines = start("--demo", "session-expired", "--no-notifications")
        processes.append(quiet)
        _pump(GLib, lambda: has(quiet_lines, "FAKE icon"), 30)
        quiet.send_signal(signal.SIGTERM)
        _pump(GLib, lambda: quiet.poll() is not None)
        result["quiet_exit"] = quiet.poll()
        # A Notify it sent would have been queued before it exited (and the
        # log check below doesn't depend on timing at all).
        _pump(GLib, lambda: True, 0)
        result["quiet_notifies"] = len(server.notifies()) - before
        result["quiet_logged"] = has(quiet_lines, "Notifications are off (--no-notifications)") and not has(
            quiet_lines, "Notification: ")
        result["lines"] = lines + quiet_lines
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
    return result


def _helper_lifecycle():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import GLib  # noqa: F401 (checks gi works)

    def start(*args):
        process = subprocess.Popen(
            [sys.executable, "-sEu", os.path.abspath(__file__), "--helper", "fake-tray"] + list(args),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True,
        )
        lines = []
        threading.Thread(target=lambda: lines.extend(line.rstrip("\n") for line in process.stderr),
                         daemon=True).start()
        return process, lines

    def wait_for(predicate, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not predicate():
            time.sleep(0.05)
        return predicate()

    def has(lines, text):
        return any(text in line for line in lines)

    result = {}
    processes = []
    try:
        first, first_lines = start("--demo", "terms-changed")
        processes.append(first)
        if not wait_for(lambda: has(first_lines, "FAKE icon"), 30):
            return {"error": "first instance showed no icon", "first": first_lines}
        second, second_lines = start("--demo", "idle")
        processes.append(second)
        wait_for(lambda: first.poll() is not None and has(second_lines, "FAKE icon"), 30)
        result["first_exit"] = first.poll()
        second.send_signal(signal.SIGTERM)
        result["second_exit"] = second.wait(timeout=20)
        real, real_lines = start()
        processes.append(real)
        wait_for(lambda: has(real_lines, "FAKE icon"), 30)
        real.send_signal(signal.SIGINT)
        result["real_exit"] = real.wait(timeout=20)
        time.sleep(0.2)
        result.update(first=first_lines, second=second_lines, real=real_lines)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
    return result


def _fake_tray(argv):
    """Run tray.main() with real GLib and Gio but a fake GTK and indicator."""
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    from unittest import mock
    import tray

    def say(*words):
        print("FAKE " + " ".join(str(word) for word in words), file=sys.stderr, flush=True)

    class Widget:
        def __init__(self, label=""):
            pass

        def __getattr__(self, name):
            return lambda *args: None

    class Indicator:
        def __init__(self, **properties):
            self.properties = properties
            self.icon = None

        def set_icon_full(self, name, description):
            self.icon = (name, description)

        def set_status(self, status):
            say("icon", self.icon[0], "%s: %s" % (self.properties.get("title"), self.icon[1]), status)

        def __getattr__(self, name):
            return lambda *args: None

    ns = _namespace(Gio, GLib)
    ns.Gtk = mock.Mock()
    ns.Gtk.init_check.return_value = (True, [])
    ns.Gtk.Menu = ns.Gtk.MenuItem = ns.Gtk.SeparatorMenuItem = Widget
    ns.AppIndicator = mock.Mock()
    ns.AppIndicator.Indicator = Indicator
    ns.AppIndicator.IndicatorStatus.ACTIVE = "ACTIVE"
    ns.AppIndicator.IndicatorStatus.ATTENTION = "ATTENTION"
    ns.versions = "fake"
    with mock.patch.object(tray, "load_gi", return_value=ns):
        return tray.main(argv)


def _namespace(Gio, GLib):
    class Namespace:
        pass

    ns = Namespace()
    ns.Gio, ns.GLib = Gio, GLib
    return ns


def _client_connection(Gio):
    return Gio.DBusConnection.new_for_address_sync(
        os.environ["DBUS_SESSION_BUS_ADDRESS"],
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None,
    )


def _request_name(connection, GLib, name):
    reply = connection.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
        GLib.Variant("(su)", (name, 4)), None, 0, 5000, None,
    ).unpack()[0]
    if reply != 1:
        raise RuntimeError("couldn't own %s (%d)" % (name, reply))


def _helper_main(argv):
    sys.path.insert(0, HERE)
    if argv[0] == "fake-tray":
        return _fake_tray(argv[1:])
    helpers = {"systemd": _helper_systemd, "open-folder": _helper_open_folder, "sni": _helper_sni,
               "lifecycle": _helper_lifecycle, "notifications": _helper_notifications,
               "demo-notification": _helper_demo_notification}
    # The helper must only ever see the private bus and display it was given.
    for name in ("INVOCATION_ID", "WAYLAND_DISPLAY"):
        os.environ.pop(name, None)
    if argv[0] != "sni":
        os.environ.pop("DISPLAY", None)
    try:
        result = helpers[argv[0]](*argv[1:])
    except Exception as exc:
        import traceback
        traceback.print_exc()
        result = {"error": "%s: %s" % (type(exc).__name__, exc)}
    print(RESULT_PREFIX + json.dumps(result, default=repr), flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--helper":
        sys.exit(_helper_main(sys.argv[2:]))
    unittest.main()
