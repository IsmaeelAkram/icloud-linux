"""Tests for './icloudctl tray ...': the unit and autostart files, when the
icon is started, and the status checks.

Runs a copy of icloudctl in a fake checkout whose path has a space and a %,
with a temporary HOME and stub systemctl, busctl, loginctl, journalctl and
gnome-extensions first on PATH. ICLOUD_TRAY_PYTHON points at a stub too, so
tray.py never runs. Every stub appends its command line to $FAKE_EVENTS.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

SYSTEMCTL_STUB = r"""#!/bin/sh
echo "systemctl $*" >> "$FAKE_EVENTS"
for arg in "$@"; do
  case "$arg" in
    show-environment) cat "$FAKE_MANAGER_ENV" 2>/dev/null; exit 0 ;;
    is-active)
      state=$(cat "$FAKE_TRAY_STATE" 2>/dev/null || echo inactive)
      echo "$state"
      [ "$state" = active ] && exit 0
      exit 3 ;;
    show) exit 1 ;;
    status) echo "fake systemctl status"; exit 3 ;;
    restart|start) echo active > "$FAKE_TRAY_STATE"; exit 0 ;;
    stop) echo inactive > "$FAKE_TRAY_STATE"; exit 0 ;;
  esac
done
exit 0
"""

# Answers NameHasOwner for the names listed in $FAKE_BUS_NAMES.
BUSCTL_STUB = r"""#!/bin/sh
echo "busctl $*" >> "$FAKE_EVENTS"
for last in "$@"; do :; done
case " ${FAKE_BUS_NAMES:-} " in
  *" $last "*) echo "b true" ;;
  *) echo "b false" ;;
esac
"""

LOGINCTL_STUB = r"""#!/bin/sh
echo "loginctl $*" >> "$FAKE_EVENTS"
[ -f "$FAKE_LOGINCTL" ] || exit 1
cat "$FAKE_LOGINCTL"
"""

# 'gnome-extensions info UUID' succeeds only for $FAKE_EXTENSION.
GNOME_EXTENSIONS_STUB = r"""#!/bin/sh
echo "gnome-extensions $*" >> "$FAKE_EVENTS"
if [ "$1" = info ] && [ "$2" = "${FAKE_EXTENSION:-}" ]; then
  echo "$2"
  echo "  State: ${FAKE_EXTENSION_STATE:-INACTIVE}"
  exit 0
fi
exit 2
"""

LOGGING_STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$FAKE_EVENTS"
exit 0
"""

# Stands in for /usr/bin/python3 running tray.py.
TRAY_PYTHON_STUB = r"""#!/bin/sh
echo "tray-python $*" >> "$FAKE_EVENTS"
case " $* " in
  *" --check "*)
    if [ -n "${FAKE_CHECK_FAIL:-}" ]; then
      echo "MISSING: neither AyatanaAppIndicator3 0.1 nor AppIndicator3 0.1 is available"
      echo "Install with: sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1"
      exit 78
    fi
    echo "OK (PyGObject 3.48.2, GTK 3.24, AyatanaAppIndicator3 0.1)"
    exit 0 ;;
esac
exit "${FAKE_TRAY_EXIT:-0}"
"""

UNIT_TEMPLATE = """[Unit]
Description=iCloud Drive status icon
PartOf=graphical-session.target
After=graphical-session.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
ExecStart={exec_start}
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=78
"""

AUTOSTART = """[Desktop Entry]
Type=Application
Name=iCloud Drive status icon
Comment=Shows iCloud Drive sync status in the menu bar
TryExec=systemctl
Exec=sh -c "systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_CURRENT_DESKTOP \
XDG_SESSION_TYPE 2>/dev/null; systemctl --user reset-failed icloud-tray.service 2>/dev/null; exec systemctl --user \
--no-block restart icloud-tray.service"
X-GNOME-Autostart-enabled=true
"""


