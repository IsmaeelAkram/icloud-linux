#!/usr/bin/env python3
"""Menu bar status icon for icloud-linux.

Shows what iCloud Drive is doing (up to date, syncing, sign-in needed, ...)
as a StatusNotifierItem icon with a menu, using GTK 3 and the
AyatanaAppIndicator3 (or AppIndicator3) library under the system Python.

Every 2 seconds it re-reads status.json if it changed (see icloud_status.py),
asks the systemd user manager over D-Bus about icloud.service, and shows what
tray_model.build_view() makes of it. Its actions go through systemd too:
Check iCloud for Changes Now sends SIGUSR1 to the driver, Restart and Start
restart or start icloud.service, and Sign In Again... and View Log... open a
terminal in a scope of their own. It never reads config.yaml or the log, and
never touches the mounted folder itself.

This is the only file in the repository that imports gi. Turn it on with
'./icloudctl tray enable', which runs it as icloud-tray.service.

Usage:
  /usr/bin/python3 tray.py            run the status icon
  /usr/bin/python3 tray.py --check    check the dependencies and exit
  /usr/bin/python3 tray.py --demo NAME|all
                                      show demo states; actions do nothing
"""

import argparse
import logging
import os
import shutil
import signal
import sys
import time

import icloud_status
import tray_model

EXIT_MISSING_DEPENDENCIES = 78
TICK_SECONDS = 2
DEMO_ADVANCE_SECONDS = 8
BUS_NAME = "io.github.icloud_linux.StatusIcon"
DEMO_BUS_NAME = BUS_NAME + ".Demo"
INDICATOR_ID = "icloud-linux"
DEMO_INDICATOR_ID = "icloud-linux-demo"
WATCHER_NAME = "org.kde.StatusNotifierWatcher"
NOTIFICATIONS_NAME = "org.freedesktop.Notifications"
SYSTEMD_NAME = "org.freedesktop.systemd1"
SYSTEMD_PATH = "/org/freedesktop/systemd1"
SYSTEMD_MANAGER = "org.freedesktop.systemd1.Manager"
SYSTEMD_UNIT = "org.freedesktop.systemd1.Unit"
SYSTEMD_SERVICE = "org.freedesktop.systemd1.Service"
DBUS_TIMEOUT_MS = 5000
# A refresh with no answer after this long is given up, so a lost reply can't
# freeze the icon.
STUCK_REFRESH_SECONDS = 15
ERROR_LOG_SECONDS = 60
ERRORS_BEFORE_NOTICE = 3
# How long Check iCloud for Changes Now stays greyed after a click while the
# driver hasn't reported the request yet.
CHECK_REQUEST_SECONDS = 6
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
ICLOUDCTL = os.path.join(REPO_DIR, "icloudctl")
OS_RELEASE = os.environ.get("ICLOUD_OS_RELEASE_FILE") or "/etc/os-release"

# The first terminal found runs Sign In Again... and View Log...: its command
# and the arguments that come before the program to run.
TERMINALS = (
    ("xdg-terminal-exec", ()),
    ("x-terminal-emulator", ("-e",)),
    ("kgx", ("--",)),
    ("gnome-terminal", ("--",)),
    ("ptyxis", ("--",)),
    ("konsole", ("-e",)),
    ("xfce4-terminal", ("-x",)),
    ("xterm", ("-e",)),
)
# Runs "icloudctl <command> [args]" and keeps the window open afterwards.
# The script path and arguments are passed as $0 and "$@", never interpolated.
TERMINAL_SCRIPT = '"$0" "$@"; echo; printf "Press Enter to close "; read -r _'
SCOPE_PREFIX = ("systemd-run", "--user", "--scope", "--collect", "--quiet", "--")

# GLib.SOURCE_CONTINUE, without importing gi here.
SOURCE_CONTINUE = True

logger = logging.getLogger("icloud-tray")


class MissingDependency(Exception):
    pass


def read_os_release(path=OS_RELEASE):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return tray_model.parse_os_release(handle.read(65536))
    except OSError:
        return {}


