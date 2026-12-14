"""What the menu bar icon shows: the menu's fixed slots, filled from one state.

tray.py draws whatever build_view() returns and runs the action a row names;
everything it shows is decided here, so it can be tested without a display.
derive_state() in icloud_status.py decides the state; this module turns that
state, the status snapshot and icloud.service's properties into labels.

The menu has a fixed list of slots (SLOTS), each updated in place: a row is
shown, hidden or relabelled, never added or removed. Information rows can't be
clicked. Action rows name the action tray.py runs (see ACTIONS).

Standard library only, Python 3.8+. Nothing here raises: bad input gives a
neutral view.
"""

import collections
import os
import time

import icloud_status
import status_fixtures

TITLE = "iCloud Drive"
LABEL_LIMIT = 120
# Labels are drawn by the panel, and GNOME's extension strips the first single
# underscore while KDE treats it as a mnemonic, so underscores become U+02CD.
UNDERSCORE_STAND_IN = "\u02cd"
RECONNECT_ESCALATION_SECONDS = 10 * 60
STOP_FAILED = "Couldn't stop iCloud Drive \u2014 try ./icloudctl stop"
ERROR_HEADLINE = "Status icon hit an error \u2014 see ./icloudctl tray logs"

# (slot key, kind): kind is info, action, submenu or separator. The menu
# shows them in this order. A submenu holds up to SUBMENU_ROWS[key] info rows.
SLOTS = (
    ("headline", "info"),
    ("line2", "info"),
    ("detail1", "info"),
    ("detail2", "info"),
    ("primary1", "action"),
    ("primary2", "action"),
    ("sep_status", "separator"),
    ("queue", "info"),
    ("check", "info"),
    ("folder_check", "info"),
    ("open_failures", "info"),
    ("problems", "submenu"),
    ("sep_files", "separator"),
    ("activity_title", "info"),
    ("transfer1", "info"),
    ("transfer2", "info"),
    ("transfer3", "info"),
    ("recent1", "info"),
    ("recent2", "info"),
    ("recent3", "info"),
    ("recent4", "info"),
    ("recent5", "info"),
    ("activity", "submenu"),
    ("sep_actions", "separator"),
    ("open_folder", "action"),
    ("check_now", "action"),
    ("view_log", "action"),
    ("restart", "action"),
    ("sep_quit", "separator"),
    ("quit", "action"),
    ("sep_demo", "separator"),
    ("demo_info", "info"),
    ("demo_next", "action"),
)
SLOT_KINDS = collections.OrderedDict(SLOTS)
# The menu itself shows this many rows under Activity, at most TRANSFER_ROWS of
# them files in progress; All Activity has the rest.
ACTIVITY_ROWS = 5
TRANSFER_ROWS = 3
PROBLEM_ROWS = 8
# Both have one more row for "N more".
SUBMENU_ROWS = {
    "problems": PROBLEM_ROWS + 1,
    "activity": icloud_status.MAX_TRANSFERS + 1 + icloud_status.MAX_ACTIVITY,
}
# Shown after a submenu's label by visible_labels(); the panel draws its own arrow.
SUBMENU_MARK = " \u25b8"

# Action ids tray.py knows how to run.
ACTIONS = (
    "open_folder", "check_now", "view_log", "restart", "reconnect", "start",
    "sign_in", "accept_terms", "quit", "demo_next",
)
ACTION_LABELS = {
    "open_folder": "Open iCloud Drive Folder",
    "check_now": "Check iCloud for Changes Now",
    "view_log": "View Log\u2026",
    "restart": "Restart iCloud Drive",
    "reconnect": "Reconnect (restarts iCloud Drive; usually fixes this)",
    "start": "Start iCloud Drive",
    "sign_in": "Sign In Again\u2026",
    "accept_terms": "Review and Accept Terms\u2026",
    "quit": "Quit iCloud Sync",
    "demo_next": "Next Demo State",
}
# Stock icon names in both Yaru and Adwaita; anything else shows the idle icon.
ICONS = (
    icloud_status.ERROR_ICON, icloud_status.WARNING_ICON, icloud_status.SYNC_ICON,
    icloud_status.IDLE_ICON, icloud_status.PAUSE_ICON, icloud_status.OFFLINE_ICON,
)
CHECKING_LABEL = "Checking for Changes\u2026"
ACTIVITY_LABEL = "Activity"
ALL_ACTIVITY_LABEL = "All Activity"
IN_PROGRESS = "In Progress \u00b7 "
# A waiting transfer says what it waits behind after this long.
WAITING_EXPLAIN_SECONDS = 60
# How long the result of checking an opened folder stays in the menu.
FOLDER_CHECK_SECONDS = 5 * 60
# Activity older than this shows a clock time instead of "N h ago".
ACTIVITY_HOURS_AGO_SECONDS = 3 * 3600
RECONNECT_FAILED = "Reconnecting didn't help \u2014 sign in again."

