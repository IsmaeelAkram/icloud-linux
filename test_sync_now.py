import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from unittest.mock import Mock

import driver
import sync
from driver import ICloudFS, ICloudSyncEngine, LocalMirror, SyncState


HERE = os.path.dirname(os.path.abspath(__file__))
# Child processes shorten driver.EXIT_GRACE_SECONDS to this.
CHILD_EXIT_GRACE_SECONDS = 0.3
# A stop waits up to UNMOUNT_TIMEOUT_SECONDS for fusermount and then up to the
# grace period for main(); 2 s more covers starting the stub and exiting.
CHILD_STOP_LIMIT_SECONDS = driver.UNMOUNT_TIMEOUT_SECONDS + CHILD_EXIT_GRACE_SECONDS + 2


def wait_until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def sandbox_env(root):
    """Return an environment for child processes that cannot reach the real session.

    Stub fusermount, systemctl and journalctl come first on PATH and only log
    their arguments and blocked-signal mask; HOME and XDG_RUNTIME_DIR are
    temporary, and the session bus address points nowhere. The stubs are
    Python, not sh: dash clears its signal mask at startup, which would hide
    the mask the stub inherited.
    """
    bin_dir = os.path.join(root, "bin")
    home = os.path.join(root, "home")
    runtime_dir = os.path.join(root, "xdg")
    for directory in (bin_dir, home, runtime_dir):
        os.makedirs(directory, exist_ok=True)
    stub_log = os.path.join(root, "stub-calls.log")
    for name in ("fusermount", "systemctl", "journalctl"):
        path = os.path.join(bin_dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                f"#!{sys.executable} -I\n"
                "import sys\n"
                f"with open({stub_log!r}, 'a') as log:\n"
                f"    log.write(' '.join([{name!r}] + sys.argv[1:]) + '\\n')\n"
                "    with open('/proc/self/status') as status:\n"
                "        log.writelines(line for line in status if line.startswith('SigBlk:'))\n"
            )
        os.chmod(path, 0o755)
    env = dict(os.environ)
    env.pop("INVOCATION_ID", None)
    env.update(
        HOME=home,
        XDG_RUNTIME_DIR=runtime_dir,
        DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent",
        PATH=bin_dir + os.pathsep + env.get("PATH", ""),
    )
    return env, stub_log


def signal_masks(pid):
    """Return which CONTROL_SIGNALS a process's main thread blocks, ignores and catches."""
    masks = {}
    with open(f"/proc/{pid}/status", encoding="ascii") as handle:
        for line in handle:
            name, _, value = line.partition(":")
            if name in ("SigBlk", "SigIgn", "SigCgt"):
                bits = int(value, 16)
                masks[name] = {signum for signum in driver.CONTROL_SIGNALS if bits >> (signum - 1) & 1}
    return masks