def load_gi():
    """Import PyGObject, GTK 3 and an indicator library. Raises MissingDependency.

    Returns a namespace with GLib, Gio, Gtk, AppIndicator, indicator_name and
    versions (a text for --check).
    """
    try:
        import gi
    except ImportError:
        raise MissingDependency("PyGObject (gi) isn't installed for %s" % sys.executable)
    try:
        gi.require_version("Gtk", "3.0")
        from gi.repository import GLib, Gio, Gtk
    except (ImportError, ValueError) as exc:
        raise MissingDependency("GTK 3 isn't available (%s)" % exc)
    indicator = None
    for name in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version(name, "0.1")
            indicator = getattr(__import__("gi.repository", fromlist=[name]), name)
            break
        except (ImportError, ValueError, AttributeError):
            continue
    if indicator is None:
        raise MissingDependency("neither AyatanaAppIndicator3 0.1 nor AppIndicator3 0.1 is available")

    class Namespace:
        pass

    ns = Namespace()
    ns.GLib, ns.Gio, ns.Gtk, ns.AppIndicator = GLib, Gio, Gtk, indicator
    ns.indicator_name = name
    ns.versions = "PyGObject %s, GTK %d.%d, %s 0.1" % (
        getattr(gi, "__version__", "?"), Gtk.get_major_version(), Gtk.get_minor_version(), name,
    )
    return ns


def check_main():
    """--check: print whether the dependencies are there; exit 0 or 78."""
    try:
        ns = load_gi()
    except MissingDependency as exc:
        print("MISSING: %s" % exc)
        print("Install with: %s" % tray_model.install_hint(read_os_release()))
        return EXIT_MISSING_DEPENDENCIES
    print("OK (%s)" % ns.versions)
    return 0


class RateLimitedLog:
    """Logs an error at most once per ERROR_LOG_SECONDS per kind; counts the rest."""

    def __init__(self, monotonic=time.monotonic):
        self.monotonic = monotonic
        self.last = {}
        self.suppressed = {}

    def error(self, kind, message, exc_info=True):
        now = self.monotonic()
        last = self.last.get(kind)
        if last is not None and now - last < ERROR_LOG_SECONDS:
            self.suppressed[kind] = self.suppressed.get(kind, 0) + 1
            return
        self.last[kind] = now
        count = self.suppressed.pop(kind, 0)
        if count:
            message += " (%d more since the last report)" % count
        logger.error(message, exc_info=exc_info)


