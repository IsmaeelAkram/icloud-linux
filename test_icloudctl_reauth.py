import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


ICLOUDCTL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icloudctl")
IS_ACTIVE = "systemctl --user is-active icloud.service"
STOP = "systemctl --user stop icloud.service"
START = "systemctl --user start icloud.service"
STOPPING = "Stopping icloud.service while you sign in..."
STARTED_AGAIN = "Started icloud.service again."
UNFINISHED = "Sign-in did not finish"
NOT_RUNNING = "icloud.service is not running; start it with './icloudctl start'."

# Execs the script with default signal handling. A shell cannot trap signals
# that were ignored when it started, as they are for a test run under nohup or
# in a background job.
LAUNCHER = """import os, signal, sys
for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGPIPE):
    signal.signal(signum, signal.SIG_DFL)
os.execv(sys.argv[1], sys.argv[1:])
"""

# Every stub appends its command line to $FAKE_EVENTS. The systemctl stub also
# answers is-active from $FAKE_SERVICE_STATE like systemctl does (the state on
# stdout; status 0 only for active and reloading) and updates it on start and
# stop. With $FAKE_STOP_FAILS set, stop fails and changes nothing.
SYSTEMCTL_STUB = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_EVENTS"
for arg in "$@"; do
  case "$arg" in
    is-active)
      state=$(cat "$FAKE_SERVICE_STATE")
      echo "$state"
      case "$state" in active|reloading) exit 0 ;; esac
      exit 3 ;;
    stop)
      if [ -n "${FAKE_STOP_FAILS:-}" ]; then
        echo "Job for icloud.service failed." >&2
        exit 1
      fi
      echo inactive > "$FAKE_SERVICE_STATE"; exit 0 ;;
    start) echo active > "$FAKE_SERVICE_STATE"; exit 0 ;;
  esac
done
exit 0
"""

LOGGING_STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$FAKE_EVENTS"
exit 0
"""

# Stands in for the virtualenv's python: runs the fake auth.py with sh.
FAKE_PYTHON = """#!/bin/sh
exec /bin/sh "$@"
"""

# Logs its arguments, waits (bounded) for $FAKE_AUTH_RELEASE if that is set,
# then exits with $FAKE_AUTH_EXIT.
FAKE_AUTH = """echo "auth.py $*" >> "$FAKE_EVENTS"
: > "$FAKE_AUTH_STARTED"
if [ -n "${FAKE_AUTH_RELEASE:-}" ]; then
  i=0
  while [ ! -e "$FAKE_AUTH_RELEASE" ] && [ "$i" -lt 400 ]; do
    sleep 0.05
    i=$((i + 1))
  done
fi
exit "${FAKE_AUTH_EXIT:-0}"
"""