# States in which the service isn't running.
_SERVICE_DOWN_STATES = ("not_set_up", "signing_in", "keeps_stopping", "restarting", "failed", "stopped")
# Opening a mount whose driver hangs would hang the file manager too.
_NO_FOLDER_STATES = _SERVICE_DOWN_STATES + ("not_responding",)
_RUNNING_ACTIVE_STATES = ("active", "activating", "reloading")
# Trusted states whose second line is the sign-in and last-check line.
_AUTH_LINE_STATES = ("problems", "syncing", "not_uploaded", "up_to_date")
# Conditions that explain every per-file failure: while one holds, transfer and
# problem rows are hidden (the driver hides the problems too).
_GLOBAL_CONDITION_STATES = ("needs_restart", "sign_in", "disk_full", "offline", "icloud_errors")
# Trusted states that show the queue, check, Problems and Activity rows. The stopped state shows the last known activity and changes.
_FILE_ROW_STATES = _GLOBAL_CONDITION_STATES + (
    "throttled", "download_stuck", "problems", "syncing", "not_uploaded", "up_to_date",
)


def sanitize_label(text, limit=LABEL_LIMIT):
    """Return *text* safe to show as a menu label (see UNDERSCORE_STAND_IN)."""
    if not isinstance(text, str):
        return ""
    text = icloud_status.strip_controls(text).replace("_", UNDERSCORE_STAND_IN).strip()
    return icloud_status.shorten_middle(text, limit)


def format_since(at, now):
    """Return "14:02" for a time today, else "Dec 10"."""
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    try:
        local = time.localtime(at)
        if time.localtime(now)[:3] == local[:3]:
            return time.strftime("%H:%M", local)
        return time.strftime("%b %d", local)
    except (OverflowError, OSError, ValueError):
        return None


def format_ago(at, now):
    """Return "just now", "4 min ago" or "at 14:02" (shared with './icloudctl status')."""
    try:
        return icloud_status.format_ago(at, now)
    except (TypeError, OverflowError, OSError, ValueError):
        return None


def _row(key, label="", visible=False, sensitive=True, action=None, children=()):
    kind = SLOT_KINDS[key]
    if kind == "info":
        sensitive = False
    if kind == "submenu":
        children = [sanitize_label(child) for child in children][:SUBMENU_ROWS[key]]
    return {
        "key": key,
        "kind": kind,
        "label": sanitize_label(label) if kind != "separator" else "",
        "visible": bool(visible),
        "sensitive": bool(sensitive) and kind != "separator",
        "action": action if kind == "action" else None,
        # A submenu's info rows; empty for every other kind.
        "children": children if kind == "submenu" else [],
    }


def _empty_rows():
    return collections.OrderedDict((key, _row(key)) for key, _ in SLOTS)


def _show(rows, key, label, action=None, sensitive=True):
    if label:
        rows[key] = _row(key, label, True, sensitive, action)


def _show_submenu(rows, key, label, children):
    """Show a submenu of info rows; a submenu with no rows stays hidden."""
    children = [child for child in children if child]
    if label and children:
        rows[key] = _row(key, label, True, children=children)


def _place_separators(rows):
    """Show a separator only between two visible groups, never twice in a row."""
    seen_item = False
    pending = None
    for key, row in rows.items():
        if row["kind"] == "separator":
            row["visible"] = False
            if seen_item:
                pending = row
            continue
        if row["visible"]:
            if pending is not None:
                pending["visible"] = True
                pending = None
                seen_item = False
            seen_item = True


def _context(context):
    defaults = {
        "now_mono": None,
        "reconnect_at": None,
        "check_requested": False,
        "demo": None,
        "error": None,
        "stop_failed": False,
    }
    if isinstance(context, dict):
        for key in defaults:
            if key in context:
                defaults[key] = context[key]
    return defaults


def _coerce_state(state):
    if not isinstance(state, dict) or not sanitize_label(state.get("headline")):
        return None
    result = {
        "id": state.get("id") if isinstance(state.get("id"), str) else "status_unavailable",
        "icon": state.get("icon") if state.get("icon") in ICONS else icloud_status.IDLE_ICON,
        "attention": state.get("attention") is True,
        "headline": state["headline"],
        "detail": state.get("detail") if isinstance(state.get("detail"), str) else None,
        "trusted": state.get("trusted") is True,
        "reason": state.get("reason") if isinstance(state.get("reason"), str) else None,
        "count": state.get("count") if _is_number(state.get("count")) else None,
    }
    return result


def _primary_actions(state, snapshot, now, context):
    """Return (actions, second line override) for the rows under the headline."""
    sid, reason = state["id"], state["reason"]
    if sid == "sign_in":
        if reason == "terms_required":
            return ["accept_terms"], None
        if reason == "server_error":
            return ["reconnect"], None
        if reason == "session_expired":
            reconnect_at = context["reconnect_at"]
            started_at = snapshot["started_at"] if snapshot else None
            if (
                isinstance(reconnect_at, (int, float))
                and 0 <= now - reconnect_at <= RECONNECT_ESCALATION_SECONDS
                and started_at is not None
                and started_at >= reconnect_at
            ):
                return ["sign_in", "reconnect"], RECONNECT_FAILED
            return ["reconnect", "sign_in"], None
        return ["sign_in"], None
    if sid == "offline" and reason == "offline_at_startup":
        return ["reconnect"], None
    if sid in ("needs_restart", "download_stuck", "not_responding"):
        return ["restart"], None
    return [], None