class StatusSource:
    """Reads status.json again only when the file changed (inode, mtime or size)."""

    def __init__(self, path=None, monotonic=time.monotonic):
        self.path = path or icloud_status.status_path()
        self.reader = icloud_status.SnapshotReader(self.path, monotonic=monotonic)
        self.key = None
        self.snapshot = None
        self.reads = 0

    def poll(self):
        try:
            info = os.stat(self.path, follow_symlinks=False)
            key = (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            key = None
        if key is None:
            self.key, self.snapshot = None, None
            return None
        if key != self.key:
            self.key = key
            self.reads += 1
            self.snapshot = self.reader.read()
        return self.snapshot


def terminal_command(argv, which=shutil.which):
    """Return the command that runs *argv* in a terminal, in a scope of its own, or None."""
    for name, prefix in TERMINALS:
        path = which(name)
        if path:
            return list(SCOPE_PREFIX) + [path] + list(prefix) + list(argv)
    return None


def icloudctl_in_terminal(command, args=(), which=shutil.which, icloudctl=ICLOUDCTL):
    """Return the command that runs './icloudctl <command> [args]' in a terminal, or None."""
    return terminal_command(["sh", "-c", TERMINAL_SCRIPT, icloudctl, command] + list(args), which)


class Actions:
    """Runs the menu's actions: systemd over D-Bus, helpers in their own scopes."""

    def __init__(self, systemd, spawn, open_uri, which=shutil.which):
        self.systemd = systemd
        self.spawn = spawn
        self.open_uri = open_uri
        self.which = which

    def open_folder(self, mountpoint):
        if not mountpoint:
            return
        self.open_uri(mountpoint)

    def check_now(self):
        self.systemd.kill_main(signal.SIGUSR1)

    def restart(self):
        self.systemd.unit_job("RestartUnit")

    def start(self):
        self.systemd.unit_job("StartUnit")

    def sign_in(self, accept_terms=False):
        self._terminal("reauth", ["--accept-terms"] if accept_terms else [])

    def view_log(self):
        self._terminal("logs", [])

    def _terminal(self, command, args):
        argv = icloudctl_in_terminal(command, args, which=self.which)
        if argv is None:
            logger.warning(
                "No terminal found. Run this in a terminal instead: %s %s",
                ICLOUDCTL, " ".join([command] + args),
            )
            return
        self.spawn(argv)


class DemoActions:
    """Demo mode: every action only logs what it would do."""

    def __init__(self):
        self.calls = []

    def _log(self, what):
        self.calls.append(what)
        logger.info("Demo: would %s", what)

    def open_folder(self, mountpoint):
        self._log("open the iCloud Drive folder")

    def check_now(self):
        self._log("send SIGUSR1 to icloud.service")

    def restart(self):
        self._log("restart icloud.service")

    def start(self):
        self._log("start icloud.service")

    def sign_in(self, accept_terms=False):
        self._log("open a terminal running ./icloudctl reauth%s" % (" --accept-terms" if accept_terms else ""))

    def view_log(self):
        self._log("open a terminal running ./icloudctl logs")


class TrayController:
    """Ties the status sources, the model and the UI together. No gi in here.

    *ui* has update(view) and quit(); *systemd* has refresh(callback),
    calling back with icloud.service's properties or None, and an
    ``available`` flag; *actions* is Actions or DemoActions. Every entry
    point is guarded: an exception is logged (rate-limited) and the icon
    keeps running.
    """

    def __init__(self, ui, actions, systemd=None, status=None, reauth_path=None,
                 monotonic=time.monotonic, clock=time.time, demo=None):
        self.ui = ui
        self.actions = actions
        self.systemd = systemd
        self.status = status or StatusSource(monotonic=monotonic)
        self.reauth_path = reauth_path or icloud_status.reauth_pid_path()
        self.monotonic = monotonic
        self.clock = clock
        self.demo = list(demo) if demo else None
        self.demo_index = 0
        self.demo_switched_mono = None
        self.history = icloud_status.StateHistory()
        self.errors = RateLimitedLog(monotonic)
        self.consecutive_errors = 0
        self.snapshot = None
        self.unit = None
        self.reauth = False
        self.view = None
        self.reconnect_at = None
        self.check_requested_mono = None

    # -- Entry points (each guarded) ------------------------------------------------

    def tick(self):
        """Called every TICK_SECONDS; always returns SOURCE_CONTINUE."""
        self._guard("tick", self._tick)
        return SOURCE_CONTINUE

    def activate(self, slot_key):
        """A menu row (or the middle click on the icon) was chosen."""
        self._guard("action", self._activate, slot_key)

    # -- Internals ---------------------------------------------------------------------

    def _guard(self, kind, function, *args):
        try:
            function(*args)
        except Exception:
            self.consecutive_errors += 1
            self.errors.error(kind, "Status icon error in %s" % kind)
            if self.consecutive_errors >= ERRORS_BEFORE_NOTICE:
                try:
                    self._show_error()
                except Exception:
                    self.errors.error("error-view", "Couldn't show the error state")

    def _show_error(self):
        if self.view is not None and self.view.get("state_id") != "tray_error":
            view = self._build(error=True)
        else:
            view = tray_model.error_view()
        self.view = view
        self.ui.update(view)

    def _tick(self):
        if self.demo is not None:
            now_mono = self.monotonic()
            if self.demo_switched_mono is None:
                self.demo_switched_mono = now_mono
            elif len(self.demo) > 1 and now_mono - self.demo_switched_mono >= DEMO_ADVANCE_SECONDS:
                self._next_demo()
            self._refresh()
            return
        self.snapshot = self.status.poll()
        self.reauth = icloud_status.reauth_running(self.reauth_path)
        if self.systemd is not None and self.systemd.available:
            # The reply refreshes the menu; until then the last view stays up.
            self.systemd.refresh(self._on_unit)
        else:
            self.unit = None
            self._refresh()

    def _on_unit(self, unit):
        self._guard("refresh", self._apply_unit, unit)

    def _apply_unit(self, unit):
        self.unit = unit
        if unit is not None:
            self.history.observe_unit(unit, self.monotonic())
        self._refresh()

    def _context(self):
        now_mono = self.monotonic()
        requested = (
            self.check_requested_mono is not None
            and 0 <= now_mono - self.check_requested_mono <= CHECK_REQUEST_SECONDS
        )
        return {"now_mono": now_mono, "reconnect_at": self.reconnect_at, "check_requested": requested}

    def _build(self, error=False):
        now, now_mono = self.clock(), self.monotonic()
        context = self._context()
        if self.demo is not None:
            name = self.demo[self.demo_index]
            state, snapshot, unit, extra = tray_model.demo_inputs(name, now, now_mono)
            context.update(extra)
            context["demo"] = {"name": name, "index": self.demo_index, "total": len(self.demo)}
            self.snapshot, self.unit = snapshot, unit
        else:
            snapshot, unit = self.snapshot, self.unit
            state = icloud_status.derive_state(
                snapshot, unit, now_mono, self.history, now=now, reauth=self.reauth,
                is_alive=icloud_status.pid_alive if unit is None else None,
            )
        context["error"] = error
        return tray_model.build_view(state, snapshot, unit, now, context)

    def _refresh(self):
        view = self._build(error=self.consecutive_errors >= ERRORS_BEFORE_NOTICE)
        self.view = view
        self.ui.update(view)
        # Only a menu that was actually drawn counts as recovery.
        self.consecutive_errors = 0

    def _next_demo(self):
        self.demo_index = (self.demo_index + 1) % len(self.demo)
        self.demo_switched_mono = self.monotonic()

    def _activate(self, slot_key):
        row = (self.view or {}).get("rows", {}).get(slot_key)
        # Only what the menu shows right now can run, so a stale click can't
        # restart a service that has since stopped.
        if not row or not row["visible"] or not row["sensitive"] or not row["action"]:
            logger.info("Ignored %s: not available right now", slot_key)
            return
        action = row["action"]
        if action == "quit":
            logger.info("Quit chosen; the status icon comes back at the next login")
            self.ui.quit()
            return
        if action == "demo_next":
            self._next_demo()
        elif action == "open_folder":
            self.actions.open_folder((self.snapshot or {}).get("mountpoint"))
        elif action == "check_now":
            self.check_requested_mono = self.monotonic()
            self.actions.check_now()
        elif action in ("restart", "reconnect"):
            if action == "reconnect":
                self.reconnect_at = self.clock()
            self.actions.restart()
        elif action == "start":
            self.actions.start()
        elif action in ("sign_in", "accept_terms"):
            self.actions.sign_in(accept_terms=action == "accept_terms")
        elif action == "view_log":
            self.actions.view_log()
        self._refresh()


# -- gi-backed parts --------------------------------------------------------------------


class SystemdClient:
    """icloud.service's properties and actions over the session bus. Asynchronous only."""

    def __init__(self, ns, bus, unit_name=icloud_status.UNIT_NAME, errors=None, monotonic=time.monotonic):
        self.ns = ns
        self.bus = bus
        self.unit_name = unit_name
        self.errors = errors or RateLimitedLog()
        self.monotonic = monotonic
        self.unit_path = None
        self.pending = False
        self.pending_since = None
        self.generation = 0
        self.available = bus is not None

    def _call(self, path, interface, method, params, reply_type, callback):
        GLib, Gio = self.ns.GLib, self.ns.Gio
        self.bus.call(
            SYSTEMD_NAME, path, interface, method, params,
            GLib.VariantType.new(reply_type) if reply_type else None,
            Gio.DBusCallFlags.NONE, DBUS_TIMEOUT_MS, None, callback, None,
        )

    def _finish(self, result):
        """Return the reply's unpacked values, or None after logging the error."""
        try:
            return self.bus.call_finish(result).unpack()
        except Exception as exc:
            self.errors.error("dbus", "D-Bus call to systemd failed: %s" % exc, exc_info=False)
            return None

    def refresh(self, callback):
        """Fetch the unit's properties and call *callback(dict or None)* once."""
        now = self.monotonic()
        if self.pending and now - self.pending_since < STUCK_REFRESH_SECONDS:
            return
        if self.pending:
            self.errors.error("dbus-stuck", "No answer from systemd; asking again", exc_info=False)
        self.generation += 1
        generation = self.generation
        self.pending, self.pending_since = True, now
        GLib = self.ns.GLib

        def done(unit):
            if generation != self.generation:
                return  # a late answer to a request given up on
            self.pending = False
            callback(unit)

        def on_service(bus, result, unit):
            reply = self._finish(result)
            if reply:
                unit.update(_pick_properties(reply[0]))
            done(icloud_status.coerce_unit(unit))

        def on_unit(bus, result, data):
            reply = self._finish(result)
            if not reply:
                self.unit_path = None  # look the unit up again next time
                done(None)
                return
            unit = _pick_properties(reply[0])
            self._call(self.unit_path, "org.freedesktop.DBus.Properties", "GetAll",
                       GLib.Variant("(s)", (SYSTEMD_SERVICE,)), "(a{sv})",
                       lambda bus, result, *_: self._guarded(on_service, bus, result, unit, done))

        def get_all():
            self._call(self.unit_path, "org.freedesktop.DBus.Properties", "GetAll",
                       GLib.Variant("(s)", (SYSTEMD_UNIT,)), "(a{sv})",
                       lambda bus, result, *_: self._guarded(on_unit, bus, result, None, done))

        def on_load(bus, result, data):
            reply = self._finish(result)
            if not reply:
                done(None)
                return
            self.unit_path = reply[0]
            get_all()

        try:
            if self.unit_path is None:
                self._call(SYSTEMD_PATH, SYSTEMD_MANAGER, "LoadUnit", GLib.Variant("(s)", (self.unit_name,)),
                           "(o)", lambda bus, result, *_: self._guarded(on_load, bus, result, None, done))
            else:
                get_all()
        except Exception:
            self.pending = False
            raise

    def _guarded(self, function, bus, result, data, done):
        try:
            function(bus, result, data)
        except Exception:
            self.errors.error("dbus-callback", "Error handling a reply from systemd")
            done(None)

    def kill_main(self, signum):
        self._call(SYSTEMD_PATH, SYSTEMD_MANAGER, "KillUnit",
                   self.ns.GLib.Variant("(ssi)", (self.unit_name, "main", int(signum))), None, self._logged("KillUnit"))

    def unit_job(self, method):
        self._call(SYSTEMD_PATH, SYSTEMD_MANAGER, method,
                   self.ns.GLib.Variant("(ss)", (self.unit_name, "replace")), "(o)", self._logged(method))

    def _logged(self, method):
        def callback(bus, result, *_):
            try:
                if self._finish(result) is not None:
                    logger.info("%s %s", method, self.unit_name)
            except Exception:
                self.errors.error("dbus-callback", "Error handling the reply to %s" % method)
        return callback


def _pick_properties(values):
    if not isinstance(values, dict):
        return {}
    return {key: values[key] for key in icloud_status.UNIT_PROPERTIES if key in values}


class GioLauncher:
    """Starts helpers (terminals, the file manager) without blocking or leaving zombies."""

    def __init__(self, ns, bus, errors=None):
        self.ns = ns
        self.bus = bus
        self.errors = errors or RateLimitedLog()

    def spawn(self, argv):
        Gio = self.ns.Gio
        try:
            process = Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE)
        except Exception as exc:
            self.errors.error("spawn", "Couldn't run %s: %s" % (argv[0], exc), exc_info=False)
            return
        logger.info("Started %s", " ".join(argv[:8]))
        process.wait_async(None, lambda proc, result, *_: self._reap(proc, result), None)

    def _reap(self, process, result):
        try:
            process.wait_finish(result)
        except Exception:
            pass

    def open_uri(self, path):
        """Open *path* in the file manager: FileManager1.ShowFolders, else gio open."""
        uri = self.ns.Gio.File.new_for_path(path).get_uri()

        def fallback():
            self.spawn(list(SCOPE_PREFIX) + ["gio", "open", uri])

        if self.bus is None:
            fallback()
            return

        def done(bus, result, *_):
            try:
                bus.call_finish(result)
            except Exception as exc:
                logger.info("FileManager1 didn't open the folder (%s); using gio open", exc)
                fallback()

        GLib, Gio = self.ns.GLib, self.ns.Gio
        self.bus.call(
            "org.freedesktop.FileManager1", "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1",
            "ShowFolders", GLib.Variant("(ass)", ([uri], "")), None, Gio.DBusCallFlags.NONE,
            DBUS_TIMEOUT_MS, None, done, None,
        )