class ReauthCommandTests(unittest.TestCase):
    """Runs a copy of icloudctl in a fake checkout with stub system commands."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-reauth-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = os.path.join(self.root, "repo")
        self.home = os.path.join(self.root, "home")
        self.stubs = os.path.join(self.root, "stubs")
        runtime_dir = os.path.join(self.root, "runtime")
        for path in (self.repo, self.home, self.stubs, runtime_dir):
            os.makedirs(path, mode=0o700)

        self.icloudctl = os.path.join(self.repo, "icloudctl")
        shutil.copy(ICLOUDCTL, self.icloudctl)
        os.chmod(self.icloudctl, 0o755)
        self.python = os.path.join(self.repo, ".venv", "bin", "python")
        self.write(self.python, FAKE_PYTHON, executable=True)
        self.write(os.path.join(self.repo, "auth.py"), FAKE_AUTH)
        self.write(os.path.join(self.stubs, "systemctl"), SYSTEMCTL_STUB, executable=True)
        for name in ("journalctl", "loginctl", "fusermount", "mountpoint", "python3"):
            self.write(os.path.join(self.stubs, name), LOGGING_STUB, executable=True)
        self.config = os.path.join(self.home, ".config", "icloud-linux", "config.yaml")
        self.write(self.config, "# The fake auth.py never reads this.\n")

        self.events_file = os.path.join(self.root, "events.log")
        self.service_state = os.path.join(self.root, "service-state")
        self.auth_started = os.path.join(self.root, "auth-started")
        self.auth_release = os.path.join(self.root, "auth-release")
        self.set_service_state("active")
        # Built from scratch so nothing from the caller's session (INVOCATION_ID,
        # a real D-Bus address) leaks in; stubs come first on PATH.
        self.env = {
            "HOME": self.home,
            "PATH": self.stubs + os.pathsep + os.environ.get("PATH", os.defpath),
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
            "LC_ALL": "C",
            "FAKE_EVENTS": self.events_file,
            "FAKE_SERVICE_STATE": self.service_state,
            "FAKE_AUTH_STARTED": self.auth_started,
        }

    def write(self, path, content, executable=False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        if executable:
            os.chmod(path, 0o755)

    def set_service_state(self, state):
        self.write(self.service_state, state + "\n")

    def service_state_now(self):
        with open(self.service_state, encoding="utf-8") as handle:
            return handle.read().strip()

    def events(self):
        if not os.path.exists(self.events_file):
            return []
        with open(self.events_file, encoding="utf-8") as handle:
            return handle.read().splitlines()

    def start_reauth(self, *args, **env):
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", LAUNCHER, self.icloudctl, "reauth", *args],
            env=dict(self.env, **env),
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
        )
        self.addCleanup(self.reap, proc)
        return proc

    def reap(self, proc):
        """Never leave the script running, even when a test stopped early."""
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()

    def finish(self, proc):
        try:
            output, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            self.fail("icloudctl reauth did not exit")
        return proc.returncode, output

    def run_reauth(self, *args, **env):
        return self.finish(self.start_reauth(*args, **env))

    def wait_until_auth_started(self):
        deadline = time.monotonic() + 10
        while not os.path.exists(self.auth_started):
            if time.monotonic() > deadline:
                self.fail("the fake auth.py never started")
            time.sleep(0.01)

    def release_auth(self):
        self.write(self.auth_release, "")

    def clear_run_files(self):
        """Forget the events and auth markers of an earlier run in the same test."""
        for path in (self.events_file, self.auth_started, self.auth_release):
            if os.path.exists(path):
                os.remove(path)

    def test_stops_service_signs_in_and_starts_it_again(self):
        status, output = self.run_reauth("--accept-terms", "--force-sms")

        self.assertEqual(status, 0, output)
        self.assertEqual(
            self.events(),
            [IS_ACTIVE, STOP, "auth.py %s --accept-terms --force-sms" % self.config, START],
        )
        self.assertIn(STOPPING, output)
        self.assertIn(STARTED_AGAIN, output)
        self.assertNotIn(UNFINISHED, output)
        self.assertNotIn(NOT_RUNNING, output)
        self.assertEqual(self.service_state_now(), "active")

    def test_service_starting_or_waiting_to_restart_counts_as_running(self):
        # "activating" covers the RestartSec wait of a service that crashed.
        for state in ("activating", "reloading"):
            with self.subTest(state=state):
                self.clear_run_files()
                self.set_service_state(state)

                status, output = self.run_reauth()

                self.assertEqual(status, 0, output)
                self.assertEqual(self.events(), [IS_ACTIVE, STOP, "auth.py " + self.config, START])
                self.assertIn(STOPPING, output)
                self.assertIn(STARTED_AGAIN, output)
                self.assertEqual(self.service_state_now(), "active")

    def test_failed_sign_in_keeps_its_exit_status_and_still_starts_service(self):
        status, output = self.run_reauth(FAKE_AUTH_EXIT="3")

        self.assertEqual(status, 3, output)
        self.assertEqual(self.events()[-2:], ["auth.py " + self.config, START])
        self.assertEqual(self.service_state_now(), "active")
        # Says the service runs on its old session, which may ask for 2FA again.
        self.assertIn(STARTED_AGAIN, output)
        self.assertIn(UNFINISHED, output)
        self.assertIn("2FA prompt", output)
        self.assertIn("Run './icloudctl reauth' again.", output)
        self.assertLess(output.index(STARTED_AGAIN), output.index(UNFINISHED))

    def test_service_that_was_not_running_is_stopped_quietly_and_not_started(self):
        # The quiet stop cancels an automatic restart that may be about to begin.
        for state, auth_exit in (("inactive", "0"), ("failed", "0"), ("inactive", "2")):
            with self.subTest(state=state, auth_exit=auth_exit):
                self.clear_run_files()
                self.set_service_state(state)

                status, output = self.run_reauth(FAKE_AUTH_EXIT=auth_exit)

                self.assertEqual(status, int(auth_exit), output)
                self.assertEqual(self.events(), [IS_ACTIVE, STOP, "auth.py " + self.config])
                self.assertNotIn(STOPPING, output)
                self.assertNotIn(STARTED_AGAIN, output)
                self.assertNotIn(UNFINISHED, output)
                self.assertTrue(output.rstrip("\n").endswith(NOT_RUNNING), output)
                self.assertEqual(self.service_state_now(), "inactive")

    def test_failing_stop_skips_sign_in_and_starts_service_again(self):
        status, output = self.run_reauth(FAKE_STOP_FAILS="1")

        self.assertEqual(status, 1, output)
        self.assertEqual(self.events(), [IS_ACTIVE, STOP, START])
        self.assertFalse(os.path.exists(self.auth_started))
        self.assertIn("Could not stop icloud.service; not signing in.", output)
        self.assertLess(output.index("not signing in"), output.index(STARTED_AGAIN))
        self.assertNotIn(UNFINISHED, output)
        self.assertEqual(self.service_state_now(), "active")

    def test_sigterm_during_sign_in_still_starts_service_once(self):
        proc = self.start_reauth(FAKE_AUTH_RELEASE=self.auth_release)
        try:
            self.wait_until_auth_started()
            os.kill(proc.pid, signal.SIGTERM)
        finally:
            self.release_auth()
        status, output = self.finish(proc)

        self.assertEqual(status, 128 + signal.SIGTERM, output)
        self.assertEqual(self.events().count(START), 1)
        self.assertEqual(self.events()[-1], START)
        self.assertEqual(self.service_state_now(), "active")

    def test_closed_terminal_or_ctrl_c_during_sign_in_still_starts_service_once(self):
        # Closing the terminal (SIGHUP) or pressing Ctrl-C (SIGINT) signals the
        # whole foreground process group, so auth.py dies along with the script.
        for signum in (signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=signum.name):
                self.clear_run_files()
                self.set_service_state("active")
                proc = self.start_reauth(FAKE_AUTH_RELEASE=self.auth_release)
                try:
                    self.wait_until_auth_started()
                    os.killpg(proc.pid, signum)
                finally:
                    self.release_auth()
                status, output = self.finish(proc)

                self.assertEqual(status, 128 + signum, output)
                self.assertEqual(self.events().count(START), 1)
                self.assertEqual(self.service_state_now(), "active")
                self.assertIn(UNFINISHED, output)

    def test_missing_virtualenv_or_config_stops_nothing(self):
        for missing in (self.python, self.config):
            with self.subTest(missing=os.path.basename(missing)):
                os.rename(missing, missing + ".moved")
                try:
                    status, output = self.run_reauth()
                finally:
                    os.rename(missing + ".moved", missing)

                self.assertEqual(status, 1, output)
                self.assertIn("Run ./icloudctl init first", output)
                self.assertEqual(self.events(), [])
                self.assertEqual(self.service_state_now(), "active")

if __name__ == "__main__":
    unittest.main()