def _second_line(state, snapshot, now):
    """Return the line under the headline and an optional extra detail row."""
    sid = state["id"]
    detail = state["detail"]
    if sid in _AUTH_LINE_STATES and state["trusted"] and snapshot is not None:
        crawl = snapshot["crawl"]
        if crawl["running"] and crawl["reason"] == "manual" and state["headline"] != icloud_status.CHECKING_HEADLINE:
            # The check line further down shows the progress of your check.
            snapshot = dict(snapshot, crawl=dict(crawl, running=False))
        return icloud_status.auth_line(snapshot, now, state["headline"]), None
    if sid == "sign_in" and state["reason"] == "session_expired" and snapshot is not None:
        since = format_since(snapshot["auth"]["since"], now)
        if since and detail:
            text = detail.rstrip(".")
            return "Since %s \u00b7 %s" % (since, text[:1].lower() + text[1:]), None
    if sid == "stopped" and detail and detail != "The iCloud Drive folder isn't available.":
        # Stopped after the stop timed out: say so under the usual line.
        return "The iCloud Drive folder isn't available.", detail
    return detail, None


def _folder_progress(crawl):
    """Return "340 of ~2,030 folders" (the total is the last check's) or "340 folders so far"."""
    scanned = crawl["folders_scanned"] or 0
    total = crawl["last"]["folders"] if crawl["last"] else None
    if total:
        return "%s of ~%s folders" % (icloud_status.format_count(scanned), icloud_status.format_count(total))
    return "%s so far" % icloud_status._plural(scanned, "folder")


def _check_now(state, snapshot, context):
    """Return (visible, label, sensitive) for Check iCloud for Changes Now.

    While your check runs it is greyed; the check line above shows its progress.
    """
    if not state["trusted"] or snapshot is None:
        return False, None, False
    if "refresh-signal" not in snapshot["capabilities"]:
        return False, None, False
    if snapshot["auth"]["state"] == "signed_out" or snapshot["phase"] != "running":
        return False, None, False
    crawl = snapshot["crawl"]
    if (crawl["running"] and crawl["reason"] == "manual") or crawl["manual_pending"] or context["check_requested"]:
        return True, CHECKING_LABEL, False
    return True, ACTION_LABELS["check_now"], True


def build_view(state, snapshot, unit, now, context=None):
    """Return what the menu bar icon shows. Never raises.

    *state* is derive_state()'s result for *snapshot* (status.json's content
    or None) and *unit* (icloud.service's properties or None); *now* is
    time.time(). *context* holds what only the tray knows: reconnect_at (when
    you last chose Reconnect), check_requested (a check you asked for that the
    driver hasn't reported yet), demo ({"name", "index", "total"} in demo
    mode) and error (set after repeated tray errors).

    Returns a dict: icon, attention, status ("Active" or "NeedsAttention"),
    title, accessible_name, state_id and rows, an ordered dict of slot key ->
    {key, kind, label, visible, sensitive, action, children}; children are a
    submenu's row labels.
    """
    try:
        return _build_view(state, snapshot, unit, now, _context(context))
    except Exception:
        return error_view(context)


def _build_view(state, snapshot, unit, now, context):
    now = time.time() if not isinstance(now, (int, float)) or isinstance(now, bool) else now
    state = _coerce_state(state)
    if state is None:
        return error_view(context)
    snapshot = icloud_status.coerce_snapshot(snapshot) if snapshot is not None else None
    if not state["trusted"]:
        snapshot_details = None
    else:
        snapshot_details = snapshot
    unit = icloud_status.coerce_unit(unit)
    sid = state["id"]
    rows = _empty_rows()

    _show(rows, "headline", state["headline"])
    primaries, line2_override = _primary_actions(state, snapshot_details, now, context)
    line2, extra = _second_line(state, snapshot_details, now)
    _show(rows, "line2", line2_override or line2)
    _show(rows, "detail1", extra)
    if context["error"]:
        _show(rows, "detail2", ERROR_HEADLINE)
    elif context["stop_failed"]:
        _show(rows, "detail2", STOP_FAILED)

    active_state = unit["ActiveState"] if unit is not None else None
    service_running = unit is None or active_state in _RUNNING_ACTIVE_STATES
    can_control = sid not in ("not_set_up", "signing_in")
    restart_shown_above = False
    shown = 0
    for action in primaries:
        if action in ("reconnect", "restart") and not (service_running and can_control):
            continue
        shown += 1
        _show(rows, "primary%d" % shown, ACTION_LABELS[action], action)
        if action in ("reconnect", "restart"):
            restart_shown_above = True

    if sid == "stopped":
        # The last run's file is all there is: its activity and unsent changes.
        _last_known_rows(rows, snapshot, now)
    elif sid in _FILE_ROW_STATES and snapshot_details is not None:
        _file_rows(rows, sid, snapshot_details, now, context)

    if sid not in _NO_FOLDER_STATES:
        mounted = bool(snapshot_details and snapshot_details["mounted"] and snapshot_details["mountpoint"])
        _show(rows, "open_folder", ACTION_LABELS["open_folder"], "open_folder", sensitive=mounted)
    visible, label, sensitive = _check_now(state, snapshot_details, context)
    if visible:
        _show(rows, "check_now", label, "check_now", sensitive=sensitive)
    if sid != "not_set_up":
        _show(rows, "view_log", ACTION_LABELS["view_log"], "view_log")
    if can_control:
        if active_state in ("inactive", "failed", "deactivating"):
            _show(rows, "restart", ACTION_LABELS["start"], "start")
        elif not restart_shown_above:
            _show(rows, "restart", ACTION_LABELS["restart"], "restart")
    _show(rows, "quit", ACTION_LABELS["quit"], "quit")

    demo = context["demo"]
    if isinstance(demo, dict) and isinstance(demo.get("name"), str):
        text = "Demo: %s" % demo["name"]
        if isinstance(demo.get("index"), int) and isinstance(demo.get("total"), int):
            text += " (%d of %d)" % (demo["index"] + 1, demo["total"])
        _show(rows, "demo_info", text + " \u00b7 clicks do nothing")
        _show(rows, "demo_next", ACTION_LABELS["demo_next"], "demo_next")

    _place_separators(rows)
    return _view(state["icon"], state["attention"], state["headline"], sid, rows)