def make_indicator(ns, indicator_id, icon):
    """Create the indicator through GObject properties (avoids a deprecation warning)."""
    AppIndicator = ns.AppIndicator
    try:
        return AppIndicator.Indicator(
            id=indicator_id, category="ApplicationStatus", icon_name=icon, title=tray_model.TITLE,
        )
    except Exception:
        indicator = AppIndicator.Indicator.new(
            indicator_id, icon, AppIndicator.IndicatorCategory.APPLICATION_STATUS,
        )
        indicator.set_title(tray_model.TITLE)
        return indicator


class GtkUI:
    """The indicator and its menu: one Gtk item per tray_model slot, updated in place.

    A submenu slot gets a Gtk.Menu with SUBMENU_ROWS[key] greyed rows, also
    updated in place, so the menu's structure never changes.
    """

    def __init__(self, ns, indicator_id, on_activate, quit_callback):
        self.ns = ns
        Gtk = ns.Gtk
        self.quit_callback = quit_callback
        self.menu = Gtk.Menu()
        self.items = {}
        self.children = {}
        self.shown = {}
        for key, kind in tray_model.SLOTS:
            if kind == "separator":
                item = Gtk.SeparatorMenuItem()
            else:
                item = Gtk.MenuItem(label="")
                item.set_use_underline(False)
                if kind == "action":
                    item.connect("activate", lambda _item, slot=key: on_activate(slot))
                elif kind == "submenu":
                    item.set_submenu(self._submenu(key))
                else:
                    item.set_sensitive(False)
            item.set_visible(False)
            self.menu.append(item)
            self.items[key] = item
        self.menu.show()
        self.indicator = make_indicator(ns, indicator_id, icloud_status.IDLE_ICON)
        self.indicator.set_menu(self.menu)
        # Middle-click on the icon opens the folder.
        self.indicator.set_secondary_activate_target(self.items["open_folder"])
        self.icon = None

    def _submenu(self, key):
        Gtk = self.ns.Gtk
        submenu = Gtk.Menu()
        children = []
        for _ in range(tray_model.SUBMENU_ROWS[key]):
            child = Gtk.MenuItem(label="")
            child.set_use_underline(False)
            child.set_sensitive(False)
            child.set_visible(False)
            submenu.append(child)
            children.append(child)
        submenu.show()
        self.children[key] = children
        return submenu

    def update(self, view):
        for key, row in view["rows"].items():
            item = self.items.get(key)
            if item is None:
                continue
            last = self.shown.get(key, {})
            if row["kind"] != "separator" and row["label"] != last.get("label"):
                item.set_label(row["label"])
            if row["sensitive"] != last.get("sensitive") and row["kind"] == "action":
                item.set_sensitive(row["sensitive"])
            if row["kind"] == "submenu":
                self._update_children(key, row["children"], last.get("children") or [])
            if row["visible"] != last.get("visible"):
                item.set_visible(row["visible"])
            self.shown[key] = dict(row)
        icon = (view["icon"], view["accessible_name"], view["status"])
        if icon != self.icon:
            AppIndicator = self.ns.AppIndicator
            # GNOME's extension draws only the attention icon in NeedsAttention,
            # so both are always the same name.
            self.indicator.set_icon_full(view["icon"], view["accessible_name"])
            self.indicator.set_attention_icon_full(view["icon"], view["accessible_name"])
            status = AppIndicator.IndicatorStatus.ATTENTION if view["status"] == "NeedsAttention" \
                else AppIndicator.IndicatorStatus.ACTIVE
            self.indicator.set_status(status)
            self.icon = icon

    def _update_children(self, key, labels, shown):
        for index, child in enumerate(self.children.get(key, ())):
            label = labels[index] if index < len(labels) else None
            before = shown[index] if index < len(shown) else None
            if label == before:
                continue
            if label is not None:
                child.set_label(label)
            if (label is None) != (before is None):
                child.set_visible(label is not None)

    def quit(self):
        self.quit_callback(0)


