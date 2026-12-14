import errno
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock
from unittest.mock import Mock

import pyicloud.exceptions
import requests
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudFailedLoginException,
)

from driver import (
    SIGN_IN_ADVICE,
    STARTUP_NETWORK_WAIT_SECONDS,
    ICloudAdapter,
    ICloudFS,
    ICloudSyncEngine,
    LocalMirror,
    ReauthRequired,
    SyncState,
)


def dns_failure():
    """What the partition probe raises when DNS is not up yet."""
    return requests.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='setup.icloud.com', port=443): Max retries exceeded "
        "(Caused by NameResolutionError: Temporary failure in name resolution)"
    )


def sign_in_connection_error():
    """What pyicloud raises when a sign-in request cannot reach Apple."""
    cls = getattr(pyicloud.exceptions, "PyiCloudConnectionException", None)
    if cls is None:  # Older pyicloud releases let the requests error through.
        return requests.exceptions.ConnectionError("Request failed to iCloud")
    return cls("Request failed to iCloud")


def bare(cls):
    """Create an exception without its constructor, whose signature varies by pyicloud version."""
    return cls.__new__(cls)


class FakeClock:
    """A monotonic clock that only moves when sleep() is called."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if len(self.sleeps) >= 50:
            raise AssertionError("the startup retry loop does not stop")
        self.sleeps.append(seconds)
        self.now += seconds


class StartupSignInTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-signin-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.addCleanup(mock.patch.stopall)
        self.clock = FakeClock()
        self.fs = ICloudFS()
        self.fs.logger = Mock()
        self.fs._sleep = self.clock.sleep
        self.fs._monotonic = self.clock.monotonic
        self.probe = mock.patch("requests.post", return_value=Mock(headers={})).start()
        self.service_class = mock.patch("driver.PyiCloudService").start()
        self.api = self.service_class.return_value
        self.api.requires_2fa = False
        self.api.requires_2sa = False
        # Like the systemd service: there is no terminal to type a code into.
        mock.patch("sys.stdin", io.StringIO()).start()

    def init_icloud(self, require_session=False):
        self.fs.init_icloud(
            "user@example.com",
            "not-a-password",
            os.path.join(self.root, "cache"),
            os.path.join(self.root, "cookies"),
            require_session=require_session,
        )

    def logged(self, level):
        calls = getattr(self.fs.logger, level).call_args_list
        return [call.args[0] % call.args[1:] for call in calls]

    def unauthenticated_line(self):
        lines = [line for line in self.logged("error") if "UNAUTHENTICATED mode" in line]
        self.assertEqual(len(lines), 1, self.logged("error"))
        return lines[0]

    def assert_fails_without_retry(self, exc, reason, advice):
        self.api.authenticate.side_effect = exc

        self.init_icloud()

        self.assertIsNone(self.fs.api)
        self.assertEqual(self.fs.auth_failure["reason"], reason)
        self.assertEqual(self.fs.auth_failure["exc_type"], type(exc).__name__)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.api.authenticate.call_count, 1)
        self.assertIn(advice, self.unauthenticated_line())

    def test_network_errors_are_retried_until_sign_in_succeeds(self):
        self.probe.side_effect = [
            dns_failure(),
            Mock(headers={"x-apple-user-partition": "42"}),
            Mock(headers={"x-apple-user-partition": "42"}),
        ]
        self.api.authenticate.side_effect = [sign_in_connection_error(), None]

        self.init_icloud()

        self.assertIs(self.fs.api, self.api)
        self.assertIsNone(self.fs.auth_failure)
        self.assertEqual(self.api._setup_endpoint, "https://p42-setup.icloud.com/setup/ws/1")
        self.assertEqual(self.clock.sleeps, [5, 10])
        self.assertEqual(self.probe.call_count, 3)
        self.assertEqual(self.api.authenticate.call_count, 2)
        warnings = self.logged("warning")
        self.assertEqual(len(warnings), 2)
        self.assertTrue(warnings[0].startswith("Can't reach iCloud yet (attempt 1): "), warnings[0])
        self.assertTrue(warnings[0].endswith("; retrying in 5s"), warnings[0])
        self.assertTrue(warnings[1].startswith("Can't reach iCloud yet (attempt 2): "), warnings[1])
        self.assertEqual(self.logged("error"), [])

    def test_requests_get_timeouts_from_the_first_one_on(self):
        mounted = []
        self.api.session.mount.side_effect = lambda prefix, adapter: mounted.append((prefix, type(adapter)))
        self.api.authenticate.side_effect = lambda: self.assertEqual(mounted, [("https://", ICloudAdapter)])

        self.init_icloud()

        self.api.authenticate.assert_called_once_with()
        self.assertIsNone(self.fs.auth_failure)

    def test_still_offline_after_the_wait_starts_unauthenticated(self):
        self.probe.side_effect = dns_failure()

        self.init_icloud()

        self.assertIsNone(self.fs.api)
        # Attempts at 0, 5, 15, 35, 75 and 120 s.
        self.assertEqual(self.clock.sleeps, [5, 10, 20, 40, 45])
        self.assertEqual(sum(self.clock.sleeps), STARTUP_NETWORK_WAIT_SECONDS)
        self.assertEqual(self.probe.call_count, 6)
        self.service_class.assert_not_called()
        self.assertEqual(self.fs.auth_failure["reason"], "offline_at_startup")
        self.assertEqual(self.fs.auth_failure["exc_type"], "ConnectionError")
        self.assertIsInstance(self.fs.auth_failure["at"], float)
        line = self.unauthenticated_line()
        self.assertIn("Couldn't reach iCloud at startup", line)
        self.assertIn("./icloudctl restart", line)
        self.assertNotIn("reauth", line)

    def test_time_spent_in_attempts_counts_toward_the_wait(self):
        def slow_dns_failure(*args, **kwargs):
            self.clock.now += 10  # The probe's own timeout.
            raise dns_failure()

        self.probe.side_effect = slow_dns_failure

        self.init_icloud()

        # Attempts at 0, 15, 35, 65 and 115 s; the last one fails at 125 s.
        self.assertEqual(self.clock.sleeps, [5, 10, 20, 40])
        self.assertEqual(self.probe.call_count, 5)
        self.assertEqual(self.fs.auth_failure["reason"], "offline_at_startup")

    def test_stop_signal_during_the_wait_is_not_swallowed(self):
        # main()'s SIGTERM handler raises SystemExit, which lands in the sleep.
        def stop(seconds):
            raise SystemExit(0)

        self.fs._sleep = stop
        self.probe.side_effect = dns_failure()

        with self.assertRaises(SystemExit):
            self.init_icloud()

        self.assertEqual(self.probe.call_count, 1)
        self.assertIsNone(self.fs.auth_failure)
        self.assertEqual(self.logged("error"), [])

    def test_interactive_start_fails_fast_and_raises(self):
        self.probe.side_effect = dns_failure()

        with self.assertRaises(requests.exceptions.ConnectionError):
            self.init_icloud(require_session=True)

        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.probe.call_count, 1)
        self.assertEqual(self.fs.auth_failure["reason"], "offline_at_startup")
        self.assertEqual(self.logged("warning"), [])

    def test_locked_account(self):
        cls = getattr(pyicloud.exceptions, "PyiCloudAccountLockedException", None)
        if cls is None:
            self.skipTest("this pyicloud release has no PyiCloudAccountLockedException")
        self.assert_fails_without_retry(bare(cls), "account_locked", "iforgot.apple.com")

    def test_rejected_password(self):
        config_path = os.path.join(self.root, "config.yaml")
        for path, named in ((config_path, config_path), (None, "the config file")):
            with self.subTest(config_path=path):
                self.fs.logger.reset_mock()
                self.api.authenticate.reset_mock()
                self.fs.config_path = path

                self.assert_fails_without_retry(
                    PyiCloudFailedLoginException("Invalid email/password combination."),
                    "bad_credentials",
                    "Correct the username or password in %s if needed, then run './icloudctl reauth'." % named,
                )

                line = self.unauthenticated_line()
                self.assertIn("or its sign-in service failed (see the error above)", line)
                self.assertNotIn("configure", line)

    def test_failed_sign_in_shows_the_error_underneath(self):
        # pyicloud raises this from any failed signin/complete request.
        hidden = PyiCloudFailedLoginException("Invalid email/password combination.")
        hidden.__cause__ = PyiCloudAPIResponseException("Service Unavailable", 503)
        # Here the message already includes the error it was raised from.
        cause = PyiCloudAPIResponseException("Service Unavailable", 503)
        shown = PyiCloudFailedLoginException("Failed to initiate srp authentication.", cause)
        shown.__cause__ = cause
        cases = [
            (hidden, "Invalid email/password combination. (Service Unavailable (503))"),
            (shown, str(shown)),
        ]
        for exc, expected in cases:
            with self.subTest(error=str(exc)):
                self.fs.logger.reset_mock()
                self.api.authenticate.reset_mock()

                self.assert_fails_without_retry(exc, "bad_credentials", "./icloudctl reauth")

                self.assertEqual(self.logged("error")[0], "Failed to connect to iCloud: " + expected)

    def test_new_terms_to_accept(self):
        cls = getattr(pyicloud.exceptions, "PyiCloudAcceptTermsException", None)
        if cls is None:
            self.skipTest("this pyicloud release has no PyiCloudAcceptTermsException")
        self.assert_fails_without_retry(
            cls("You must accept the updated terms of service to continue."),
            "terms_required",
            "./icloudctl reauth --accept-terms",
        )

    def test_sign_in_that_needs_a_person(self):
        cases = [
            bare(PyiCloud2FARequiredException),
            PyiCloudAPIResponseException("Authentication required for Account.", 421),
        ]
        for exc in cases:
            with self.subTest(error=type(exc).__name__):
                self.fs.logger.reset_mock()
                self.api.authenticate.reset_mock()
                self.assert_fails_without_retry(exc, "reauth_required", "./icloudctl reauth")

    def test_2fa_without_a_terminal_raises_reauth_required(self):
        self.api.requires_2fa = True

        self.init_icloud()

        self.assertIsNone(self.fs.api)
        self.assertEqual(self.fs.auth_failure["reason"], "reauth_required")
        self.assertEqual(self.fs.auth_failure["exc_type"], "ReauthRequired")
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("./icloudctl reauth", self.unauthenticated_line())
        failed = self.logged("error")[0]
        self.assertTrue(failed.startswith("Failed to connect to iCloud: 2FA required"), failed)
        self.assertIn("Run './icloudctl reauth' to establish a trusted session.", failed)

    def test_reauth_required_is_still_a_runtime_error_for_interactive_callers(self):
        for flag in ("requires_2fa", "requires_2sa"):
            with self.subTest(flag=flag):
                self.api.requires_2fa = flag == "requires_2fa"
                self.api.requires_2sa = flag == "requires_2sa"

                with self.assertRaises(ReauthRequired) as caught:
                    self.init_icloud(require_session=True)

                self.assertIsInstance(caught.exception, RuntimeError)
                self.assertIn("no interactive terminal", str(caught.exception))

    def test_code_that_does_not_verify_at_a_terminal_raises_reauth_required(self):
        self.api.requires_2fa = True
        self.api.validate_2fa_code.return_value = False
        terminal = Mock()
        terminal.isatty.return_value = True
        mock.patch("sys.stdin", terminal).start()
        mock.patch("sys.stdout", io.StringIO()).start()
        mock.patch("builtins.input", return_value="000000").start()

        with self.assertRaises(ReauthRequired) as caught:
            self.init_icloud(require_session=True)

        self.assertIn("Additional authentication still required", str(caught.exception))
        self.api.validate_2fa_code.assert_called_once_with("000000")
        self.assertEqual(self.fs.auth_failure["reason"], "reauth_required")
        self.assertEqual(self.clock.sleeps, [])

    def test_server_errors_suggest_restarting_later(self):
        cases = [
            PyiCloudAPIResponseException("Service Unavailable", 503),
            PyiCloudAPIResponseException("Internal Server Error", 500),
            PyiCloudAPIResponseException("Too Many Requests", 429),
        ]
        for exc in cases:
            with self.subTest(error=str(exc)):
                self.fs.logger.reset_mock()
                self.api.authenticate.reset_mock()
                self.assert_fails_without_retry(
                    exc, "server_error", "Apple's servers returned an error; try './icloudctl restart' later."
                )
                self.assertNotIn("reauth", self.unauthenticated_line())

    def test_broken_install_suggests_restart_or_init(self):
        cases = [
            OSError("Could not find a suitable TLS CA certificate bundle, invalid path: /moved/cacert.pem"),
            ImportError("No module named 'srp'"),
        ]
        for exc in cases:
            with self.subTest(error=repr(exc)):
                self.fs.logger.reset_mock()
                self.api.authenticate.reset_mock()
                self.assert_fails_without_retry(exc, "environment_error", "./icloudctl init")
                self.assertIn("./icloudctl restart", self.unauthenticated_line())

    def test_unexpected_errors_are_not_retried(self):
        self.assert_fails_without_retry(
            ValueError("unexpected"),
            "unknown",
            "See the error above; if it persists, run './icloudctl reauth'.",
        )


class SignInAdviceTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-advice-test-")
        self.addCleanup(shutil.rmtree, self.root)
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.addCleanup(self.state.conn.close)
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "size": 5,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )
        self.fs = ICloudFS()
        self.fs.logger = Mock()
        self.fs.mirror = self.mirror
        self.fs.state = self.state

    def hydrate_warnings(self):
        self.fs.logger.reset_mock()
        self.assertEqual(self.fs.open("/docs/a.txt", os.O_RDONLY), -errno.EIO)
        self.assertEqual(self.fs.read("/docs/a.txt", 5, 0), -errno.EIO)
        calls = self.fs.logger.warning.call_args_list
        return [call.args[0] % call.args[1:] for call in calls]

    def test_cannot_hydrate_warnings_give_the_recorded_advice(self):
        warnings = self.hydrate_warnings()

        self.assertEqual(len(warnings), 2)
        for warning in warnings:
            self.assertIn("Cannot hydrate /docs/a.txt: no iCloud session.", warning)
            self.assertIn("./icloudctl reauth", warning)

        self.fs.auth_failure = {"reason": "offline_at_startup", "exc_type": "ConnectionError", "at": 0.0}
        warnings = self.hydrate_warnings()

        self.assertEqual(len(warnings), 2)
        for warning in warnings:
            self.assertIn("./icloudctl restart", warning)
            self.assertNotIn("reauth", warning)

        self.fs.config_path = os.path.join(self.root, "config.yaml")
        self.fs.auth_failure = {
            "reason": "bad_credentials",
            "exc_type": "PyiCloudFailedLoginException",
            "at": 0.0,
        }
        warnings = self.hydrate_warnings()

        self.assertEqual(len(warnings), 2)
        for warning in warnings:
            self.assertIn("password in %s if needed" % self.fs.config_path, warning)

    def test_session_expired_warning_points_at_reauth(self):
        expired = PyiCloudAPIResponseException("Authentication required for Account.", 421)
        cases = [(expired, "Run './icloudctl reauth'.")]
        terms = getattr(pyicloud.exceptions, "PyiCloudAcceptTermsException", None)
        if terms is not None:
            new_terms = terms("You must accept the updated terms of service to continue.")
            cases.append((new_terms, SIGN_IN_ADVICE["terms_required"]))
        for exc, ending in cases:
            with self.subTest(error=type(exc).__name__):
                logger = Mock()
                engine = ICloudSyncEngine(Mock(), self.mirror, self.state, logger)
                self.addCleanup(engine.shutdown)

                engine._note_api_error(exc, "download", "/docs/a.txt")

                (call,) = logger.warning.call_args_list
                message = call.args[0] % call.args[1:]
                self.assertIn("iCloud session expired", message)
                self.assertTrue(message.endswith("until it is valid again. " + ending), message)


if __name__ == "__main__":
    unittest.main()