def _view(icon, attention, headline, state_id, rows):
    return {
        "icon": icon,
        "attention": attention,
        "status": "NeedsAttention" if attention else "Active",
        "title": TITLE,
        "accessible_name": sanitize_label(headline),
        "state_id": state_id,
        "rows": rows,
    }


def error_view(context=None):
    """The view shown when the status couldn't be worked out at all."""
    rows = _empty_rows()
    _show(rows, "headline", ERROR_HEADLINE)
    _show(rows, "view_log", ACTION_LABELS["view_log"], "view_log")
    _show(rows, "quit", ACTION_LABELS["quit"], "quit")
    _place_separators(rows)
    return _view(icloud_status.WARNING_ICON, False, ERROR_HEADLINE, "tray_error", rows)


def visible_labels(view):
    """Return the visible rows' labels, with "--" for separators (for tests and logs).

    A submenu is its label plus SUBMENU_MARK, followed by its rows indented by
    four spaces.
    """
    labels = []
    for row in view["rows"].values():
        if not row["visible"]:
            continue
        if row["kind"] == "separator":
            labels.append("--")
        elif row["kind"] == "submenu":
            labels.append(row["label"] + SUBMENU_MARK)
            labels.extend("    " + child for child in row["children"])
        else:
            labels.append(row["label"])
    return labels


# -- Files being synced, Problems and Activity -------------------------------------------
#
# Every row here is information only: opening a file from the menu would start
# a download (and a thumbnailer), so none can be clicked.


def _name(path, limit=48):
    """Return a path's file name, safe to show, or "a file"."""
    if not isinstance(path, str) or not path.rstrip("/"):
        return "a file"
    name = icloud_status.strip_controls(os.path.basename(path.rstrip("/")))
    return icloud_status.shorten_middle(name, limit) or "a file"


def _folder(path):
    """Return the folder holding *path* as shown in rows; the top level is "iCloud Drive"."""
    parent = os.path.dirname(path.rstrip("/")).strip("/") if isinstance(path, str) else ""
    if not parent:
        return "iCloud Drive"
    return icloud_status.shorten_middle(icloud_status.strip_controls(parent), 48)


_ARROWS = {"download": "\u2193", "upload": "\u2191", "folder": "\u2191", "delete": "\u2715"}


def transfer_label(entry, transfers, now):
    """Return a transfer row: active with its duration, or waiting and why."""
    if entry["state"] == "active":
        line = icloud_status.transfer_line(entry, now)
        if entry["kind"] == "download" and entry["cause"] in ("open", "revalidate"):
            line += " \u00b7 an app is waiting for this file"
        return line
    line = "%s %s" % (_ARROWS.get(entry["kind"], "\u2193"), icloud_status.file_label(entry["path"]))
    if entry["cause"] in ("open", "revalidate"):
        line += " \u00b7 an app is waiting for this file"
    started = entry["started_at"]
    waited = now - started if started is not None else None
    if waited is None or waited < WAITING_EXPLAIN_SECONDS:
        if entry["cause"] not in ("open", "revalidate"):
            line += " \u00b7 waiting"
        return line
    # Downloads run one at a time: say which one this waits behind.
    blocker = None
    for other in transfers:
        if other is not entry and other["state"] == "active" and other["kind"] == entry["kind"]:
            blocker = other
            break
    # Seconds for the first two minutes: "75 s" says more than "1 min".
    waited_text = "%d s" % waited if waited < 120 else icloud_status.format_duration(waited)
    line += " \u00b7 waiting %s" % waited_text
    if blocker is not None:
        line += " behind %s" % _name(blocker["path"], 32)
    return line


def _queue_text(snapshot):
    """Return the queue line. Changes already listed under Problems aren't counted again."""
    queue_info = snapshot["queue"]
    listed = sum(
        1 for row in snapshot["problems"]
        if row["op"] in ("upload", "folder", "delete") and row["category"] != "blocked"
    )
    hidden = (queue_info["uploads_blocked"] or 0) + listed
    return icloud_status.queue_line(dict(snapshot, queue=dict(queue_info, uploads_blocked=hidden)))


def _check_line(snapshot, context):
    """Return the line for a check you asked for (scheduled checks show on line 2)."""
    crawl = snapshot["crawl"]
    if crawl["running"] and crawl["reason"] == "manual":
        return "Checking iCloud for changes (you asked): %s" % _folder_progress(crawl)
    if crawl["manual_pending"] or context["check_requested"]:
        return "Checking iCloud for changes (you asked)\u2026"
    return None