def _name_has_owner(ns, bus, name):
    try:
        reply = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
            ns.GLib.Variant("(s)", (name,)), ns.GLib.VariantType.new("(b)"), ns.Gio.DBusCallFlags.NONE,
            DBUS_TIMEOUT_MS, None,
        )
        return bool(reply.unpack()[0])
    except Exception:
        return None


def log_environment_hints(ns, bus):
    """Log once if nothing can show the icon or notifications (the icon keeps running)."""
    if _name_has_owner(ns, bus, WATCHER_NAME) is False:
        logger.warning(
            "Nothing owns %s, so no panel shows the icon yet; it appears on its own when one starts. "
            "On GNOME, turn on the AppIndicator extension. Run './icloudctl tray status' for details.",
            WATCHER_NAME,
        )
    if _name_has_owner(ns, bus, NOTIFICATIONS_NAME) is False:
        logger.info("Nothing owns %s; notifications can't be shown.", NOTIFICATIONS_NAME)


def run(args):
    try:
        ns = load_gi()
    except MissingDependency as exc:
        logger.error("Can't show the status icon: %s. Install with: %s",
                     exc, tray_model.install_hint(read_os_release()))
        return EXIT_MISSING_DEPENDENCIES
    GLib, Gio, Gtk = ns.GLib, ns.Gio, ns.Gtk
    ok = Gtk.init_check(None)
    if isinstance(ok, tuple):
        ok = ok[0]
    if not ok:
        logger.error("Can't open the display (DISPLAY or WAYLAND_DISPLAY isn't set or reachable)")
        return 1

    demo = None
    if args.demo:
        if args.demo == "all":
            demo = list(tray_model.DEMO_SCENARIOS)
        elif args.demo in tray_model.DEMO_SCENARIOS:
            demo = [args.demo]
        else:
            logger.error("Unknown demo %r; choose all or one of: %s", args.demo, ", ".join(tray_model.DEMO_SCENARIOS))
            return 2

    result = {"code": 0}
    loop = GLib.MainLoop()
    state = {}

    def quit_with(code):
        result["code"] = code
        loop.quit()

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as exc:
        logger.error("Can't connect to the session bus: %s", exc)
        return 1

    def on_acquired(connection, name):
        try:
            if "controller" in state:
                return
            errors = RateLimitedLog()
            if demo is not None:
                actions = DemoActions()
                systemd = None
            else:
                systemd = SystemdClient(ns, bus, errors=errors)
                launcher = GioLauncher(ns, bus, errors=errors)
                actions = Actions(systemd, launcher.spawn, launcher.open_uri)
            holder = {}
            ui = GtkUI(ns, DEMO_INDICATOR_ID if demo else INDICATOR_ID,
                       lambda slot: holder["controller"].activate(slot), quit_with)
            controller = TrayController(ui, actions, systemd=systemd, demo=demo)
            holder["controller"] = controller
            state["controller"] = controller
            log_environment_hints(ns, bus)
            controller.tick()
            GLib.timeout_add_seconds(TICK_SECONDS, controller.tick)
            logger.info("Status icon running%s", " (demo: %s)" % args.demo if demo else "")
        except Exception:
            logger.exception("Couldn't start the status icon")
            quit_with(1)

    def on_lost(connection, name):
        if connection is None:
            logger.error("Lost the session bus")
            quit_with(1)
        else:
            logger.info("Another status icon took over %s; exiting", name)
            quit_with(0)

    flags = Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT | Gio.BusNameOwnerFlags.REPLACE
    owner = Gio.bus_own_name_on_connection(
        bus, DEMO_BUS_NAME if demo else BUS_NAME, flags, on_acquired, on_lost,
    )
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, lambda: (quit_with(0), GLib.SOURCE_REMOVE)[1])
    loop.run()
    Gio.bus_unown_name(owner)
    return result["code"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Show iCloud Drive's status in the menu bar.")
    parser.add_argument("--check", action="store_true", help="check the dependencies and exit")
    parser.add_argument("--demo", metavar="NAME", help="show demo state NAME, or all; actions do nothing")
    parser.add_argument("--list-demos", action="store_true", help="list the demo states and exit")
    args = parser.parse_args(argv)
    if args.check:
        return check_main()
    if args.list_demos:
        print("\n".join(tray_model.DEMO_SCENARIOS))
        return 0
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
