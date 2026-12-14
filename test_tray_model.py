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


# Every demo state's icon, SNI status and visible menu ("--" is a separator; a
# submenu is "Label \u25b8" followed by its rows indented by four spaces), at
# NOW. These are the plan's menus A to E, with the fixtures' times and counts.
EXPECTED_MENUS = {
    'not-set-up': ('dialog-error', 'NeedsAttention', [
        "iCloud Drive isn't set up",
        'Run ./icloudctl quickstart in a terminal.',
        '--',
        'Quit iCloud Sync',
    ]),
    'signing-in': ('emblem-synchronizing', 'Active', [
        'Signing in\u2026 finish in the terminal',
        "iCloud Drive is stopped while you sign in and starts again when you're done.",
        '--',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
    ]),
    'keeps-stopping': ('dialog-error', 'NeedsAttention', [
        'iCloud Drive keeps stopping',
        'It restarted 2 times in 10 minutes (exit code 1).',
        '--',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'restarting': ('dialog-warning', 'Active', [
        'Restarting after an error\u2026',
        'It stopped (exit code 1) and restarts on its own.',
        '--',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'failed': ('dialog-error', 'NeedsAttention', [
        'iCloud Drive stopped with an error',
        "It won't restart by itself (exit code 1).",
        '--',
        'View Log\u2026',
        'Start iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'stopped': ('media-playback-pause', 'Active', [
        'iCloud Drive is stopped',
        "The iCloud Drive folder isn't available.",
        '--',
        '3 changes will upload when it starts (as of 14:07)',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'View Log\u2026',
        'Start iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'stopped-after-timeout': ('media-playback-pause', 'Active', [
        'iCloud Drive is stopped',
        "The iCloud Drive folder isn't available.",
        'It took too long to stop and was ended.',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'View Log\u2026',
        'Start iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'starting': ('emblem-synchronizing', 'Active', [
        'Starting\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'waiting-for-network': ('emblem-synchronizing', 'Active', [
        'Starting\u2026',
        'Waiting for the network (attempt 3)\u2026',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'first-crawl': ('emblem-synchronizing', 'Active', [
        'Starting\u2026',
        'Getting your file list from iCloud: 412 folders so far',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'status-unavailable': ('weather-overcast', 'Active', [
        'iCloud Drive is running',
        'Detailed status is off (status\u02cdfile: false) or not supported by this version.',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'not-responding': ('dialog-error', 'NeedsAttention', [
        "iCloud Drive isn't responding",
        'No status update for over 30 s; opening files may hang.',
        'Restart iCloud Drive',
        '--',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
    ]),
    'needs-restart': ('dialog-error', 'NeedsAttention', [
        'iCloud Drive needs a restart',
        'Its program files were moved or changed while it was running.',
        'Restart iCloud Drive',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
    ]),
    'session-expired': ('dialog-warning', 'NeedsAttention', [
        'iCloud session expired',
        'Since 14:02 \xb7 downloaded files still open; edits stay on this computer',
        'Reconnect (restarts iCloud Drive; usually fixes this)',
        'Sign In Again\u2026',
        '--',
        '3 changes waiting to upload',
        "Couldn't open 2 files that aren't downloaded yet",
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
    ]),
    'sign-in-required': ('dialog-warning', 'NeedsAttention', [
        'iCloud sign-in required',
        'iCloud Drive started without a valid session; the folder is read-only.',
        'Sign In Again\u2026',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'terms-changed': ('dialog-warning', 'NeedsAttention', [
        "Apple's iCloud terms changed",
        'Accept the updated terms to keep syncing.',
        'Review and Accept Terms\u2026',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'bad-credentials': ('dialog-warning', 'NeedsAttention', [
        'Apple ID or password not accepted',
        'Fix it with ./icloudctl configure, then sign in again.',
        'Sign In Again\u2026',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'account-locked': ('dialog-warning', 'NeedsAttention', [
        'Your Apple Account is locked',
        'Unlock it at iforgot.apple.com, then sign in again.',
        'Sign In Again\u2026',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'started-offline': ('network-offline', 'Active', [
        'iCloud Drive started offline',
        "It couldn't reach iCloud at startup; the folder is read-only until it reconnects.",
        'Reconnect (restarts iCloud Drive; usually fixes this)',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
    ]),
    'offline': ('network-offline', 'Active', [
        "Can't reach iCloud \u2014 retrying",
        'Downloaded files still open; changes are queued.',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'disk-full': ('dialog-error', 'NeedsAttention', [
        "The disk holding iCloud Drive's cache is full",
        'Downloads and saves fail until space is freed (120 MB free).',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'icloud-errors': ('dialog-warning', 'Active', [
        'iCloud is responding with errors \u2014 retrying',
        'Transfers resume on their own.',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'throttled': ('dialog-warning', 'Active', [
        'iCloud is limiting requests \u2014 waiting',
        'It goes on with uploads in 8 min.',
        '--',
        '2 changes waiting to upload',
        'Problems (1) \u25b8',
        "    Couldn't upload budget.xlsx \u2014 Documents \xb7 iCloud is limiting requests \xb7 4 tries since 14:02 \xb7 your copy is safe",
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'download-stuck': ('dialog-warning', 'Active', [
        'A download is stuck',
        'big.mov \u2014 Videos has been downloading for 3 h 10 min; other downloads and file opens wait behind it.',
        'Restart iCloud Drive',
        '--',
        '4 downloads waiting',
        '--',
        'Activity',
        'In Progress \xb7 \u2193 Downloading big.mov \u2014 Videos \xb7 3 h 10 min',
        '\u2193 slides.key \u2014 Work \xb7 an app is waiting for this file \xb7 waiting 75 s behind big.mov',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'All Activity \u25b8',
        '    In Progress \xb7 \u2193 Downloading big.mov \u2014 Videos \xb7 3 h 10 min',
        '    \u2193 slides.key \u2014 Work \xb7 an app is waiting for this file \xb7 waiting 75 s behind big.mov',
        '    \u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '    \u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '    \u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        '    From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '    \u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
    ]),
    'problems': ('dialog-warning', 'Active', [
        "2 items can't sync",
        'Signed in \xb7 last checked 4 min ago',
        '--',
        'Problems (2) \u25b8',
        "    Couldn't upload Taxes 2025.pdf \u2014 Documents \xb7 iCloud server error (500) \xb7 12 tries since 13:27 \xb7 your copy is safe",
        "    Can't upload notes.md \u2014 Drafts \xb7 its folder isn't on iCloud yet",
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'syncing': ('emblem-synchronizing', 'Active', [
        'Syncing 107 items',
        'Signed in \xb7 last checked 14 min ago',
        '--',
        '105 downloads waiting \xb7 12 done \xb7 1 change waiting to upload',
        'Checking iCloud for changes (you asked): 340 of ~2,030 folders',
        'Problems (1) \u25b8',
        "    Couldn't download big.mov \u2014 Videos \xb7 iCloud didn't respond \xb7 4 tries since 14:10",
        '--',
        'Activity',
        'In Progress \xb7 \u2191 Uploading budget.xlsx \u2014 Documents/Finance \xb7 12 s',
        'In Progress \xb7 \u2193 Downloading IMG\u02cd0042.jpg \u2014 Photos/2025 \xb7 3 s',
        '\u2193 slides.key \u2014 Work \xb7 an app is waiting for this file',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        'All Activity \u25b8',
        '    In Progress \xb7 \u2191 Uploading budget.xlsx \u2014 Documents/Finance \xb7 12 s',
        '    In Progress \xb7 \u2193 Downloading IMG\u02cd0042.jpg \u2014 Photos/2025 \xb7 3 s',
        '    \u2193 slides.key \u2014 Work \xb7 an app is waiting for this file',
        '    \u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '    \u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '    \u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        '    From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '    \u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Checking for Changes\u2026',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'idle': ('weather-overcast', 'Active', [
        'iCloud Drive is up to date',
        'Signed in \xb7 last checked 4 min ago',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'idle-checking': ('weather-overcast', 'Active', [
        'Checking iCloud for changes\u2026',
        'Signed in \xb7 checked 1,204 of ~2,030 folders',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'auto-sync-off': ('weather-overcast', 'Active', [
        "3 changes aren't uploaded",
        'Automatic sync is off \xb7 3 changes upload when you check iCloud for changes',
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'partial-check': ('weather-overcast', 'Active', [
        'iCloud Drive is up to date',
        "Last check incomplete: 81 folders couldn't be listed \xb7 will retry in 5 min",
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        'Restart iCloud Drive',
        '--',
        'Quit iCloud Sync',
    ]),
    'reconnect-didnt-help': ('dialog-warning', 'NeedsAttention', [
        'iCloud session expired',
        "Reconnecting didn't help \u2014 sign in again.",
        'Sign In Again\u2026',
        'Reconnect (restarts iCloud Drive; usually fixes this)',
        '--',
        '3 changes waiting to upload',
        "Couldn't open 2 files that aren't downloaded yet",
        '--',
        'Activity',
        '\u2191 Uploaded report.pdf \u2014 Documents \xb7 2 min ago',
        '\u2193 Downloaded 12 files \u2014 latest IMG\u02cd0042.jpg \xb7 9 min ago',
        '\u2715 Deleted old-draft.txt \u2014 Notes \xb7 25 min ago',
        'From iCloud: 3 added, 1 changed, 1 removed (budget.xlsx, \u2026) \xb7 31 min ago',
        '\u2192 Moved notes.md to Archive \xb7 1 h ago',
        '--',
        'Open iCloud Drive Folder',
        'Check iCloud for Changes Now',
        'View Log\u2026',
        '--',
        'Quit iCloud Sync',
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
        for label in [row["label"]] + list(row["children"]):
            test.assertIsInstance(label, str)
            test.assertNotIn("_", label)
            test.assertFalse(set(label) & CONTROL_OR_BIDI, ascii(label))
            test.assertLessEqual(len(label), tray_model.LABEL_LIMIT)
        if row["kind"] == "info":
            test.assertFalse(row["sensitive"])
            test.assertIsNone(row["action"])
        if row["kind"] == "submenu":
            test.assertIsNone(row["action"])
            test.assertLessEqual(len(row["children"]), tray_model.SUBMENU_ROWS[row["key"]])
            if row["visible"]:
                test.assertTrue(row["sensitive"] and row["children"] and all(row["children"]), row)
        else:
            test.assertEqual(row["children"], [])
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
            "Quit iCloud Sync", "--", "Demo: idle (25 of 30) \u00b7 clicks do nothing", "Next Demo State",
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


def inputs(name):
    """Return (state, snapshot, unit) for a fixture, with the snapshot open to changes."""
    state, snapshot, unit, _ = tray_model.demo_inputs(name, NOW, NOW_MONO)
    return state, copy.deepcopy(snapshot), unit


def rebuild(snapshot, unit, **context):
    """Derive the state again for a changed snapshot and build its view."""
    state = icloud_status.derive_state(snapshot, unit, NOW_MONO, now=NOW)
    return tray_model.build_view(state, snapshot, unit, NOW, context)


def transfer(path, state="waiting", cause="background", kind="download", started=10, size=1000):
    return {"kind": kind, "state": state, "cause": cause, "path": path, "started_at": NOW - started,
            "active_since": NOW - started if state == "active" else None, "size": size}


def problem(index, op="download", category="network", count=4):
    path = "/Folder/file-%02d.txt" % index
    return {"key": "%s:%s" % (op, path), "op": op, "path": path, "category": category,
            "summary": "iCloud didn't respond", "count": count, "first_at": NOW - 300, "last_at": NOW - index}


def activity(op, path=None, at=60, **fields):
    entry = {"id": 1, "at": None if at is None else NOW - at, "op": op, "path": path, "to": None, "count": None, "sample": None,
             "detail": None}
    entry.update(fields)
    return entry


class FileRowTests(unittest.TestCase):
    """Transfers, the queue and check lines, Problems and Activity (menus A to E)."""

    def test_rows_are_information_only(self):
        rows = demo_view("syncing")["rows"]
        for key in ("activity_title", "transfer1", "transfer2", "transfer3", "recent1", "queue", "check"):
            self.assertTrue(rows[key]["visible"], key)
            self.assertFalse(rows[key]["sensitive"], key)
            self.assertIsNone(rows[key]["action"], key)
        for key in ("problems", "activity"):
            self.assertEqual(rows[key]["kind"], "submenu")
            self.assertTrue(rows[key]["sensitive"], "a submenu must open")
            self.assertIsNone(rows[key]["action"])
        self.assertEqual(rows["problems"]["label"], "Problems (1)")
        self.assertEqual(rows["activity"]["label"], "All Activity")
        self.assertEqual(rows["activity_title"]["label"], "Activity")

    def test_three_in_progress_then_recent_then_all(self):
        _, snapshot, unit = inputs("idle")
        snapshot["transfers"] = [transfer("/P/w%d.jpg" % n, started=5) for n in range(8)]
        snapshot["transfers"].append(transfer("/P/now.jpg", state="active", started=5))
        snapshot["transfers_total"] = 12
        rows = rebuild(snapshot, unit)["rows"]
        self.assertEqual(rows["transfer1"]["label"], "In Progress \u00b7 \u2193 Downloading now.jpg \u2014 P \u00b7 5 s")
        self.assertEqual([rows["transfer%d" % n]["label"] for n in (2, 3)],
                         ["\u2193 w0.jpg \u2014 P \u00b7 waiting", "\u2193 w1.jpg \u2014 P \u00b7 waiting"])
        self.assertEqual([rows["recent%d" % n]["visible"] for n in range(1, 6)], [True, True, False, False, False])
        children = rows["activity"]["children"]
        self.assertEqual(children[0], rows["transfer1"]["label"])
        self.assertEqual(children[9], "3 more waiting")
        self.assertEqual(children[10], rows["recent1"]["label"])
        self.assertEqual(len(children), 15)

    def test_all_activity_holds_everything_the_status_file_can(self):
        _, snapshot, unit = inputs("idle")
        snapshot["transfers"] = [transfer("/P/w%d.jpg" % n, started=5) for n in range(10)]
        snapshot["transfers_total"] = 500
        snapshot["activity"] = [activity("uploaded", "/D/f%02d.txt" % n) for n in range(30)]
        self.assertEqual(len(rebuild(snapshot, unit)["rows"]["activity"]["children"]), 41)

    def test_waiting_rows_say_why_after_a_minute(self):
        _, snapshot, unit = inputs("idle")
        snapshot["transfers"] = [
            transfer("/Videos/big.mov", state="active", started=400, size=10 ** 9),
            transfer("/Photos/a.jpg", started=30),
            transfer("/Photos/b.jpg", started=200),
            transfer("/Work/c.key", cause="open", started=75),
        ]
        snapshot["transfers_total"] = 4
        rows = rebuild(snapshot, unit)["rows"]
        self.assertEqual(rows["transfer1"]["label"], "In Progress \u00b7 \u2193 Downloading big.mov \u2014 Videos \u00b7 6 min")
        self.assertEqual(rows["transfer2"]["label"], "\u2193 a.jpg \u2014 Photos \u00b7 waiting")
        self.assertEqual(rows["transfer3"]["label"], "\u2193 b.jpg \u2014 Photos \u00b7 waiting 3 min behind big.mov")
        snapshot["transfers"] = [transfer("/Work/c.key", cause="open", started=75),
                                 transfer("/Work/d.key", cause="revalidate", state="active", started=5)]
        snapshot["transfers_total"] = 2
        rows = rebuild(snapshot, unit)["rows"]
        self.assertEqual(rows["transfer2"]["label"],
                         "\u2193 c.key \u2014 Work \u00b7 an app is waiting for this file \u00b7 waiting 75 s behind d.key")
        self.assertEqual(rows["transfer1"]["label"],
                         "In Progress \u00b7 \u2193 Downloading d.key \u2014 Work \u00b7 5 s \u00b7 an app is waiting for this file")
        # Nothing active: just how long it has waited.
        snapshot["transfers"] = [transfer("/Photos/a.jpg", started=90)]
        snapshot["transfers_total"] = 1
        self.assertEqual(rebuild(snapshot, unit)["rows"]["transfer1"]["label"],
                         "\u2193 a.jpg \u2014 Photos \u00b7 waiting 90 s")

    def test_queue_line_doesnt_count_uploads_listed_under_problems(self):
        _, snapshot, unit = inputs("problems")
        self.assertFalse(rebuild(snapshot, unit)["rows"]["queue"]["visible"])
        snapshot["queue"]["uploads_pending"] = 4
        self.assertEqual(rebuild(snapshot, unit)["rows"]["queue"]["label"], "2 changes waiting to upload")
        snapshot["problems"][0]["op"] = "delete"
        self.assertEqual(rebuild(snapshot, unit)["rows"]["queue"]["label"], "2 changes waiting to upload")
        # Automatic sync off: line 2 says it, the queue line doesn't repeat it.
        _, snapshot, unit = inputs("auto-sync-off")
        self.assertFalse(rebuild(snapshot, unit)["rows"]["queue"]["visible"])

    def test_check_line_is_for_checks_you_asked_for(self):
        _, snapshot, unit = inputs("idle")
        view = rebuild(snapshot, unit, check_requested=True)
        self.assertEqual(view["rows"]["check"]["label"], "Checking iCloud for changes (you asked)\u2026")
        self.assertEqual(view["rows"]["check_now"]["label"], "Checking for Changes\u2026")
        snapshot["crawl"].update(running=True, reason="manual", folders_scanned=12, last=None)
        snapshot["queue"]["downloads_queued"] = 2
        view = rebuild(snapshot, unit)
        self.assertEqual(view["rows"]["headline"]["label"], "Syncing 2 items")
        self.assertEqual(view["rows"]["check"]["label"], "Checking iCloud for changes (you asked): 12 folders so far")
        self.assertEqual(view["rows"]["line2"]["label"], "Signed in")
        self.assertFalse(view["rows"]["check_now"]["sensitive"])
        # With nothing to sync, the headline says it and line 2 has the progress.
        snapshot["queue"]["downloads_queued"] = 0
        view = rebuild(snapshot, unit)
        self.assertEqual(view["rows"]["headline"]["label"], icloud_status.CHECKING_HEADLINE)
        self.assertEqual(view["rows"]["line2"]["label"], "Signed in \u00b7 checked 12 folders")
        self.assertFalse(view["rows"]["check"]["visible"])
        # A scheduled check shows in the first two lines only.
        view = demo_view("idle-checking")
        self.assertFalse(view["rows"]["check"]["visible"])
        self.assertTrue(view["rows"]["check_now"]["sensitive"])

    def test_folder_line(self):
        _, snapshot, unit = inputs("idle")
        cases = [
            ({"path": "/Work/Foo", "count": 1, "state": "checking", "at": NOW - 900}, "Checking Foo\u2026"),
            ({"path": "/Work/Foo", "count": 1, "state": "checked", "at": NOW - 5}, "Checked Foo \u00b7 just now"),
            ({"path": "/Foo", "count": 3, "state": "checked", "at": NOW - 120},
             "Checked Foo and 2 other opened folders \u00b7 2 min ago"),
            ({"path": "/", "count": 1, "state": "failed", "at": NOW}, "Couldn't check iCloud Drive \u00b7 just now"),
            ({"path": "/Foo", "count": 1, "state": "checked", "at": NOW - 301}, ""),
            ({"path": "/Foo", "state": "nonsense", "at": NOW}, ""),
            (None, ""),
        ]
        for check, expected in cases:
            snapshot["folder_check"] = check
            row = rebuild(snapshot, unit)["rows"]["folder_check"]
            self.assertEqual((row["label"], row["visible"]), (expected, bool(expected)))

    def test_problems_show_eight_then_n_more(self):
        _, snapshot, unit = inputs("idle")
        snapshot["problems"] = [problem(index) for index in range(20)]
        snapshot["problems_total"] = 25
        row = rebuild(snapshot, unit)["rows"]["problems"]
        self.assertEqual(row["label"], "Problems (25)")
        self.assertEqual(len(row["children"]), 9)
        self.assertEqual(row["children"][0],
                         "Couldn't download file-00.txt \u2014 Folder \u00b7 iCloud didn't respond \u00b7 4 tries since 14:12")
        self.assertEqual(row["children"][-1], "17 more")

    def test_problem_rows(self):
        def label(**fields):
            row = problem(1)
            row.update(fields)
            return tray_model.problem_label(icloud_status._coerce_problem(row), NOW)
        self.assertEqual(label(op="upload", count=1), "Couldn't upload file-01.txt \u2014 Folder \u00b7 "
                                                      "iCloud didn't respond \u00b7 your copy is safe")
        self.assertEqual(label(op="upload", count=3, first_at=NOW - 86400),
                         "Couldn't upload file-01.txt \u2014 Folder \u00b7 iCloud didn't respond \u00b7 3 tries "
                         "since Dec 10 \u00b7 your copy is safe")
        self.assertEqual(label(op="upload", category="blocked", summary="its folder isn't on iCloud yet"),
                         "Can't upload file-01.txt \u2014 Folder \u00b7 its folder isn't on iCloud yet")
        self.assertEqual(label(op="folder", count=1, summary="iCloud refused to rename it (UNKNOWN)"),
                         "Couldn't sync folder file-01.txt \u2014 Folder \u00b7 iCloud refused to rename it (UNKNOWN)")
        self.assertEqual(label(op="delete", count=2, first_at=None),
                         "Couldn't delete file-01.txt \u2014 Folder \u00b7 iCloud didn't respond \u00b7 2 tries")

    def test_activity_rows(self):
        cases = [
            (activity("downloaded", "/Work/slides.key"), "\u2193 Downloaded slides.key \u2014 Work \u00b7 1 min ago"),
            (activity("downloaded", "/Photos/b.jpg", count=1), "\u2193 Downloaded b.jpg \u2014 Photos \u00b7 1 min ago"),
            (activity("refreshed_on_open", "/Notes/todo.txt", at=10),
             "\u2193 Got the newest todo.txt \u2014 Notes when it was opened \u00b7 just now"),
            (activity("renamed", "/Notes/a.txt", to="/Notes/b.txt", at=7200),
             "\u2192 Renamed a.txt to b.txt \u2014 Notes \u00b7 2 h ago"),
            (activity("moved", "/Archive/b.txt", to="/b.txt", at=3 * 3600),
             "\u2192 Moved b.txt to iCloud Drive \u00b7 at 11:17"),
            (activity("folder_created", "/New Folder", at=86400), "\u2191 Created folder New Folder \u00b7 on Dec 10"),
            (activity("conflict", "/Notes/plan.txt", to="/Notes/plan.txt.local-conflict-20261211"),
             "\u26a0 Changed in two places: plan.txt \u2014 Notes \u00b7 your version was kept as a copy \u00b7 1 min ago"),
            (activity("remote_changes", count=2, sample=["a.txt", "b.txt"], detail="2 added"),
             "From iCloud: 2 added (a.txt, b.txt) \u00b7 1 min ago"),
            (activity("remote_changes", count=4), "From iCloud: 4 changes \u00b7 1 min ago"),
            (activity("deleted", at=None), "\u2715 Deleted a file"),
        ]
        for raw, expected in cases:
            entry = icloud_status._coerce_activity(raw)
            self.assertEqual(tray_model.activity_label(entry, NOW), expected, raw)

    def test_activity_shows_the_newest_five_and_all_in_the_submenu(self):
        _, snapshot, unit = inputs("idle")
        snapshot["activity"] = [activity("uploaded", "/Docs/f%02d.txt" % index, at=index * 60)
                                for index in range(30)]
        rows = rebuild(snapshot, unit)["rows"]
        self.assertTrue(rows["recent1"]["label"].startswith("\u2191 Uploaded f00.txt"))
        self.assertTrue(rows["recent5"]["label"].startswith("\u2191 Uploaded f04.txt"))
        self.assertEqual(len(rows["activity"]["children"]), 30)
        self.assertTrue(rows["activity"]["children"][-1].startswith("\u2191 Uploaded f29.txt"))
        # Nothing more to show: no submenu.
        snapshot["activity"] = snapshot["activity"][:5]
        self.assertFalse(rebuild(snapshot, unit)["rows"]["activity"]["visible"])
        snapshot["activity"] = []
        self.assertFalse(rebuild(snapshot, unit)["rows"]["activity_title"]["visible"])

    def test_a_big_refresh_is_one_from_icloud_row(self):
        _, snapshot, unit = inputs("idle")
        snapshot["activity"] = [activity(
            "remote_changes", count=1300, at=5, detail="1290 added, 6 changed, 4 removed",
            sample=["IMG_0000.jpg", "IMG_0001.jpg", "IMG_0002.jpg"],
        )]
        rows = rebuild(snapshot, unit)["rows"]
        self.assertEqual(rows["recent1"]["label"],
                         "From iCloud: 1290 added, 6 changed, 4 removed (IMG\u02cd0000.jpg, IMG\u02cd0001.jpg, "
                         "IMG\u02cd0002.jpg, \u2026) \u00b7 just now")
        self.assertFalse(rows["recent2"]["visible"])

    def test_conditions_that_explain_failures_hide_per_file_rows(self):
        for name in ("session-expired", "sign-in-required", "offline", "started-offline", "icloud-errors",
                     "needs-restart", "disk-full"):
            _, snapshot, unit = inputs(name)
            snapshot["transfers"] = [transfer("/Photos/a.jpg", state="active")]
            snapshot["transfers_total"] = 1
            snapshot["problems"] = [problem(1)]
            snapshot["problems_total"] = 1
            snapshot["queue"]["downloads_queued"] = 3
            view = rebuild(snapshot, unit)
            with self.subTest(name):
                self.assertEqual(view["state_id"], status_fixtures.scenarios(NOW, NOW_MONO)[name]["expect"])
                for key in ("transfer1", "problems"):
                    self.assertFalse(view["rows"][key]["visible"], key)
                self.assertTrue(view["rows"]["queue"]["label"].startswith("3 downloads waiting"))
                self.assertTrue(view["rows"]["recent1"]["visible"])
                self.assertNotIn("file-01.txt", " ".join(tray_model.visible_labels(view)))

    def test_open_failures_while_signed_out(self):
        _, snapshot, unit = inputs("session-expired")
        snapshot["suppressed_open_failures"] = 1
        self.assertEqual(rebuild(snapshot, unit)["rows"]["open_failures"]["label"],
                         "Couldn't open 1 file that isn't downloaded yet")

    def test_no_file_rows_without_a_trusted_snapshot(self):
        for name in ("not-responding", "status-unavailable", "starting", "first-crawl", "failed", "keeps-stopping",
                     "restarting", "signing-in", "not-set-up"):
            rows = demo_view(name)["rows"]
            for key in ("transfer1", "queue", "check", "open_failures", "problems", "activity_title", "recent1", "activity"):
                self.assertFalse(rows[key]["visible"], (name, key))

    def test_stopped_shows_what_the_last_run_left(self):
        state, snapshot, unit = inputs("stopped")
        snapshot["config"]["auto_sync"] = False
        snapshot["queue"]["uploads_pending"] = 1
        view = tray_model.build_view(state, snapshot, unit, NOW)
        self.assertEqual(view["rows"]["queue"]["label"], "1 change isn't uploaded (as of 14:07)")
        snapshot["queue"]["uploads_pending"] = None
        snapshot["updated_at"] = "x"
        view = tray_model.build_view(state, snapshot, unit, NOW)
        self.assertFalse(view["rows"]["queue"]["visible"])
        self.assertTrue(view["rows"]["recent1"]["visible"])
        # No status file at all: just the service state.
        view = tray_model.build_view(state, None, unit, NOW)
        self.assertEqual(tray_model.visible_labels(view), [
            "iCloud Drive is stopped", "The iCloud Drive folder isn't available.", "--", "View Log\u2026",
            "Start iCloud Drive", "--", "Quit iCloud Sync",
        ])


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
            tray_model.ERROR_HEADLINE, "--", "View Log\u2026", "--", "Quit iCloud Sync",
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