def folder_check_label(check, now):
    """Return the line for the folder opened last: being checked, or when it was."""
    if check is None or (check["state"] != "checking" and not 0 <= now - check["at"] < FOLDER_CHECK_SECONDS):
        return None
    name = _name(check["path"]) if check["path"].strip("/") else TITLE
    if check["count"] > 1:
        name += " and %s" % icloud_status._plural(check["count"] - 1, "other opened folder")
    if check["state"] == "checking":
        return "Checking %s\u2026" % name
    verb = "Checked" if check["state"] == "checked" else "Couldn't check"
    return "%s %s \u00b7 %s" % (verb, name, format_ago(check["at"], now))


def problem_label(row, now):
    """Return a Problems row: what failed, why, how often since when, and for uploads that your copy is safe."""
    line = icloud_status.problem_line(row, now)
    if row["category"] == "blocked":
        return line
    since = format_since(row["first_at"], now) if row["count"] > 1 else None
    if since:
        line += " since %s" % since
    if row["op"] == "upload":
        line += " \u00b7 your copy is safe"
    return line


def _problem_rows(snapshot, now):
    problems = snapshot["problems"]
    children = [problem_label(row, now) for row in problems[:PROBLEM_ROWS]]
    more = snapshot["problems_total"] - len(children)
    if more > 0:
        children.append("%s more" % icloud_status.format_count(more))
    return "Problems (%s)" % icloud_status.format_count(snapshot["problems_total"]), children