def systemd_words(line):
    """Split a systemd command line the way systemd does for these simple cases.

    Handles double-quoted words with backslash escapes, the %% specifier and
    $$ (a lone $ would expand a variable).
    """
    words, word, quoted, index = [], None, False, 0
    while index < len(line):
        char = line[index]
        if char in "%$":
            if line[index + 1:index + 2] != char:
                raise ValueError("unescaped %s in %r" % (char, line))
            index += 1
        elif quoted and char == "\\":
            index += 1
            char = line[index]
        elif char == '"':
            quoted = not quoted
            word = word or ""
            index += 1
            continue
        elif char == " " and not quoted:
            if word is not None:
                words.append(word)
            word = None
            index += 1
            continue
        word = (word or "") + char
        index += 1
    if word is not None:
        words.append(word)
    return words


class TrayCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-tray-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = os.path.join(self.root, "my repo 100%")
        self.home = os.path.join(self.root, "home")
        self.stubs = os.path.join(self.root, "stubs")
        self.runtime = os.path.join(self.root, "runtime")
        for path in (self.repo, self.home, self.stubs, self.runtime):
            os.makedirs(path, mode=0o700)
        for name in ("icloudctl", "icloud_status.py", "tray.py"):
            shutil.copy(os.path.join(HERE, name), os.path.join(self.repo, name))
        os.chmod(os.path.join(self.repo, "icloudctl"), 0o755)
        venv_python = os.path.join(self.repo, ".venv", "bin", "python")
        os.makedirs(os.path.dirname(venv_python))
        self.write(venv_python, '#!/bin/sh\nexec "%s" "$@"\n' % sys.executable, executable=True)
        self.write(os.path.join(self.stubs, "systemctl"), SYSTEMCTL_STUB, executable=True)
        self.write(os.path.join(self.stubs, "busctl"), BUSCTL_STUB, executable=True)
        self.write(os.path.join(self.stubs, "loginctl"), LOGINCTL_STUB, executable=True)
        self.write(os.path.join(self.stubs, "gnome-extensions"), GNOME_EXTENSIONS_STUB, executable=True)
        for name in ("journalctl", "fusermount", "mountpoint"):
            self.write(os.path.join(self.stubs, name), LOGGING_STUB, executable=True)
        self.tray_python = os.path.join(self.stubs, "tray python")
        self.write(self.tray_python, TRAY_PYTHON_STUB, executable=True)
        self.os_release = os.path.join(self.root, "os-release")
        self.write(self.os_release, 'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n')
        self.events_file = os.path.join(self.root, "events.log")
        self.manager_env = os.path.join(self.root, "manager-env")
        self.tray_state = os.path.join(self.root, "tray-state")
        self.loginctl = os.path.join(self.root, "loginctl-output")
        self.unit_file = os.path.join(self.home, ".config", "systemd", "user", "icloud-tray.service")
        self.autostart = os.path.join(self.home, ".config", "autostart", "icloud-linux-tray.desktop")
        # Built from scratch so nothing from the caller's session (DISPLAY,
        # XDG_SESSION_ID, INVOCATION_ID, a real D-Bus address) leaks in.
        self.env = {
            "HOME": self.home,
            "PATH": self.stubs + os.pathsep + os.environ.get("PATH", os.defpath),
            "XDG_RUNTIME_DIR": self.runtime,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
            "LC_ALL": "C.UTF-8",
            "ICLOUD_TRAY_PYTHON": self.tray_python,
            "ICLOUD_OS_RELEASE_FILE": self.os_release,
            "FAKE_EVENTS": self.events_file,
            "FAKE_MANAGER_ENV": self.manager_env,
            "FAKE_TRAY_STATE": self.tray_state,
            "FAKE_LOGINCTL": self.loginctl,
            "FAKE_BUS_NAMES": "org.kde.StatusNotifierWatcher org.freedesktop.Notifications",
        }
        self.write(self.manager_env, "HOME=%s\nPATH=/usr/bin\n" % self.home)

    def write(self, path, text, executable=False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        if executable:
            os.chmod(path, 0o755)

    def read(self, path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def events(self):
        if not os.path.exists(self.events_file):
            return []
        return self.read(self.events_file).splitlines()

    def systemctl_events(self):
        return [line for line in self.events() if line.startswith("systemctl ")]

    def icloudctl(self, *args, **env):
        environment = dict(self.env)
        environment.update(env)
        return subprocess.run(
            [os.path.join(self.repo, "icloudctl"), *args], env=environment, cwd=self.root,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, timeout=60,
        )

    def expected_exec_start(self):
        return '"%s" -sEu "%s/tray.py"' % (self.tray_python, self.repo.replace("%", "%%"))

    # -- enable ---------------------------------------------------------------------

    def test_enable_writes_the_unit_and_autostart_files(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        result = self.icloudctl("tray", "enable")
        self.assertEqual(result.returncode, 0, result.stdout)
        unit = self.read(self.unit_file)
        self.assertEqual(unit, UNIT_TEMPLATE.format(exec_start=self.expected_exec_start()))
        self.assertNotIn("[Install]", unit)
        self.assertEqual(self.read(self.autostart), AUTOSTART.replace("\\\n", ""))
        self.assertNotIn(self.repo, self.read(self.autostart))
        self.assertIn("Enabled the status icon; it starts at every login.", result.stdout)
        self.assertIn("The status icon is running.", result.stdout)

    def test_exec_start_survives_systemd_quoting(self):
        self.icloudctl("tray", "enable")
        line = [line for line in self.read(self.unit_file).splitlines() if line.startswith("ExecStart=")][0]
        self.assertEqual(systemd_words(line[len("ExecStart="):]),
                         [self.tray_python, "-sEu", os.path.join(self.repo, "tray.py")])

    def test_a_dollar_in_the_checkout_path_is_not_expanded(self):
        moved = os.path.join(self.root, "my $HOME repo 100%")
        os.rename(self.repo, moved)
        self.repo = moved
        result = self.icloudctl("tray", "enable")
        self.assertEqual(result.returncode, 0, result.stdout)
        line = [line for line in self.read(self.unit_file).splitlines() if line.startswith("ExecStart=")][0]
        self.assertIn("my $$HOME repo 100%%", line)
        self.assertEqual(systemd_words(line[len("ExecStart="):]),
                         [self.tray_python, "-sEu", os.path.join(moved, "tray.py")])
        status = self.icloudctl("tray", "status")
        self.assertIn("Status icon:   enabled", status.stdout)
        self.assertNotIn("another checkout", status.stdout)

    def test_enable_checks_first_then_reloads_before_restarting(self):
        self.write(self.manager_env, "WAYLAND_DISPLAY=wayland-0\n")
        self.icloudctl("tray", "enable")
        events = self.events()
        self.assertEqual(events[0], 'tray-python -sE %s/tray.py --check' % self.repo)
        systemctl = self.systemctl_events()
        reload_index = systemctl.index("systemctl --user daemon-reload")
        reset_index = systemctl.index("systemctl --user reset-failed icloud-tray.service")
        restart_index = systemctl.index("systemctl --user restart icloud-tray.service")
        self.assertLess(reload_index, reset_index)
        self.assertLess(reset_index, restart_index)
        self.assertFalse([line for line in systemctl if "import-environment" in line])

    def test_enable_fails_without_dependencies_and_writes_nothing(self):
        result = self.icloudctl("tray", "enable", FAKE_CHECK_FAIL="1")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("The status icon can't run with %s:" % self.tray_python, result.stdout)
        self.assertIn("  Install with: sudo apt install python3-gi", result.stdout)
        self.assertFalse(os.path.exists(self.unit_file))
        self.assertFalse(os.path.exists(self.autostart))
        self.assertEqual(self.systemctl_events(), [])

    def test_enable_with_a_missing_python(self):
        result = self.icloudctl("tray", "enable", ICLOUD_TRAY_PYTHON=os.path.join(self.root, "nope"))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("MISSING: %s" % os.path.join(self.root, "nope"), result.stdout)

    def test_imports_the_environment_only_from_a_local_graphical_session(self):
        self.write(self.loginctl, "Type=x11\nRemote=no\n")
        result = self.icloudctl("tray", "enable", XDG_SESSION_ID="7", DISPLAY=":1", XDG_SESSION_TYPE="x11")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("loginctl show-session 7 -p Type -p Remote", self.events())
        systemctl = self.systemctl_events()
        import_index = systemctl.index("systemctl --user import-environment DISPLAY XDG_SESSION_TYPE")
        self.assertLess(import_index, systemctl.index("systemctl --user restart icloud-tray.service"))

    def test_wayland_session(self):
        self.write(self.loginctl, "Type=wayland\nRemote=no\n")
        self.icloudctl("tray", "enable", XDG_SESSION_ID="3", WAYLAND_DISPLAY="wayland-0", DISPLAY=":0",
                       XDG_CURRENT_DESKTOP="ubuntu:GNOME")
        self.assertIn("systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XDG_CURRENT_DESKTOP",
                      self.systemctl_events())

    def test_a_remote_session_never_hands_over_its_display(self):
        self.write(self.loginctl, "Type=x11\nRemote=yes\n")
        result = self.icloudctl("tray", "enable", XDG_SESSION_ID="9", DISPLAY="localhost:10.0")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("The icon will appear at your next graphical login.", result.stdout)
        systemctl = " ".join(self.systemctl_events())
        self.assertNotIn("import-environment", systemctl)
        self.assertNotIn("restart", systemctl)

    def test_a_tty_session_waits_for_the_next_login(self):
        self.write(self.loginctl, "Type=tty\nRemote=no\n")
        result = self.icloudctl("tray", "enable", XDG_SESSION_ID="2")
        self.assertIn("The icon will appear at your next graphical login.", result.stdout)
        result = self.icloudctl("tray", "enable")
        self.assertIn("The icon will appear at your next graphical login.", result.stdout)
        self.assertNotIn("restart", " ".join(self.systemctl_events()))

    def test_enable_hints_when_no_panel_can_show_the_icon(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        result = self.icloudctl("tray", "enable", FAKE_BUS_NAMES="", FAKE_EXTENSION="ubuntu-appindicators@ubuntu.com")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("No panel can show the icon yet", result.stdout)
        self.assertIn("installed but off:  gnome-extensions enable ubuntu-appindicators@ubuntu.com", result.stdout)
        self.assertIn("No notification server is running", result.stdout)

    def test_enable_rejects_unknown_options(self):
        result = self.icloudctl("tray", "enable", "--bogus")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(os.path.exists(self.unit_file))

    def test_enable_is_safe_to_run_again(self):
        self.icloudctl("tray", "enable")
        first = (self.read(self.unit_file), self.read(self.autostart))
        self.assertEqual(self.icloudctl("tray", "enable").returncode, 0)
        self.assertEqual((self.read(self.unit_file), self.read(self.autostart)), first)

    # -- notifications --------------------------------------------------------------------

    def test_enable_without_notifications(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        result = self.icloudctl("tray", "enable", "--no-notifications", FAKE_BUS_NAMES="org.kde.StatusNotifierWatcher")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.read(self.unit_file), UNIT_TEMPLATE.format(
            exec_start=self.expected_exec_start() + " --no-notifications"))
        line = [line for line in self.read(self.unit_file).splitlines() if line.startswith("ExecStart=")][0]
        self.assertEqual(systemd_words(line[len("ExecStart="):])[-1], "--no-notifications")
        self.assertIn("Notifications are off; ./icloudctl tray enable turns them back on.", result.stdout)
        # No hint about a missing notification server: none is needed.
        self.assertNotIn("No notification server", result.stdout)
        result = self.icloudctl("tray", "status", FAKE_BUS_NAMES="org.kde.StatusNotifierWatcher")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Notifications: off (./icloudctl tray enable turns them on)", result.stdout)
        self.assertNotIn("runs another checkout", result.stdout)
        self.assertIn("NOTE: status icon notifications are off", self.icloudctl("doctor").stdout)
        # Plain 'tray enable' turns them back on.
        self.icloudctl("tray", "enable")
        self.assertEqual(self.read(self.unit_file), UNIT_TEMPLATE.format(exec_start=self.expected_exec_start()))
        self.assertIn("Notifications: OK", self.icloudctl("tray", "status").stdout)

    def test_init_keeps_notifications_off(self):
        venv = os.path.join(self.repo, ".venv", "bin")
        self.write(os.path.join(venv, "pip"), LOGGING_STUB, executable=True)
        for name in ("requirements.txt", "config.example.yaml"):
            self.write(os.path.join(self.repo, name), "")
        self.icloudctl("tray", "enable", "--no-notifications")
        text = self.read(self.unit_file).replace(self.repo.replace("%", "%%"), "/srv/old checkout")
        self.write(self.unit_file, text)
        result = self.icloudctl("init")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.read(self.unit_file), UNIT_TEMPLATE.format(
            exec_start=self.expected_exec_start() + " --no-notifications"))
        os.remove(self.unit_file)
        self.icloudctl("tray", "enable")
        self.icloudctl("init")
        self.assertNotIn("--no-notifications", self.read(self.unit_file))

    def test_run_keeps_notifications_off(self):
        self.icloudctl("tray", "enable", "--no-notifications")
        os.remove(self.events_file)
        self.icloudctl("tray", "run", "--demo", "failed")
        self.assertIn("tray-python -sEu %s/tray.py --demo failed --no-notifications" % self.repo, self.events())
        os.remove(self.events_file)
        self.icloudctl("tray", "run", "--no-notifications")
        self.assertIn("tray-python -sEu %s/tray.py --no-notifications" % self.repo, self.events())

    # -- disable ----------------------------------------------------------------------

    def test_disable_stops_and_removes_both_files(self):
        self.icloudctl("tray", "enable")
        os.remove(self.events_file)
        result = self.icloudctl("tray", "disable")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(os.path.exists(self.unit_file))
        self.assertFalse(os.path.exists(self.autostart))
        self.assertEqual(self.systemctl_events(), [
            "systemctl --user stop icloud-tray.service",
            "systemctl --user daemon-reload",
            "systemctl --user reset-failed icloud-tray.service",
        ])

    def test_uninstall_disables_the_icon(self):
        self.icloudctl("tray", "enable")
        result = self.icloudctl("uninstall")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(os.path.exists(self.unit_file))
        self.assertFalse(os.path.exists(self.autostart))

    # -- status -----------------------------------------------------------------------

    def test_status_disabled_exits_3(self):
        result = self.icloudctl("tray", "status")
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn("Status icon:   disabled", result.stdout)
        self.assertIn("Panel support: OK (org.kde.StatusNotifierWatcher)", result.stdout)
        self.assertIn("Dependencies:  OK (PyGObject 3.48.2, GTK 3.24, AyatanaAppIndicator3 0.1)", result.stdout)
        # systemctl show fails here and there is no status file.
        self.assertIn("iCloud Drive:  iCloud Drive status unavailable", result.stdout)

    def test_status_enabled_and_running_exits_0(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        self.icloudctl("tray", "enable")
        result = self.icloudctl("tray", "status")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Status icon:   enabled (starts at login) \u00b7 running (icloud-tray.service)", result.stdout)
        self.assertIn("Notifications: OK (org.freedesktop.Notifications)", result.stdout)

    def test_status_without_a_panel_exits_1_with_the_hint(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        self.icloudctl("tray", "enable")
        result = self.icloudctl("tray", "status", FAKE_BUS_NAMES="org.freedesktop.Notifications")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Panel support: NOT FOUND (nothing owns org.kde.StatusNotifierWatcher;", result.stdout)
        self.assertIn("not installed:      sudo apt install gnome-shell-extension-appindicator,", result.stdout)
        self.assertIn("gnome-extensions enable ubuntu-appindicators@ubuntu.com", result.stdout)
        # On Fedora the upstream extension's UUID and dnf.
        self.write(self.os_release, "ID=fedora\n")
        result = self.icloudctl("tray", "status", FAKE_BUS_NAMES="")
        self.assertIn("sudo dnf install gnome-shell-extension-appindicator", result.stdout)
        self.assertIn("gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com", result.stdout)

    def test_status_with_an_extension_that_is_on(self):
        self.icloudctl("tray", "enable")
        result = self.icloudctl("tray", "status", FAKE_BUS_NAMES="",
                                FAKE_EXTENSION="appindicatorsupport@rgcjonas.gmail.com", FAKE_EXTENSION_STATE="ACTIVE")
        self.assertIn("it is on but not running yet: log out and back in", result.stdout)

    def test_status_turned_off_in_startup_settings_is_disabled(self):
        self.icloudctl("tray", "enable")
        with open(self.autostart, "a", encoding="utf-8") as handle:
            handle.write("Hidden=true\n")
        self.assertEqual(self.icloudctl("tray", "status").returncode, 3)
        self.icloudctl("tray", "enable")
        text = self.read(self.autostart).replace("X-GNOME-Autostart-enabled=true", "X-GNOME-Autostart-enabled=false")
        self.write(self.autostart, text)
        self.assertEqual(self.icloudctl("tray", "status").returncode, 3)

    def test_status_spots_a_unit_from_another_checkout(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        self.icloudctl("tray", "enable")
        text = self.read(self.unit_file).replace(self.repo.replace("%", "%%"), "/srv/old checkout")
        self.write(self.unit_file, text)
        result = self.icloudctl("tray", "status")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("icloud-tray.service runs another checkout or Python; run ./icloudctl tray enable", result.stdout)

    def test_status_with_missing_dependencies_exits_1(self):
        self.write(self.manager_env, "DISPLAY=:0\n")
        self.icloudctl("tray", "enable")
        result = self.icloudctl("tray", "status", FAKE_CHECK_FAIL="1")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Dependencies:  MISSING: neither AyatanaAppIndicator3", result.stdout)

    # -- run, demo, logs, doctor ---------------------------------------------------------

    def test_run_stops_the_unit_and_starts_it_again(self):
        self.write(self.tray_state, "active\n")
        result = self.icloudctl("tray", "run", "--demo", "idle", FAKE_TRAY_EXIT="0")
        self.assertEqual(result.returncode, 0, result.stdout)
        events = self.events()
        stop = events.index("systemctl --user stop icloud-tray.service")
        ran = events.index("tray-python -sEu %s/tray.py --demo idle" % self.repo)
        start = events.index("systemctl --user start icloud-tray.service")
        self.assertLess(stop, ran)
        self.assertLess(ran, start)

    def test_run_leaves_a_stopped_unit_stopped_and_keeps_the_exit_code(self):
        result = self.icloudctl("tray", "run", FAKE_TRAY_EXIT="78")
        self.assertEqual(result.returncode, 78, result.stdout)
        self.assertNotIn("systemctl --user start icloud-tray.service", self.events())

    def test_demo_runs_without_touching_the_unit(self):
        result = self.icloudctl("tray", "demo", "session-expired")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.events(), ["tray-python -sEu %s/tray.py --demo session-expired" % self.repo])
        os.remove(self.events_file)
        self.icloudctl("tray", "demo")
        self.assertEqual(self.events(), ["tray-python -sEu %s/tray.py --demo all" % self.repo])

    def test_logs(self):
        self.icloudctl("tray", "logs")
        self.assertIn("journalctl --user -u icloud-tray.service -f", self.events())

    def test_unknown_tray_command(self):
        result = self.icloudctl("tray", "frobnicate")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Unknown tray command: frobnicate", result.stdout)

    def test_doctor(self):
        config = os.path.join(self.home, ".config", "icloud-linux", "config.yaml")
        self.write(config, "username: \"someone@example.com\"\ntray: true\n")
        result = self.icloudctl("doctor")
        self.assertIn("NOTE: menu bar icon is off (turn it on with ./icloudctl tray enable)", result.stdout)
        self.assertIn("NOTE: config.yaml has a tray: setting, which nothing reads", result.stdout)
        self.assertIn("WARN: DBUS_SESSION_BUS_ADDRESS is not unix:path=%s/bus" % self.runtime, result.stdout)
        self.write(self.manager_env, "DISPLAY=:0\n")
        self.icloudctl("tray", "enable")
        result = self.icloudctl("doctor", DBUS_SESSION_BUS_ADDRESS="unix:path=%s/bus" % self.runtime)
        self.assertIn("OK: menu bar icon enabled (icloud-tray.service: active)", result.stdout)
        self.assertIn("OK: status icon dependencies (PyGObject 3.48.2", result.stdout)
        self.assertIn("OK: a panel can show the icon", result.stdout)
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", result.stdout)

    def test_doctor_spots_an_icloud_service_from_another_checkout(self):
        service = os.path.join(self.home, ".config", "systemd", "user", "icloud.service")
        self.write(service, '[Service]\nExecStart="/srv/old/.venv/bin/python" "/srv/old/driver.py" -f\n')
        self.assertIn("WARN: icloud.service runs driver.py from another checkout", self.icloudctl("doctor").stdout)
        quoted = '"%s/driver.py"' % self.repo.replace("%", "%%")
        self.write(service, '[Service]\nExecStart="/x/python" %s -f\n' % quoted)
        self.assertNotIn("another checkout", self.icloudctl("doctor").stdout)


if __name__ == "__main__":
    unittest.main()