def main_thread_sleeping(pid):
    """Return True while a process's main thread sleeps in a system call."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] == "S"
    except (OSError, IndexError):
        return False


def remote_folder(name, children=()):
    """A remote iCloud folder whose listing returns *children*."""
    node = Mock()
    node.name = name
    node.data = {
        "type": "FOLDER",
        "drivewsid": "FOLDER::" + name,
        "docwsid": name,
        "etag": "etag-1",
        "dateModified": "2026-01-01T00:00:00Z",
    }
    node.get_children.return_value = list(children)
    return node


class SignalDispatchTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.fs = Mock()
        self.fs.fuse_args.mountpoint = "/test/mountpoint"
        self.fs.request_sync.side_effect = lambda: self.calls.append("request_sync")
        self.fs.shutdown.side_effect = lambda: self.calls.append("shutdown")
        self.logger = Mock()
        self.controller = driver.SignalController(
            self.fs,
            self.logger,
            exit_func=lambda status: self.calls.append(("exit", status)),
        )
        # main() has returned, so a stop does not wait for it.
        self.controller.main_finished.set()
        patcher = mock.patch.object(
            driver,
            "lazy_unmount",
            side_effect=lambda mountpoint, logger: self.calls.append(("unmount", mountpoint)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sigusr1_requests_a_sync_and_does_not_stop(self):
        self.controller.dispatch(signal.SIGUSR1)

        self.assertEqual(self.calls, ["request_sync"])

    def test_stop_signals_shut_down_unmount_and_exit_zero(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                self.calls.clear()
                self.logger.reset_mock()

                self.controller.dispatch(signum)

                self.assertEqual(
                    self.calls,
                    ["shutdown", ("unmount", "/test/mountpoint"), ("exit", 0)],
                )
                self.logger.info.assert_any_call(
                    "Received signal %s, shutting down background sync", signum
                )

    def test_stop_still_unmounts_and_exits_when_shutdown_fails(self):
        self.fs.shutdown.side_effect = RuntimeError("boom")

        self.controller.dispatch(signal.SIGTERM)

        self.assertEqual(self.calls, [("unmount", "/test/mountpoint"), ("exit", 0)])
        self.logger.exception.assert_called_once()

    def test_stop_exits_after_the_grace_period_when_main_never_returns(self):
        self.controller.main_finished.clear()

        with mock.patch.object(driver, "EXIT_GRACE_SECONDS", 0.05):
            self.controller.dispatch(signal.SIGTERM)

        self.assertEqual(self.calls[-1], ("exit", 0))

    def test_a_stop_during_startup_is_not_blamed_on_a_busy_mount(self):
        self.controller.main_finished.clear()
        for startup_done, message in (
            (False, "Startup still running %ss after the stop request; exiting anyway"),
            (True, "Filesystem loop still running %ss after unmount (mount busy?); exiting anyway"),
        ):
            with self.subTest(startup_done=startup_done):
                self.logger.reset_mock()
                self.fs.startup_done.is_set.return_value = startup_done

                with mock.patch.object(driver, "EXIT_GRACE_SECONDS", 0.01):
                    self.controller.dispatch(signal.SIGTERM)

                self.logger.info.assert_any_call(message, 0.01)

    def test_control_loop_survives_a_failing_dispatch(self):
        pending = [signal.SIGUSR1, signal.SIGUSR1]

        class NoMoreSignals(Exception):
            pass

        def fake_sigwait(sigset):
            self.assertEqual(set(sigset), set(driver.CONTROL_SIGNALS))
            if not pending:
                raise NoMoreSignals()
            return pending.pop(0)

        self.fs.request_sync.side_effect = [RuntimeError("boom"), None]

        with self.assertRaises(NoMoreSignals):
            self.controller.run(wait=fake_sigwait)

        self.assertEqual(self.fs.request_sync.call_count, 2)
        self.logger.exception.assert_called_once()

    def test_control_loop_waits_only_for_the_signals_it_was_given(self):
        controller = driver.SignalController(
            self.fs, self.logger, signals=(signal.SIGUSR1, signal.SIGTERM)
        )
        waited = []

        class NoMoreSignals(Exception):
            pass

        def fake_sigwait(sigset):
            waited.append(set(sigset))
            raise NoMoreSignals()

        with self.assertRaises(NoMoreSignals):
            controller.run(wait=fake_sigwait)

        self.assertEqual(waited, [{signal.SIGUSR1, signal.SIGTERM}])


class ControlSignalSetupTests(unittest.TestCase):
    def test_a_control_signal_ignored_at_startup_stays_ignored_and_unblocked(self):
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what nohup does
        self.addCleanup(signal.signal, signal.SIGHUP, previous)
        results = []

        def block_in_a_new_thread():
            # pthread_sigmask() changes only the calling thread's mask.
            blocked = driver.block_control_signals()
            results.append((blocked, signal.pthread_sigmask(signal.SIG_BLOCK, [])))

        thread = threading.Thread(target=block_in_a_new_thread)
        thread.start()
        thread.join(timeout=5)

        blocked, mask = results[0]
        self.assertNotIn(signal.SIGHUP, blocked)
        self.assertNotIn(signal.SIGHUP, mask)
        self.assertLessEqual(set(blocked), mask)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_a_stray_control_signal_is_only_logged(self):
        # In the driver every thread blocks the control signals, so the Python
        # handler only runs if one is delivered some other way.
        previous = signal.signal(signal.SIGUSR1, driver.log_stray_signal)
        self.addCleanup(signal.signal, signal.SIGUSR1, previous)
        mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGUSR1])
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)

        with self.assertLogs("icloud", level="WARNING") as logs:
            signal.raise_signal(signal.SIGUSR1)

        self.assertEqual(len(logs.records), 1)
        self.assertIn(
            f"Signal {int(signal.SIGUSR1)} reached a Python handler instead of the control thread",
            logs.output[0],
        )


class LazyUnmountTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-unmount-test-")
        self.addCleanup(shutil.rmtree, self.root)
        env, self.stub_log = sandbox_env(self.root)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logger = Mock()

    def test_runs_fusermount_lazily_with_an_empty_signal_mask(self):
        mountpoint = os.path.join(self.root, "mnt")

        def unmount_with_control_signals_blocked():
            # Like the icloud-control thread, which has them blocked.
            signal.pthread_sigmask(signal.SIG_BLOCK, driver.CONTROL_SIGNALS)
            driver.lazy_unmount(mountpoint, self.logger)

        thread = threading.Thread(target=unmount_with_control_signals_blocked)
        thread.start()
        thread.join(timeout=10)

        self.assertFalse(thread.is_alive())
        lines = read_text(self.stub_log).splitlines()
        self.assertEqual(lines[0], f"fusermount -uz {mountpoint}")
        self.assertEqual(lines[1].split(), ["SigBlk:", "0" * 16])
        self.logger.warning.assert_not_called()

    def test_missing_fusermount_is_logged_not_raised(self):
        empty_dir = os.path.join(self.root, "empty")
        os.makedirs(empty_dir)
        os.environ["PATH"] = empty_dir

        driver.lazy_unmount(os.path.join(self.root, "mnt"), self.logger)

        self.logger.warning.assert_called_once()

    def test_no_mountpoint_runs_nothing(self):
        driver.lazy_unmount(None, self.logger)

        self.assertEqual(read_text(self.stub_log), "")


# Runs in a child process: the control thread handles signals while the main
# thread is parked in C, the way it sits in libfuse's loop while mounted.
CONTROL_CHILD = r'''
import logging
import os
import signal
import sys
import threading
import types

worktree, workdir, variant, grace = sys.argv[1:5]
# Start from known signal dispositions, whatever the test runner inherited.
for signum in (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
sys.path.insert(0, worktree)
import driver

driver.EXIT_GRACE_SECONDS = float(grace)
signals = driver.block_control_signals()
logging.basicConfig(filename=os.path.join(workdir, "child.log"), level=logging.INFO)
read_fd, write_fd = os.pipe()


def note(name):
    with open(os.path.join(workdir, name), "a") as handle:
        handle.write(name + "\n")


class FakeFS:
    fuse_args = types.SimpleNamespace(mountpoint=os.path.join(workdir, "not-a-mount"))
    startup_done = threading.Event()

    def request_sync(self):
        note("sync-requested")

    def shutdown(self):
        note("shutdown-called")
        if variant == "stuck-thread":
            # Like an unmount that ends libfuse's loop, so main() goes on.
            os.write(write_fd, b"x")


FakeFS.startup_done.set()
controller = driver.SignalController(FakeFS(), logging.getLogger("icloud"), signals)
controller.start()
if variant == "stuck-thread":
    # Like an executor worker stuck in a request: a normal interpreter exit
    # would wait for this non-daemon thread forever.
    threading.Thread(target=threading.Event().wait, daemon=False).start()
note("ready")
try:
    os.read(read_fd, 1)  # parks the main thread in C, like fs.main()
finally:
    # What main() does once fs.main() returns.
    driver.arm_exit_guard(0)
    controller.main_finished.set()
'''

# Runs in a child process: main() has returned, but a non-daemon thread is stuck.
GUARD_CHILD = r'''
import sys
import threading

sys.path.insert(0, sys.argv[1])
import driver

threading.Thread(target=threading.Event().wait, daemon=False).start()
driver.arm_exit_guard(int(sys.argv[3]), delay=0.2)
'''

# Runs the real driver.main() in a child process. Signing in is replaced by a
# fake iCloud Drive of empty folders, and libfuse's loop (fs.main()) by a
# function that parks the main thread in C, the way the loop runs on while
# something keeps the mount busy. Nothing is mounted.
MAIN_CHILD = r'''
import os
import signal
import sys
import threading
import time
import types

worktree, workdir, scenario, grace = sys.argv[1:5]
# Start from known signal dispositions, whatever the test runner inherited.
for signum in (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
if scenario == "nohup":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what nohup does
sys.path.insert(0, worktree)
import driver

driver.EXIT_GRACE_SECONDS = float(grace)
# Slow listings, so that a stop arrives during the first crawl.
LISTING_DELAY = 0.2 if scenario == "slow-crawl" else 0


def note(name):
    with open(os.path.join(workdir, name), "a") as handle:
        handle.write(name + "\n")


class Folder:
    def __init__(self, name, children=()):
        self.name = name
        self.data = {
            "type": "FOLDER",
            "drivewsid": "FOLDER::" + name,
            "docwsid": name,
            "etag": "etag-1",
            "dateModified": "2026-01-01T00:00:00Z",
        }
        self.children = list(children)

    def get_children(self, *args, **kwargs):
        note("listing")
        if LISTING_DELAY:
            time.sleep(LISTING_DELAY)
        return list(self.children)


def fake_init_icloud(self, username, password, cache_dir, cookie_dir=None, require_session=True):
    self.cache_dir = cache_dir
    root = Folder("root", [Folder("folder-%02d" % index) for index in range(40)])
    self.api = types.SimpleNamespace(drive=types.SimpleNamespace(root=root))


unmounted = threading.Event()


def fake_lazy_unmount(mountpoint, logger, timeout=None):
    unmounted.set()


def fake_fuse_loop(self, *args, **kwargs):
    if self.fuse_args.modifiers.get("foreground"):
        note("foreground")
    if "big_writes" in " ".join(self.fuse_args.assemble()):
        note("big-writes")
    note("mounted")
    if scenario == "clean-stop":
        # Like a mount that is not busy: the lazy unmount ends the loop.
        unmounted.wait()
        return
    if scenario == "stuck-after-unmount":
        # The loop ends (the drive was unmounted), but a request is stuck in
        # a non-daemon thread, which holds up interpreter exit (#22).
        threading.Thread(target=threading.Event().wait, daemon=False).start()
        return
    read_fd, _ = os.pipe()
    os.read(read_fd, 1)  # never returns


driver.ICloudFS.init_icloud = fake_init_icloud
driver.ICloudFS.main = fake_fuse_loop
if scenario == "clean-stop":
    driver.lazy_unmount = fake_lazy_unmount
foreground_flag = [] if scenario == "no-foreground-flag" else ["-f"]
sys.argv = ["driver.py"] + foreground_flag + ["-c", os.path.join(workdir, "config.yaml"), os.path.join(workdir, "mnt")]
driver.main()
note("main-returned")
'''


class ChildProcessTestCase(unittest.TestCase):
    """Runs a script in a child process with a sandboxed environment."""

    def _spawn(self, script, *args, prepare=None):
        workdir = tempfile.mkdtemp(prefix="icloud-linux-signal-test-")
        self.addCleanup(shutil.rmtree, workdir, True)
        env, stub_log = sandbox_env(workdir)
        if prepare is not None:
            prepare(workdir, env)
        script_path = os.path.join(workdir, "child.py")
        with open(script_path, "w", encoding="utf-8") as handle:
            handle.write(script)
        output_path = os.path.join(workdir, "output.txt")
        with open(output_path, "wb") as output:
            proc = subprocess.Popen(
                [sys.executable, script_path, HERE, workdir, *args],
                cwd=workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        self.addCleanup(self._reap, proc)
        return types.SimpleNamespace(
            proc=proc, workdir=workdir, env=env, stub_log=stub_log, output=output_path
        )

    def _reap(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait()

    def _wait_for(self, child, name, timeout=30):
        """Wait until the child has written the note *name* (or has exited)."""
        path = os.path.join(child.workdir, name)
        wait_until(lambda: os.path.exists(path) or child.proc.poll() is not None, timeout)
        self.assertTrue(os.path.exists(path), f"no {name!r} from the child:\n" + read_text(child.output))

    def _sigterm(self, child, timeout=30):
        """Send SIGTERM; return the exit status and the seconds it took."""
        sent_at = time.monotonic()
        os.kill(child.proc.pid, signal.SIGTERM)
        try:
            returncode = child.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"child did not exit within {timeout}s of SIGTERM:\n" + read_text(child.output))
        return returncode, time.monotonic() - sent_at

    def _assert_unmounted_with_fusermount(self, child, mountpoint):
        # The stub can still be writing when the child exits.
        self.assertTrue(
            wait_until(lambda: f"fusermount -uz {mountpoint}" in read_text(child.stub_log), 5),
            read_text(child.stub_log),
        )


class ProcessExitTests(ChildProcessTestCase):
    """Real signals and real exits of a SignalController, each in a child process."""

    def _start_control_child(self, variant):
        child = self._spawn(CONTROL_CHILD, variant, str(CHILD_EXIT_GRACE_SECONDS))
        self._wait_for(child, "ready")
        self.assertTrue(
            wait_until(lambda: main_thread_sleeping(child.proc.pid), 5),
            "main thread did not block in os.read():\n" + read_text(child.output),
        )
        return child

    def _assert_stops_cleanly(self, child):
        returncode, elapsed = self._sigterm(child)

        self.assertEqual(returncode, 0, read_text(child.output))
        self.assertLess(elapsed, CHILD_STOP_LIMIT_SECONDS)
        self.assertTrue(os.path.exists(os.path.join(child.workdir, "shutdown-called")))
        self._assert_unmounted_with_fusermount(child, os.path.join(child.workdir, "not-a-mount"))
        self.assertIn(
            f"Received signal {int(signal.SIGTERM)}, shutting down background sync",
            read_text(os.path.join(child.workdir, "child.log")),
        )
        return elapsed

    def test_signals_are_handled_while_the_main_thread_is_blocked_in_c(self):
        child = self._start_control_child("busy")

        os.kill(child.proc.pid, signal.SIGUSR1)

        handled = wait_until(lambda: os.path.exists(os.path.join(child.workdir, "sync-requested")), 1)
        self.assertTrue(handled, "SIGUSR1 was not handled within 1s:\n" + read_text(child.output))
        self.assertIsNone(child.proc.poll(), "SIGUSR1 must not stop the process")
        # The main thread never returns here (a busy mount keeps libfuse's
        # loop running), so the stop waits out the grace period and then ends
        # the process itself.
        elapsed = self._assert_stops_cleanly(child)
        self.assertGreaterEqual(elapsed, CHILD_EXIT_GRACE_SECONDS)

    def test_sigterm_exits_even_with_a_stuck_non_daemon_thread(self):
        child = self._start_control_child("stuck-thread")

        self._assert_stops_cleanly(child)

    def test_exit_guard_ends_a_process_held_open_by_a_stuck_thread(self):
        child = self._spawn(GUARD_CHILD, "1")

        try:
            returncode = child.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("the exit guard did not end the process:\n" + read_text(child.output))

        self.assertEqual(returncode, 1, read_text(child.output))


class MainTests(ChildProcessTestCase):
    """The real driver.main() in a child process (see MAIN_CHILD)."""

    def _start_main(self, scenario, grace=CHILD_EXIT_GRACE_SECONDS):
        def prepare(workdir, env):
            os.makedirs(os.path.join(workdir, "mnt"))
            config = {
                "username": "user@example.invalid",
                "password": "not-a-password",
                "cache_dir": os.path.join(workdir, "cache"),
                "cookie_dir": os.path.join(workdir, "cookies"),
                "warmup_mode": "lazy",
                "auto_sync": False,
            }
            with open(os.path.join(workdir, "config.yaml"), "w", encoding="utf-8") as handle:
                json.dump(config, handle)  # JSON is valid YAML
            env["ICLOUD_LOG_PATH"] = os.path.join(workdir, "icloud.log")
            # For sync.py: 'systemctl --user show ... --property=MainPID' names the child.
            with open(os.path.join(workdir, "bin", "systemctl"), "w", encoding="utf-8") as handle:
                handle.write(
                    f"#!{sys.executable} -I\n"
                    "import sys\n"
                    "if 'show' in sys.argv:\n"
                    f"    print(open({os.path.join(workdir, 'driver.pid')!r}).read())\n"
                )

        child = self._spawn(MAIN_CHILD, scenario, str(grace), prepare=prepare)
        with open(os.path.join(child.workdir, "driver.pid"), "w", encoding="utf-8") as handle:
            handle.write(str(child.proc.pid))
        child.log = os.path.join(child.workdir, "icloud.log")
        child.marker = os.path.join(child.workdir, "home", ".local", "state", "icloud-linux", "sync_done")
        return child

    def _wait_until_mounted(self, child):
        self._wait_for(child, "mounted")
        self.assertTrue(
            wait_until(lambda: main_thread_sleeping(child.proc.pid), 5),
            "main thread did not block in the fake libfuse loop:\n" + read_text(child.output),
        )

    def test_sync_now_and_stop_signals_are_handled_while_mounted(self):
        child = self._start_main("mounted")
        self._wait_until_mounted(child)
        # main() blocked the control signals before starting any thread, so
        # the main thread (and every thread after it) has them blocked, and
        # the log-only handlers are installed.
        masks = signal_masks(child.proc.pid)
        self.assertEqual(masks["SigBlk"], set(driver.CONTROL_SIGNALS))
        self.assertEqual(masks["SigCgt"], set(driver.CONTROL_SIGNALS))
        self.assertTrue(os.path.exists(os.path.join(child.workdir, "big-writes")))

        run = subprocess.run(
            [sys.executable, os.path.join(HERE, "sync.py"), "--timeout", "30"],
            cwd=child.workdir,
            env=child.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )

        self.assertEqual(run.returncode, 0, run.stdout + read_text(child.log))
        self.assertIn("Sync complete", run.stdout)
        marker = json.loads(read_text(child.marker))
        self.assertEqual(
            {key: marker[key] for key in ("ok", "refresh_ok", "uploads_remaining", "folders_failed", "error")},
            {"ok": True, "refresh_ok": True, "uploads_remaining": 0, "folders_failed": 0, "error": None},
        )
        self.assertIsNone(child.proc.poll(), "SIGUSR1 must not stop the driver")

        returncode, elapsed = self._sigterm(child)

        log = read_text(child.log)
        self.assertEqual(returncode, 0, log)
        # The fake loop never returns, like a busy mount: the stop waits out
        # the grace period, then exits anyway.
        self.assertGreaterEqual(elapsed, CHILD_EXIT_GRACE_SECONDS)
        self.assertLess(elapsed, CHILD_STOP_LIMIT_SECONDS)
        self.assertIn(f"Received signal {int(signal.SIGTERM)}, shutting down background sync", log)
        self.assertIn("(mount busy?); exiting anyway", log)
        self._assert_unmounted_with_fusermount(child, os.path.join(child.workdir, "mnt"))

    def test_sighup_ignored_at_startup_stays_ignored(self):
        child = self._start_main("nohup")
        self._wait_until_mounted(child)
        masks = signal_masks(child.proc.pid)
        self.assertEqual(masks["SigIgn"], {signal.SIGHUP})
        self.assertEqual(masks["SigBlk"], set(driver.CONTROL_SIGNALS) - {signal.SIGHUP})
        self.assertEqual(masks["SigCgt"], set(driver.CONTROL_SIGNALS) - {signal.SIGHUP})

        os.kill(child.proc.pid, signal.SIGHUP)
        os.kill(child.proc.pid, signal.SIGUSR1)

        # The SIGUSR1 sent after the SIGHUP is handled, and the driver keeps running.
        self.assertTrue(
            wait_until(lambda: os.path.exists(child.marker) or child.proc.poll() is not None, 30)
        )
        self.assertIsNone(child.proc.poll(), "SIGHUP stopped the driver:\n" + read_text(child.log))
        self.assertTrue(json.loads(read_text(child.marker))["ok"])
        self.assertNotIn(f"Received signal {int(signal.SIGHUP)},", read_text(child.log))
        returncode, _ = self._sigterm(child)
        self.assertEqual(returncode, 0, read_text(child.log))

    def test_a_stop_during_the_first_crawl_exits_without_mounting(self):
        # A long grace period, so that only a stop that waited for it is slow.
        child = self._start_main("slow-crawl", grace=10)
        self._wait_for(child, "listing")

        returncode, elapsed = self._sigterm(child)

        log = read_text(child.log)
        self.assertEqual(returncode, 0, log)
        self.assertLess(elapsed, 5, log)
        self.assertFalse(os.path.exists(os.path.join(child.workdir, "mounted")), "mounted after the stop:\n" + log)
        self.assertIn("First remote crawl stopped: stopping", log)
        self.assertIn("Stop requested during startup; not mounting", log)
        self.assertNotIn("Remote metadata crawl complete", log)

    def test_a_clean_stop_exits_as_soon_as_main_returns(self):
        # A long grace period, so that a stop that waited for it is slow.
        child = self._start_main("clean-stop", grace=10)
        self._wait_until_mounted(child)

        returncode, elapsed = self._sigterm(child)

        log = read_text(child.log)
        self.assertEqual(returncode, 0, log)
        self.assertLess(elapsed, 5, log)
        self.assertTrue(os.path.exists(os.path.join(child.workdir, "main-returned")), log)
        self.assertNotIn("exiting anyway", log)

    def test_without_dash_f_the_driver_stays_in_the_foreground(self):
        child = self._start_main("no-foreground-flag")
        self._wait_until_mounted(child)

        self.assertTrue(os.path.exists(os.path.join(child.workdir, "foreground")))
        self.assertIn("Running in the foreground; background mode would drop", read_text(child.log))
        returncode, _ = self._sigterm(child)
        self.assertEqual(returncode, 0, read_text(child.log))

    def test_a_stuck_thread_cannot_keep_the_driver_running_after_its_loop_returns(self):
        child = self._start_main("stuck-after-unmount")

        try:
            returncode = child.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("the driver did not exit:\n" + read_text(child.log))

        log = read_text(child.log)
        self.assertEqual(returncode, 0, log)
        self.assertTrue(os.path.exists(os.path.join(child.workdir, "main-returned")))
        self.assertIn(f"Still running {CHILD_EXIT_GRACE_SECONDS}s after shutdown", log)


class ExitGuardTests(unittest.TestCase):
    def test_guard_exits_with_the_status_after_the_delay(self):
        exited = []
        called = threading.Event()

        def fake_exit(status):
            exited.append(status)
            called.set()

        with self.assertLogs("icloud", level="WARNING") as logs:
            thread = driver.arm_exit_guard(1, delay=0.01, exit_func=fake_exit)
            self.assertTrue(called.wait(5))
        thread.join(timeout=5)

        self.assertTrue(thread.daemon)
        self.assertEqual(exited, [1])
        self.assertIn("Still running", logs.output[0])


class ManualSyncEngineTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.logger = Mock()
        api = Mock()
        api.drive.root = Mock()
        self.engine = ICloudSyncEngine(
            api,
            self.mirror,
            self.state,
            self.logger,
            sync_paths=["/allowed"],
        )
        self.events = []

    def tearDown(self):
        self.engine.shutdown()
        self.state.conn.close()
        shutil.rmtree(self.root)

    def _add_dirty_file(self, path):
        self.mirror.write(path, b"local edit", 0)
        stats = self.mirror.stat_local(path)
        self.state.upsert_entry(
            {
                "path": path,
                "type": "file",
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": None,
                "size": stats.st_size,
                "mtime": int(stats.st_mtime),
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": None,
            }
        )

    def _add_synced_folder(self, path):
        """A folder already in iCloud, with no local changes of its own."""
        self.mirror.ensure_dir(path)
        self.state.upsert_entry(
            {
                "path": path,
                "type": "folder",
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": "FOLDER::" + os.path.basename(path),
                "remote_etag": "etag-1",
                "size": 0,
                "mtime": 0,
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": path,
            }
        )

    def _set_remote_root(self, *children):
        self.engine.api.drive.root = remote_folder("root", children)
        return self.engine.api.drive.root

    def _record(self, step):
        self.events.append(
            (step, self.engine.upload_lock.locked(), self.engine.crawl_lock.locked())
        )

    def _logged_events(self):
        return [call.args[2] for call in self.logger.log.call_args_list if len(call.args) > 2]

    def test_uploads_run_before_the_crawl_each_under_its_lock(self):
        self.engine.sync_dirty_entries = lambda: self._record("upload")

        def crawl(result=None):
            self._record("crawl")
            return {}

        self.engine._crawl_remote_snapshot = crawl
        self.engine._apply_remote_snapshot = Mock()

        result = self.engine.run_manual_sync()

        # (step, upload_lock held, crawl_lock held)
        self.assertEqual(self.events, [("upload", True, False), ("crawl", False, True)])
        self.engine._apply_remote_snapshot.assert_called_once()
        self.assertEqual(
            result,
            {"ok": True, "refresh_ok": True, "uploads_remaining": 0, "folders_failed": 0, "error": None},
        )
        self.assertFalse(self.engine.upload_lock.locked())
        self.assertFalse(self.engine.crawl_lock.locked())
        self.assertIn("sync-start", self._logged_events())
        self.assertIn("sync-complete", self._logged_events())

    def test_uploads_remaining_counts_only_entries_allowed_to_sync(self):
        self._add_dirty_file("/allowed/a.txt")
        self._add_dirty_file("/outside/b.txt")
        self.engine._sync_file = Mock()  # the upload fails: a.txt stays dirty
        self.engine._crawl_remote_snapshot = Mock(return_value={})
        self.engine._apply_remote_snapshot = Mock()

        result = self.engine.run_manual_sync()

        self.assertEqual(
            result,
            {"ok": False, "refresh_ok": True, "uploads_remaining": 1, "folders_failed": 0, "error": None},
        )
        # Logged by the upload pass only, not again by the count.
        self.assertEqual(self._logged_events().count("dirty-skip-disallowed"), 1)

    def test_a_failed_crawl_makes_the_sync_fail(self):
        self.engine.sync_dirty_entries = Mock()
        self.engine._crawl_remote_snapshot = Mock(side_effect=RuntimeError("network down"))

        result = self.engine.run_manual_sync()

        self.assertEqual(
            result,
            {"ok": False, "refresh_ok": False, "uploads_remaining": 0, "folders_failed": 0, "error": None},
        )
        self.assertFalse(self.engine.crawl_lock.locked())

    def test_a_root_that_cannot_be_listed_makes_the_sync_fail(self):
        self.engine.sync_dirty_entries = Mock()
        self._set_remote_root().get_children.side_effect = ConnectionError("network is unreachable")
        self.engine._apply_remote_snapshot = Mock()

        result = self.engine.run_manual_sync()

        self.assertEqual(
            result,
            {"ok": False, "refresh_ok": False, "uploads_remaining": 0, "folders_failed": 0, "error": None},
        )
        self.engine._apply_remote_snapshot.assert_not_called()

    def test_a_folder_that_cannot_be_listed_makes_the_sync_fail_and_is_counted(self):
        self.engine.sync_dirty_entries = Mock()
        unlisted = remote_folder("allowed")
        unlisted.get_children.side_effect = ConnectionError("network is unreachable")
        self._set_remote_root(unlisted)

        result = self.engine.run_manual_sync()

        self.assertEqual(
            result,
            {"ok": False, "refresh_ok": False, "uploads_remaining": 0, "folders_failed": 1, "error": None},
        )
        self.assertIn("refresh-complete", self._logged_events())

    def test_a_stop_during_the_crawl_is_not_a_success(self):
        self.engine.sync_dirty_entries = Mock()
        root = self._set_remote_root()

        def list_root_then_stop(*args, **kwargs):
            self.engine.shutdown()  # what a stop signal does meanwhile
            return [remote_folder("allowed")]

        root.get_children.side_effect = list_root_then_stop

        result = self.engine.run_manual_sync()

        self.assertIs(result["ok"], False)
        self.assertIs(result["refresh_ok"], False)
        self.logger.info.assert_any_call("Remote refresh stopped (%s): %s", "manual", mock.ANY)
        self.logger.error.assert_not_called()
        self.assertFalse(self.engine.crawl_lock.locked())

    def _sync_while_offline(self):
        """Run Sync Now with every upload failing; check no unsynced change was lost."""
        self._add_synced_folder("/allowed")
        self._add_synced_folder("/allowed/Docs")
        self._add_dirty_file("/allowed/Docs/new.txt")

        with mock.patch.object(
            driver.DriveNode, "upload", side_effect=ConnectionError("network is unreachable")
        ):
            result = self.engine.run_manual_sync()

        self.assertTrue(self.mirror.exists("/allowed/Docs/new.txt"), "the unsynced file was deleted")
        self.assertEqual(self.mirror.read("/allowed/Docs/new.txt", 100, 0), b"local edit")
        self.assertTrue(self.state.get_entry("/allowed/Docs/new.txt")["dirty"])
        self.assertEqual(self.state.get_entry("/allowed/Docs")["remote_drivewsid"], "FOLDER::Docs")
        self.assertFalse(result["ok"])
        self.assertFalse(result["refresh_ok"])
        self.assertEqual(result["uploads_remaining"], 1)
        return result

    def test_an_offline_sync_without_a_root_listing_keeps_unsynced_files(self):
        self._set_remote_root().get_children.side_effect = ConnectionError("network is unreachable")

        result = self._sync_while_offline()

        self.assertEqual(result["folders_failed"], 0)

    def test_an_offline_sync_with_an_incomplete_crawl_keeps_unsynced_files(self):
        # The root lists, but the folder holding Docs does not, so Docs is
        # missing from the snapshot.
        unlisted = remote_folder("allowed")
        unlisted.get_children.side_effect = ConnectionError("network is unreachable")
        self._set_remote_root(unlisted)

        result = self._sync_while_offline()

        self.assertEqual(result["folders_failed"], 1)

    def test_an_upload_error_is_reported_and_icloud_is_still_checked(self):
        self.engine.sync_dirty_entries = Mock(side_effect=RuntimeError("upload\nexploded"))
        self.engine._crawl_remote_snapshot = Mock(return_value={})
        self.engine._apply_remote_snapshot = Mock()

        result = self.engine.run_manual_sync()

        self.assertFalse(result["ok"])
        self.assertTrue(result["refresh_ok"])
        self.assertEqual(result["error"], "uploading local changes failed: upload exploded")
        self.assertFalse(self.engine.upload_lock.locked())

    def test_a_manual_crawl_waits_for_the_crawl_in_progress(self):
        crawled = threading.Event()

        def crawl(result=None):
            crawled.set()
            return {}

        self.engine._crawl_remote_snapshot = crawl
        self.engine._apply_remote_snapshot = Mock()
        waiting = threading.Event()
        self.logger.log.side_effect = (
            lambda *args: waiting.set() if "refresh-waiting" in args else None
        )
        results = []
        self.engine.crawl_lock.acquire()  # a scheduled crawl is running
        try:
            thread = threading.Thread(
                target=lambda: results.append(self.engine._run_remote_refresh("manual"))
            )
            thread.start()
            self.assertTrue(waiting.wait(5))
            self.assertFalse(crawled.is_set())
        finally:
            self.engine.crawl_lock.release()
        thread.join(timeout=5)

        self.assertTrue(crawled.is_set())
        self.assertEqual(results, [True])

    def test_upload_loop_holds_the_upload_lock_while_syncing(self):
        held = []

        def fake_sync_dirty_entries():
            held.append(self.engine.upload_lock.locked())
            self.engine.stop_event.set()

        self.engine.upload_interval_seconds = 0
        self.engine.sync_dirty_entries = fake_sync_dirty_entries

        self.engine._upload_loop()

        self.assertEqual(held, [True])
        self.assertFalse(self.engine.upload_lock.locked())


class FakeEngine:
    """Stands in for ICloudSyncEngine in the icloud-manual worker tests."""

    def __init__(self, results=None, hold_first_run=None):
        self.results = list(results or [])
        self.hold_first_run = hold_first_run
        self.runs = 0
        self.run_started = threading.Event()
        self.runs_finished = threading.Semaphore(0)

    def run_manual_sync(self):
        self.runs += 1
        self.run_started.set()
        try:
            if self.runs == 1 and self.hold_first_run is not None:
                self.hold_first_run.wait(10)
            result = self.results.pop(0) if self.results else None
            if isinstance(result, Exception):
                raise result
            return result or {"ok": True, "refresh_ok": True, "uploads_remaining": 0, "error": None}
        finally:
            self.runs_finished.release()

    def shutdown(self):
        pass


class ManualSyncWorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.fs = ICloudFS()
        self.fs.logger = Mock()
        self.fs.sync_marker_path = os.path.join(self.root, "state", "sync_done")
        self.release = threading.Event()
        self.thread = None

    def tearDown(self):
        self.release.set()
        self.fs.shutdown()
        self.fs.startup_done.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.assertFalse(self.thread.is_alive(), "icloud-manual thread did not stop")

    def _start_worker(self):
        self.thread = self.fs.start_manual_sync_worker()
        self.assertEqual(self.thread.name, "icloud-manual")
        self.assertTrue(self.thread.daemon)

    def _wait_for_marker(self):
        path = self.fs.sync_marker_path
        self.assertTrue(wait_until(lambda: os.path.exists(path), 5), "no sync_done marker")
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_a_request_made_during_startup_runs_once_startup_has_finished(self):
        engine = FakeEngine()
        self.fs.sync_engine = engine
        self._start_worker()

        self.fs.request_sync()

        self.assertFalse(engine.run_started.wait(0.2), "ran before startup finished")
        self.fs.startup_done.set()
        self.assertTrue(engine.runs_finished.acquire(timeout=5))
        marker = self._wait_for_marker()
        self.assertEqual(engine.runs, 1)
        self.assertEqual(
            set(marker),
            {
                "started_at",
                "completed_at",
                "started_monotonic",
                "completed_monotonic",
                "ok",
                "refresh_ok",
                "uploads_remaining",
                "folders_failed",
                "error",
            },
        )
        self.assertTrue(marker["ok"])

    def test_requests_made_during_a_sync_add_up_to_one_more_run(self):
        engine = FakeEngine(hold_first_run=self.release)
        self.fs.sync_engine = engine
        self.fs.startup_done.set()
        self._start_worker()

        self.fs.request_sync()
        self.assertTrue(engine.run_started.wait(5))
        for _ in range(9):
            self.fs.request_sync()
        self.release.set()

        self.assertTrue(engine.runs_finished.acquire(timeout=5))
        self.assertTrue(engine.runs_finished.acquire(timeout=5))
        self.assertFalse(self.fs.sync_requested.is_set())
        self.fs.shutdown()
        self.thread.join(timeout=5)
        self.assertEqual(engine.runs, 2)

    def test_without_an_engine_a_not_signed_in_failure_is_written(self):
        self.fs.sync_engine = None
        self.fs.startup_done.set()
        self._start_worker()
        requested_at = time.time()
        requested_monotonic = time.monotonic()

        self.fs.request_sync()

        marker = self._wait_for_marker()
        self.assertEqual(marker["ok"], False)
        self.assertEqual(marker["refresh_ok"], False)
        self.assertEqual(marker["uploads_remaining"], 0)
        self.assertEqual(marker["error"], "not signed in")
        self.assertGreaterEqual(marker["started_at"], requested_at)
        self.assertGreaterEqual(marker["completed_at"], marker["started_at"])
        self.assertGreaterEqual(marker["started_monotonic"], requested_monotonic)
        self.assertGreaterEqual(marker["completed_monotonic"], marker["started_monotonic"])
        self.fs.logger.warning.assert_called_once()

    def test_a_crashing_sync_is_reported_and_the_worker_keeps_going(self):
        engine = FakeEngine(results=[RuntimeError("boom")])
        self.fs.sync_engine = engine
        self.fs.startup_done.set()
        self._start_worker()

        self.fs.request_sync()
        self.assertTrue(engine.runs_finished.acquire(timeout=5))
        self.assertEqual(self._wait_for_marker()["error"], "boom")
        os.remove(self.fs.sync_marker_path)
        self.fs.request_sync()
        self.assertTrue(engine.runs_finished.acquire(timeout=5))

        self.assertTrue(self._wait_for_marker()["ok"])

    def test_shutdown_stops_the_worker(self):
        self.fs.startup_done.set()
        self._start_worker()

        self.fs.shutdown()

        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())


class StartupStopTests(unittest.TestCase):
    def test_the_sync_engine_is_not_started_once_a_stop_was_requested(self):
        root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.addCleanup(shutil.rmtree, root)
        fs = ICloudFS()
        fs.logger = Mock()
        fs.api = Mock()
        fs.shutdown()  # a stop signal arrived while signing in

        with mock.patch.object(ICloudSyncEngine, "start") as start:
            fs.init_local_cache(root, "lazy", "copy", 30, 300, 1, auto_sync=False)
        self.addCleanup(fs.state.conn.close)
        self.addCleanup(fs.shutdown)

        start.assert_not_called()


class SyncMarkerTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.addCleanup(shutil.rmtree, root)
        self.path = os.path.join(root, "state", "sync_done")

    def _write(self, result):
        driver.write_sync_marker(self.path, result, 100.5, 7.25)
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_marker_is_written_as_json_without_leftover_temp_files(self):
        before = time.monotonic()

        marker = self._write(
            {"ok": False, "refresh_ok": False, "uploads_remaining": 2, "folders_failed": 3, "error": None}
        )

        self.assertEqual(marker["started_at"], 100.5)
        self.assertGreater(marker["completed_at"], 100.5)
        self.assertEqual(marker["started_monotonic"], 7.25)
        self.assertGreaterEqual(marker["completed_monotonic"], before)
        self.assertEqual(marker["ok"], False)
        self.assertEqual(marker["refresh_ok"], False)
        self.assertEqual(marker["uploads_remaining"], 2)
        self.assertEqual(marker["folders_failed"], 3)
        self.assertIsNone(marker["error"])
        self.assertNotIn("advice", marker)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["sync_done"])

    def test_advice_is_passed_through(self):
        marker = self._write({"ok": False, "error": "not signed in", "advice": "Sign in again."})

        self.assertEqual(marker["advice"], "Sign in again.")
        self.assertEqual(marker["folders_failed"], 0)


class FakeClock:
    """Replaces the time module inside sync.py; sleeping advances both clocks."""

    def __init__(self):
        self.now = 1_000.0
        # time.time() and time.monotonic() count from different origins.
        self.wall_offset = 1_700_000_000.0
        self.sleeps = 0
        self.on_sleep = None

    def time(self):
        return self.now + self.wall_offset

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep()


class SyncCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-sync-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.marker_path = os.path.join(self.root, "sync_done")
        self.clock = FakeClock()
        self.kills = []
        self.driver_alive = True
        self.on_signal = None
        for target, name, value in (
            (sync, "MARKER_FILE", self.marker_path),
            (sync, "time", self.clock),
            (sync, "get_driver_pid", lambda: 4242),
            (os, "kill", self._fake_kill),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_kill(self, pid, signum):
        self.kills.append((pid, signum))
        if signum == 0 and not self.driver_alive:
            raise ProcessLookupError()
        if signum == signal.SIGUSR1 and self.on_signal is not None:
            self.on_signal()

    def _write_marker(self, value):
        with open(self.marker_path, "w", encoding="utf-8") as handle:
            json.dump(value, handle)

    def _result(self, started_after=1, **fields):
        """A marker for a run that started *started_after* seconds after now."""
        result = {
            "started_at": self.clock.time() + started_after,
            "completed_at": self.clock.time() + started_after + 5,
            "started_monotonic": self.clock.monotonic() + started_after,
            "completed_monotonic": self.clock.monotonic() + started_after + 5,
            "ok": True,
            "refresh_ok": True,
            "uploads_remaining": 0,
            "folders_failed": 0,
            "error": None,
        }
        result.update(fields)
        return result

    def _run(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["sync.py", *args]):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    sync.main()
        return raised.exception.code, stdout.getvalue(), stderr.getvalue()

    def test_success_exits_zero(self):
        self.on_signal = lambda: self._write_marker(self._result())

        code, out, err = self._run()

        self.assertEqual(code, 0, err)
        self.assertIn((4242, signal.SIGUSR1), self.kills)
        self.assertIn("Sync complete", out)

    def test_failures_exit_one_with_the_reason(self):
        cases = [
            (
                self._result(ok=False, refresh_ok=False, uploads_remaining=0, error="not signed in"),
                "Sync failed: not signed in. Run './icloudctl auth' and then './icloudctl restart'.",
            ),
            (
                self._result(ok=False, refresh_ok=False),
                "Sync failed: checking iCloud for changes failed. Check logs",
            ),
            (
                self._result(ok=False, uploads_remaining=3),
                "Sync failed: 3 local changes could not be uploaded.",
            ),
            (
                self._result(ok=False, refresh_ok=False, folders_failed=2),
                "Sync failed: 2 folders in iCloud could not be listed.",
            ),
            (
                self._result(ok=False, refresh_ok=False, uploads_remaining=1, folders_failed=1),
                "Sync failed: 1 local change could not be uploaded; 1 folder in iCloud could not be listed.",
            ),
        ]
        for marker, message in cases:
            with self.subTest(message=message):
                self.on_signal = lambda marker=marker: self._write_marker(marker)

                code, _, err = self._run("--quiet")

                self.assertEqual(code, 1)
                self.assertIn(message, err)

    def test_advice_from_the_driver_replaces_the_default_hint(self):
        self.on_signal = lambda: self._write_marker(
            self._result(ok=False, refresh_ok=False, error="not signed in", advice="Sign in again.")
        )

        code, _, err = self._run("--quiet")

        self.assertEqual(code, 1)
        self.assertIn("Sync failed: not signed in. Sign in again.", err)
        self.assertNotIn("icloudctl auth", err)

    def test_legacy_float_marker_counts_as_success(self):
        self.on_signal = lambda: self._write_marker(self.clock.time() + 3)

        code, _, err = self._run()

        self.assertEqual(code, 0, err)

    def test_results_of_runs_that_started_before_the_signal_are_ignored(self):
        # A stale result, and a run that was already going when we signaled
        # (it may have uploaded before the latest local changes), also from a
        # driver that wrote no monotonic times.
        legacy = self._result(
            started_after=-30,
            completed_at=self.clock.time() + 5,
            ok=False,
            refresh_ok=False,
        )
        del legacy["started_monotonic"], legacy["completed_monotonic"]
        old_results = [
            self._result(started_after=-100, ok=False, refresh_ok=False),
            self._result(
                started_after=-30,
                completed_at=self.clock.time() + 5,
                completed_monotonic=self.clock.monotonic() + 5,
                ok=False,
                refresh_ok=False,
            ),
            legacy,
        ]
        fresh = self._result(started_after=1)
        self.on_signal = lambda: self._write_marker(old_results.pop(0))

        def next_result():
            self._write_marker(old_results.pop(0) if old_results else fresh)

        self.clock.on_sleep = next_result

        code, _, err = self._run("--quiet")

        self.assertEqual(code, 0, err)
        self.assertEqual(self.clock.sleeps, 3)

    def test_monotonic_times_are_compared_without_slack(self):
        # Started a second before the signal: within the wall-clock slack, but
        # it may have missed the latest local changes.
        early = self._result(started_after=-1, ok=False, refresh_ok=False)
        self.on_signal = lambda: self._write_marker(early)
        self.clock.on_sleep = lambda: self._write_marker(self._result(started_after=0))

        code, _, err = self._run("--quiet")

        self.assertEqual(code, 0, err)
        self.assertEqual(self.clock.sleeps, 1)

    def test_a_wall_clock_step_does_not_hide_the_result(self):
        # The wall clock was set back an hour after the signal was sent.
        result = self._result(started_after=1)
        result["started_at"] -= 3600
        result["completed_at"] -= 3600
        self.on_signal = lambda: self._write_marker(result)

        code, _, err = self._run("--quiet", "--timeout", "10")

        self.assertEqual(code, 0, err)

    def test_without_monotonic_times_the_wall_clock_decides_with_slack(self):
        legacy = self._result(started_after=-1)
        del legacy["started_monotonic"], legacy["completed_monotonic"]
        self.on_signal = lambda: self._write_marker(legacy)

        code, _, err = self._run("--quiet", "--timeout", "10")

        self.assertEqual(code, 0, err)

    def test_driver_exiting_before_the_result_fails_fast(self):
        def driver_dies():
            self.driver_alive = False

        self.on_signal = driver_dies

        code, _, err = self._run("--quiet")

        self.assertEqual(code, 1)
        self.assertIn("stopped before the sync finished", err)

    def test_timeout_exits_one(self):
        code, _, err = self._run("--quiet", "--timeout", "10")

        self.assertEqual(code, 1)
        self.assertIn("did not complete within 10s", err)

    def test_progress_is_printed_every_minute_unless_quiet(self):
        def finish_after_90_seconds():
            if self.clock.sleeps == 45:
                self._write_marker(self._result())

        for quiet, expected_lines in ((False, 1), (True, 0)):
            with self.subTest(quiet=quiet):
                self.clock.sleeps = 0
                self.clock.on_sleep = finish_after_90_seconds
                self.on_signal = None

                code, out, err = self._run(*(["--quiet"] if quiet else []))

                self.assertEqual(code, 0, err)
                self.assertEqual(out.count("Still syncing"), expected_lines)
                if quiet:
                    self.assertEqual(out, "")


class LocalMirrorTmpCleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.tmp_dir = os.path.join(self.root, "tmp")

    def _create(self, name):
        with open(os.path.join(self.tmp_dir, name), "wb") as handle:
            handle.write(b"partial download")

    def test_leftover_partial_files_are_removed_at_startup_and_nothing_else(self):
        LocalMirror(self.root).write("/kept.txt", b"cached", 0)
        self._create(driver.PARTIAL_FILE_PREFIX + "k2j4h1x9")
        self._create("tmpk2j4_1x9")  # mkstemp()'s default name, used before
        others = ["notes.txt", "tmp-notes.txt", "tmpK2J4H1X9", "tmpk2j4h1x9.txt", ".icloud-partial"]
        for name in others:
            self._create(name)
        os.makedirs(os.path.join(self.tmp_dir, "a-directory"))

        mirror = LocalMirror(self.root)

        self.assertEqual(sorted(os.listdir(self.tmp_dir)), sorted(others + ["a-directory"]))
        self.assertEqual(mirror.read("/kept.txt", 100, 0), b"cached")

    def test_writes_and_downloads_name_their_temporary_files_with_the_prefix(self):
        mirror = LocalMirror(self.root)
        state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.addCleanup(state.conn.close)
        engine = ICloudSyncEngine(Mock(), mirror, state, Mock())
        self.addCleanup(engine.shutdown)
        state.upsert_entry(
            {
                "path": "/b.txt",
                "type": "file",
                "parent_path": "/",
                "remote_drivewsid": "file-1",
                "size": 10,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/b.txt",
            }
        )
        response = Mock()
        # The download body, whether it is read from .raw or with iter_content().
        response.raw = io.BytesIO(b"downloaded")
        response.iter_content.return_value = iter([b"downloaded"])
        engine._node_from_entry = Mock(return_value=Mock(**{"open.return_value": response}))

        with mock.patch.object(tempfile, "mkstemp", wraps=tempfile.mkstemp) as mkstemp:
            mirror.write_atomic_bytes("/a.txt", b"written")
            engine.ensure_local_file("/b.txt")

        self.assertEqual(mkstemp.call_count, 2)
        for call in mkstemp.call_args_list:
            self.assertEqual(call.kwargs, {"dir": self.tmp_dir, "prefix": driver.PARTIAL_FILE_PREFIX})
        self.assertEqual(os.listdir(self.tmp_dir), [])
        self.assertEqual(mirror.read("/b.txt", 100, 0), b"downloaded")


if __name__ == "__main__":
    unittest.main()