def _activity_ago(at, now):
    """Return "just now", "4 min ago", "2 h ago", then "at 14:02" or "on Dec 10"."""
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    age = now - at
    if 3600 <= age < ACTIVITY_HOURS_AGO_SECONDS:
        return "%d h ago" % (age // 3600)
    return format_ago(at, now)


def activity_label(entry, now):
    """Return a finished Activity row: an arrow, what happened to which file, and when."""
    op, path = entry["op"], entry["path"]
    label = icloud_status.file_label(path)
    count = entry["count"] or 0
    if op == "uploaded":
        text = "\u2191 Uploaded %s" % label
    elif op == "downloaded" and count > 1:
        text = "\u2193 Downloaded %s files \u2014 latest %s" % (icloud_status.format_count(count), _name(path))
    elif op == "downloaded":
        text = "\u2193 Downloaded %s" % label
    elif op == "refreshed_on_open":
        text = "\u2193 Got the newest %s when it was opened" % label
    elif op == "deleted":
        text = "\u2715 Deleted %s" % label
    elif op == "moved":
        text = "\u2192 Moved %s" % _name(path)
        if entry["to"]:
            text += " to %s" % _folder(entry["to"])
    elif op == "renamed":
        text = "\u2192 Renamed %s" % _name(path)
        if entry["to"]:
            text += " to %s" % icloud_status.file_label(entry["to"])
    elif op == "folder_created":
        text = "\u2191 Created folder %s" % label
    elif op == "conflict":
        text = "\u26a0 Changed in two places: %s \u00b7 your version was kept as a copy" % label
    elif op == "remote_changes":
        what = entry["detail"] or icloud_status._plural(count, "change")
        text = "From iCloud: %s" % icloud_status.strip_controls(what)
        samples = [_name("/" + name, 32) for name in entry["sample"] if name]
        if samples:
            if count > len(samples):
                samples.append("\u2026")
            text += " (%s)" % ", ".join(samples)
    else:
        return None
    ago = _activity_ago(entry["at"], now)
    return text + (" \u00b7 " + ago if ago else "")


def _show_activity(rows, snapshot, now, in_progress=True):
    """Fill the Activity rows: files in progress first, then what finished, newest first.

    All Activity appears when the menu itself doesn't show everything.
    """
    transfers = sorted(snapshot["transfers"], key=lambda entry: entry["state"] != "active") if in_progress else []
    current = [
        (IN_PROGRESS if entry["state"] == "active" else "") + transfer_label(entry, transfers, now)
        for entry in transfers
    ]
    more = snapshot["transfers_total"] - len(transfers) if in_progress else 0
    finished = [label for label in (activity_label(entry, now) for entry in snapshot["activity"]) if label]
    if not current and not finished:
        return
    _show(rows, "activity_title", ACTIVITY_LABEL)
    for index, label in enumerate(current[:TRANSFER_ROWS]):
        _show(rows, "transfer%d" % (index + 1), label)
    room = ACTIVITY_ROWS - min(len(current), TRANSFER_ROWS)
    for index, label in enumerate(finished[:room]):
        _show(rows, "recent%d" % (index + 1), label)
    if more > 0 or len(current) > TRANSFER_ROWS or len(finished) > room:
        if more > 0:
            current.append("%s more waiting" % icloud_status.format_count(more))
        _show_submenu(rows, "activity", ALL_ACTIVITY_LABEL, current + finished)


def _file_rows(rows, sid, snapshot, now, context):
    """Fill the queue, check, Problems and Activity slots."""
    per_file = sid not in _GLOBAL_CONDITION_STATES
    if per_file and snapshot["problems"]:
        _show_submenu(rows, "problems", *_problem_rows(snapshot, now))
    _show(rows, "queue", _queue_text(snapshot))
    if rows["headline"]["label"] != icloud_status.CHECKING_HEADLINE:
        _show(rows, "check", _check_line(snapshot, context))
    if per_file:
        _show(rows, "folder_check", folder_check_label(snapshot["folder_check"], now))
    failures = snapshot["suppressed_open_failures"]
    if failures:
        _show(rows, "open_failures", "Couldn't open %s that %s downloaded yet" % (
            icloud_status._plural(failures, "file"), "isn't" if failures == 1 else "aren't"))
    _show_activity(rows, snapshot, now, in_progress=per_file)


def _last_known_rows(rows, snapshot, now):
    """Fill the stopped menu from the last run's status file, if there is one."""
    if snapshot is None:
        return
    pending = snapshot["queue"]["uploads_pending"]
    if pending:
        changes = icloud_status._plural(pending, "change")
        if snapshot["config"]["auto_sync"] is False:
            text = "%s %s uploaded" % (changes, "isn't" if pending == 1 else "aren't")
        else:
            text = "%s will upload when it starts" % changes
        as_of = format_since(snapshot["updated_at"], now)
        _show(rows, "queue", text + (" (as of %s)" % as_of if as_of else ""))
    _show_activity(rows, snapshot, now, in_progress=False)


# -- Notifications -----------------------------------------------------------------------
#
# v1 notifies only about sign-in and service problems; everything else shows in
# the icon alone. Each category has one notification at a time, which a newer
# one replaces and which is withdrawn once the problem is gone. tray.py sends
# what NotificationPolicy.update() returns.

NOTIFY_CATEGORIES = ("service", "sign_in")  # also the order in which two due at once go out
NOTIFY_TIMINGS = {
    # Nothing for this long after the icon starts (the state settles at login) ...
    "startup_quiet": 120,
    # ... except sign-in problems, which may come sooner.
    "sign_in_startup_quiet": 20,
    # At most one new notification this often.
    "gap": 30,
    # Nothing that becomes due this soon after you chose an action in the menu
    # or a notification: you are already dealing with it.
    "action_quiet": 180,
    # Any later success clears an expired session, so wait this long first.
    "session_expired_after": 60,
    "not_responding_after": 120,
    # Started offline: only once the network is back and it has lasted this long.
    "started_offline_after": 120,
}
# Demo mode shows a scenario's notification right away.
DEMO_NOTIFY_TIMINGS = dict((key, 0) for key in NOTIFY_TIMINGS)
NOTIFY_URGENCY = 1  # normal: critical would bypass Do Not Disturb and never time out
NOTIFY_BUTTONS = {
    "reconnect": "Reconnect",
    "sign_in": "Sign In Again…",
    "accept_terms": "Review and Accept…",
    "view_log": "View Log…",
    "restart": "Restart",
    "start": "Start",
}
# What a notification button does is what the menu row with the same action
# does; these change the service, so they start the action_quiet time.
SERVICE_ACTIONS = ("reconnect", "restart", "start", "sign_in", "accept_terms")
_SIGN_IN_BUTTONS = ("sign_in",)
# (category, kind) -> (title, body, buttons). Kinds missing here never notify.
NOTIFICATIONS = {
    ("sign_in", "session_expired"): (
        "iCloud session expired",
        "Downloaded files still open; nothing syncs until iCloud Drive reconnects.",
        ("reconnect", "sign_in"),
    ),
    ("sign_in", "reauth_required"): (
        "iCloud Drive is read-only",
        "It started without a valid iCloud session. Sign in to sync again.",
        _SIGN_IN_BUTTONS,
    ),
    ("sign_in", "terms_required"): (
        "Apple updated the iCloud terms", "Accept them to keep iCloud Drive syncing.", ("accept_terms",),
    ),
    ("sign_in", "bad_credentials"): (
        "Apple ID or password not accepted", "Run ./icloudctl configure, then sign in again.", _SIGN_IN_BUTTONS,
    ),
    ("sign_in", "account_locked"): (
        "Your Apple Account is locked", "Unlock it at iforgot.apple.com, then sign in again.", _SIGN_IN_BUTTONS,
    ),
    ("sign_in", "offline_at_startup"): (
        "iCloud Drive started offline",
        "The network is back. Reconnect to sync; until then the folder is read-only.",
        ("reconnect",),
    ),
    ("service", "keeps_stopping"): (
        "iCloud Drive keeps stopping",
        "It exited with an error {times} in 10 minutes.{folder}",
        ("view_log", "restart"),
    ),
    ("service", "failed"): (
        "iCloud Drive stopped with an error", "It won't restart by itself{exit_code}.", ("view_log", "start"),
    ),
    ("service", "not_responding"): (
        "iCloud Drive isn't responding", "Opening files in the iCloud Drive folder may hang.", ("restart",),
    ),
    ("service", "needs_restart"): (
        "iCloud Drive needs a restart", "Its program files were moved or changed while it was running.",
        ("restart",),
    ),
}
NOTIFICATIONS[("sign_in", "unknown")] = NOTIFICATIONS[("sign_in", "reauth_required")]

# The state can't tell whether the problem is still there (the driver is
# stopped or restarting, say): the episode stays as it is.
_UNKNOWN = "unknown-now"
# States whose menu has none of a sign-in notification's buttons (Reconnect,
# Sign In Again...): the notification is withdrawn, but the episode stays, so
# it goes out again only if the problem is still there once the driver runs.
_SIGN_IN_BUTTONS_UNAVAILABLE = ("stopped", "failed", "not_set_up", "starting", "restarting")
# Unit states in which the iCloud Drive folder may be mounted.
_UNIT_RUNNING = ("active", "reloading")


def _sign_in_kind(state, snapshot):
    sid = state["id"]
    if sid == "sign_in":
        return state["reason"] or "unknown"
    if sid == "offline" and state["reason"] == "offline_at_startup":
        return "offline_at_startup"
    if not state["trusted"] or sid in ("needs_restart", "starting"):
        return _UNKNOWN
    if snapshot is not None and snapshot["auth"]["state"] in ("expired", "signed_out"):
        return _UNKNOWN  # still signed out, behind a state that comes first (disk full)
    return None


def _service_kind(state, unit):
    sid = state["id"]
    if sid == "failed":
        # Stops you asked for end in success; a stop that took too long, in timeout.
        if unit is not None and unit["Result"] in ("success", "timeout"):
            return None
        return "failed"
    if sid in ("keeps_stopping", "not_responding", "needs_restart"):
        return sid
    return None


def notification_body(command, actions_supported=True):
    """Return a notification's body; without buttons it names the menu items instead."""
    body = command["body"]
    if actions_supported or not command["actions"]:
        return body
    labels = [label for _, label in command["actions"]]
    return "%s In the iCloud Drive menu, choose %s." % (body, " or ".join(labels))


class _Episode:
    def __init__(self, kind, since_mono):
        self.kind = kind
        self.since_mono = since_mono
        # Sent, or dropped because it came up right after one of your actions.
        self.done = False
        # Its notification was withdrawn while its buttons couldn't run.
        self.withdrawn = False


class NotificationPolicy:
    """Decides when the tray shows or withdraws a notification. Pure; never raises.

    Call update() after every refresh with the state the icon shows. It
    returns commands for tray.py, in order:
      {"op": "notify", "category", "kind", "title", "body", "icon", "actions": [(action, label), ...]}
      {"op": "close", "category"}
    A notify replaces the category's earlier notification.

    The rules: a notification goes out once per episode (a problem of one
    kind that lasts), on the change into it, or once when the icon starts
    (at login) while the problem is still there. Nothing goes out in the
    first startup_quiet seconds (sign_in_startup_quiet for sign-in), more
    often than every gap seconds, or for an episode that becomes due within
    action_quiet seconds of your last action. An expired session must last
    session_expired_after seconds, a driver that doesn't respond
    not_responding_after, and a start without network started_offline_after
    with the network back, and "keeps stopping" goes out only while the
    driver is down. Stops you asked for never notify. When the problem is
    gone the notification is withdrawn; there is no "fixed" message. A
    sign-in notification is also withdrawn while the service is stopped,
    failed, starting or restarting (its buttons can't run then), and goes
    out again only if the problem is still there once the driver runs.
    """

    def __init__(self, start_mono, timings=None):
        self.start_mono = start_mono
        self.timings = dict(NOTIFY_TIMINGS)
        if timings:
            self.timings.update(timings)
        self.episodes = dict((category, None) for category in NOTIFY_CATEGORIES)
        # The episode whose notification is up, per category.
        self.shown = dict((category, None) for category in NOTIFY_CATEGORIES)
        self.last_sent_mono = None
        self.last_action_mono = None

    def note_action(self, now_mono):
        """You chose an action that changes the service (see SERVICE_ACTIONS)."""
        self.last_action_mono = now_mono

    def update(self, state, snapshot, unit, now_mono, now, network_available=None):
        """Return the commands for this refresh (see the class docstring).

        *state* is derive_state()'s result, *snapshot* and *unit* what it was
        derived from, *now_mono* time.monotonic(), *now* time.time(), and
        *network_available* what Gio.NetworkMonitor says (None: unknown).
        """
        try:
            return self._update(state, snapshot, unit, now_mono, now, network_available)
        except Exception:
            return []

    def _update(self, state, snapshot, unit, now_mono, now, network_available):
        state = _coerce_state(state)
        if state is None or not _is_number(now_mono) or not _is_number(now):
            return []
        snapshot = icloud_status.coerce_snapshot(snapshot) if snapshot is not None else None
        unit = icloud_status.coerce_unit(unit)
        kinds = {"sign_in": _sign_in_kind(state, snapshot), "service": _service_kind(state, unit)}
        commands = []
        for category in NOTIFY_CATEGORIES:
            kind = kinds[category]
            episode = self.episodes[category]
            if kind == _UNKNOWN:
                if category == "sign_in" and state["id"] in _SIGN_IN_BUTTONS_UNAVAILABLE:
                    if self.shown[category] is not None and self.shown[category] is episode:
                        episode.withdrawn = True
                    self._withdraw(category, commands)
                continue
            if kind is None:
                self.episodes[category] = None
                self._withdraw(category, commands)
                continue
            if episode is None or episode.kind != kind:
                episode = self.episodes[category] = _Episode(kind, now_mono)
                if (category, kind) not in NOTIFICATIONS:
                    episode.done = True
            elif episode.withdrawn:
                # Still there now that the driver runs again: it may go out again.
                episode.withdrawn = False
                episode.done = False
            if not episode.done and self._due(
                category, episode, state, snapshot, unit, now_mono, now, network_available
            ):
                command = self._decide(category, episode, state, unit, now_mono)
                if command is not None:
                    commands.append(command)
                    continue
            if self.shown[category] is not episode:
                # Up for an earlier kind of problem, which is over.
                self._withdraw(category, commands)
        return commands

    def _withdraw(self, category, commands):
        if self.shown[category] is not None:
            self.shown[category] = None
            commands.append({"op": "close", "category": category})

    def _due(self, category, episode, state, snapshot, unit, now_mono, now, network_available):
        """True once the problem has lasted long enough to be worth a notification."""
        lasted = now_mono - episode.since_mono
        kind, timings = episode.kind, self.timings
        if kind == "keeps_stopping":
            # The state lasts 10 minutes after the last restart; say it only
            # while the driver is down (or crashing) again.
            return unit is not None and unit["ActiveState"] not in _UNIT_RUNNING
        if kind in ("session_expired", "offline_at_startup"):
            since = snapshot["auth"]["since"] if snapshot is not None else None
            if since is not None and since <= now:
                lasted = max(lasted, now - since)
            if kind == "session_expired":
                return lasted >= timings["session_expired_after"]
            return network_available is True and lasted >= timings["started_offline_after"]
        if kind == "not_responding":
            heartbeat = snapshot["heartbeat_mono"] if snapshot is not None else None
            if heartbeat is not None:
                lasted = max(lasted, now_mono - heartbeat - icloud_status.TRUST_HEARTBEAT_SECONDS)
            return lasted >= timings["not_responding_after"]
        return True

    def _decide(self, category, episode, state, unit, now_mono):
        """Return the notify command if it may go out now; None to wait or after dropping it."""
        quiet = self.timings["sign_in_startup_quiet" if category == "sign_in" else "startup_quiet"]
        if now_mono - self.start_mono < quiet:
            return None
        if self.last_action_mono is not None and 0 <= now_mono - self.last_action_mono < self.timings["action_quiet"]:
            episode.done = True
            return None
        if self.last_sent_mono is not None and now_mono - self.last_sent_mono < self.timings["gap"]:
            return None
        command = self._command(category, episode.kind, state, unit)
        episode.done = True
        self.last_sent_mono = now_mono
        self.shown[category] = episode
        return command

    def _command(self, category, kind, state, unit):
        title, body, buttons = NOTIFICATIONS[(category, kind)]
        exit_status = unit["ExecMainStatus"] if unit is not None else None
        count = int(state["count"]) if state["count"] else 0
        down = unit is None or unit["ActiveState"] not in _UNIT_RUNNING
        body = body.format(
            times=icloud_status._plural(count, "time") if count > 1 else "several times",
            exit_code=" (exit code %d)" % exit_status if exit_status else "",
            folder=" The iCloud Drive folder isn't available." if down else "",
        )
        return {
            "op": "notify",
            "category": category,
            "kind": kind,
            "title": title,
            "body": body,
            "icon": state["icon"],
            "actions": [(action, NOTIFY_BUTTONS[action]) for action in buttons],
        }


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# -- Demo mode -------------------------------------------------------------------------
#
# 'tray.py --demo NAME' shows these instead of the real status. Most are the
# status_fixtures scenarios; the others add what only the tray knows.

_EXTRA_DEMOS = collections.OrderedDict([
    # You chose Reconnect 2 minutes ago and the restarted driver is still expired.
    ("reconnect-didnt-help", ("session-expired", {"started_at": -60}, {"reconnect_at": -120})),
])
DEMO_SCENARIOS = tuple(status_fixtures.scenarios(0.0, 0.0).keys()) + tuple(_EXTRA_DEMOS.keys())


def demo_inputs(name, now, now_mono):
    """Return (state, snapshot, unit, context) for demo scenario *name* at *now*.

    The scenario is rebuilt from its fixture on every call, so its times stay
    relative to *now* and its heartbeat stays fresh.
    """
    snapshot_changes, context = {}, {}
    fixture = name
    if name in _EXTRA_DEMOS:
        fixture, snapshot_changes, relative_context = _EXTRA_DEMOS[name]
        context = {key: now + value for key, value in relative_context.items()}
    scenario = status_fixtures.scenarios(now, now_mono)[fixture]
    if snapshot_changes and scenario["snapshot"] is not None:
        for key, value in snapshot_changes.items():
            scenario["snapshot"][key] = now + value
    state = status_fixtures.derive(scenario, now=now, now_mono=now_mono)
    return state, scenario["snapshot"], scenario["unit"], context


# -- Install hints -------------------------------------------------------------------------


def parse_os_release(text):
    """Return /etc/os-release's KEY=value pairs as a dict (quotes removed)."""
    result = {}
    for line in (text or "").splitlines():
        key, sep, value = line.strip().partition("=")
        if not sep or not key or key.startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key] = value
    return result


_INSTALL_LINES = (
    (("ubuntu", "debian"), "sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1"),
    (("fedora", "rhel", "centos"), "sudo dnf install python3-gobject gtk3 libayatana-appindicator-gtk3"),
    (("arch",), "sudo pacman -S python-gobject gtk3 libayatana-appindicator"),
    (("opensuse", "suse"), "sudo zypper install python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0 "
                           "typelib-1_0-AyatanaAppIndicator3-0_1"),
)


def install_hint(os_release):
    """Return the command that installs the status icon's dependencies here."""
    info = os_release if isinstance(os_release, dict) else {}
    ids = [info.get("ID", "")] + info.get("ID_LIKE", "").split()
    for wanted, line in _INSTALL_LINES:
        for distro_id in ids:
            if any(distro_id == name or distro_id.startswith(name + "-") for name in wanted):
                return line
    return ("Install PyGObject (python3-gi), GTK 3 and the AyatanaAppIndicator3 (or AppIndicator3) "
            "typelib from your distribution's packages.")
