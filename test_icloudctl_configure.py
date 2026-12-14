"""Tests for `icloudctl configure`.

Every test runs the real icloudctl script with a temporary HOME, stub service
and mount commands first on PATH, a temporary XDG_RUNTIME_DIR and an
unreachable D-Bus session bus, so nothing outside the temporary directory is
touched. A few tests also shadow awk or mv with a short script to make that
step fail or wait.
"""
import os
import select
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import unittest

import yaml

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
ICLOUDCTL = os.path.join(REPO_DIR, "icloudctl")
EXAMPLE_CONFIG = os.path.join(REPO_DIR, "config.example.yaml")
STUBBED_COMMANDS = (
    "systemctl", "journalctl", "loginctl", "fusermount", "fusermount3", "mountpoint", "python3",
)

CUSTOM_CONFIG = """\
# Edited by hand.
# username: "work@example.com"
username: "old@example.com"
password: "old password"
# password: "an older one"

cache_dir: "/srv/icloud-cache"  # bigger disk
cookie_dir: "~/.config/icloud-linux/cookies"
warmup_mode: "lazy"
upload_interval_seconds: 120
auto_sync: false

sync_paths:
  - /Documents
  - "/Desktop/Project Notes"
exclude_paths:
  - /Documents/Archive  # too big

fuse_options:
  allow_other: false
  ro: true
  nonempty: true
"""

PASSWORDS = (
    'double "quotes"',
    "back\\slash, a literal \\n and a trailing backslash \\",
    "dollar $HOME $(id) ${PATH}",
    "hash # not a comment",
    "back`tick`",
    "inner spaces and a\ttab",
    "  leading and trailing spaces  ",
    "non-ASCII p\u00e4ssw\u00f6rd \u043f\u0430\u0440\u043e\u043b\u044c \u5bc6\u7801 \U0001F511",
    "yaml-ish: {a: [b]} & * ! | > ' % @ ---",
)


class IcloudctlConfigureTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.home = os.path.join(self.root, "home")
        self.config_dir = os.path.join(self.home, ".config", "icloud-linux")
        self.config_file = os.path.join(self.config_dir, "config.yaml")
        self.stub_log = os.path.join(self.root, "stub-calls.log")
        self.fake_dir = os.path.join(self.root, "fakes")
        stub_dir = os.path.join(self.root, "stubs")
        runtime_dir = os.path.join(self.root, "runtime")
        os.makedirs(self.home)
        os.makedirs(self.fake_dir)
        os.makedirs(stub_dir)
        os.makedirs(runtime_dir, mode=0o700)
        for name in STUBBED_COMMANDS:
            path = os.path.join(stub_dir, name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('#!/bin/sh\necho "%s $*" >> %s\n' % (name, shlex.quote(self.stub_log)))
            os.chmod(path, 0o755)
        self.env = {
            "HOME": self.home,
            "PATH": os.pathsep.join((stub_dir, self.fake_dir, os.environ.get("PATH", os.defpath))),
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
        }

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_configure(self, stdin, *args, lc_all="C.UTF-8", umask=-1):
        result = subprocess.run(
            ["bash", ICLOUDCTL, "configure", *args],
            input=stdin.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(self.env, LC_ALL=lc_all),
            umask=umask,
            timeout=30,
        )
        self.assert_no_stub_ran()
        return result.returncode, result.stdout.decode("utf-8")

    def assert_no_stub_ran(self):
        if os.path.exists(self.stub_log):
            with open(self.stub_log, encoding="utf-8") as handle:
                self.fail("configure ran a stubbed command:\n" + handle.read())

    def fake_command(self, name, script):
        """Shadow a real command with a shell script and return its path."""
        path = os.path.join(self.fake_dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n" + script)
        os.chmod(path, 0o755)
        return path

    def assert_config_unchanged(self, text, mode=0o600):
        self.assertEqual(self.config_mode(), mode)
        if not mode & stat.S_IRUSR:
            os.chmod(self.config_file, mode | stat.S_IRUSR)
        self.assertEqual(self.read_config(), text)
        self.assertEqual(os.listdir(self.config_dir), ["config.yaml"])

    def write_config(self, text, mode=0o600):
        os.makedirs(self.config_dir, exist_ok=True)
        with open(self.config_file, "wb") as handle:
            handle.write(text.encode("utf-8"))
        os.chmod(self.config_file, mode)

    def read_config(self):
        with open(self.config_file, "rb") as handle:
            return handle.read().decode("utf-8")

    def config_mode(self):
        return stat.S_IMODE(os.stat(self.config_file).st_mode)

    def test_init_writes_paths_that_systemd_reads_back_unchanged(self):
        checkout = os.path.join(self.root, 'a $HOME ${HOME} 100% "b')
        os.makedirs(os.path.join(checkout, ".venv", "bin"))
        for name in ("python", "pip"):
            path = os.path.join(checkout, ".venv", "bin", name)
            shutil.copy(os.path.join(self.root, "stubs", "systemctl"), path)
        for name in ("icloudctl", "config.example.yaml"):
            shutil.copy(os.path.join(REPO_DIR, name), checkout)
        mount_dir = os.path.join(self.home, "my $HOME ${HOME}")
        subprocess.run(
            ["bash", os.path.join(checkout, "icloudctl"), "init", mount_dir],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30, check=True,
        )
        with open(os.path.join(self.home, ".config", "systemd", "user", "icloud.service"), encoding="utf-8") as handle:
            unit = dict(line.split("=", 1) for line in handle.read().splitlines() if "=" in line)

        program, *arguments = [word.replace("%%", "%") for word in shlex.split(unit["ExecStart"])]
        # systemd turns "$$" into "$" in arguments, but not in the program's path.
        self.assertEqual(program, os.path.join(checkout, ".venv", "bin", "python"))
        self.assertNotIn("$", "".join(arguments).replace("$$", ""))
        self.assertEqual(
            [argument.replace("$$", "$") for argument in arguments],
            [os.path.join(checkout, "driver.py"), "-f", "-c", self.config_file, mount_dir],
        )
        for key in ("ExecStartPre", "ExecStop", "ExecStopPost"):
            self.assertEqual(shlex.split(unit[key])[-1], arguments[-1])

    def test_update_changes_only_the_credential_lines(self):
        self.write_config(CUSTOM_CONFIG)

        code, output = self.run_configure("new password\n", "new@example.com")

        self.assertEqual(code, 0, output)
        self.assertIn(
            "Updated Apple ID and password in %s; other settings were kept." % self.config_file,
            output,
        )
        expected = CUSTOM_CONFIG.replace(
            'username: "old@example.com"\n', 'username: "new@example.com"\n'
        ).replace('password: "old password"\n', 'password: "new password"\n')
        self.assertEqual(self.read_config(), expected)
        config = yaml.safe_load(self.read_config())
        self.assertEqual(config["username"], "new@example.com")
        self.assertEqual(config["password"], "new password")

    def test_special_characters_round_trip_through_yaml(self):
        apple_id = 'first.last+"tag"\\x@example.com'
        self.write_config(CUSTOM_CONFIG)

        for lc_all in ("C.UTF-8", "C"):
            for password in PASSWORDS:
                with self.subTest(lc_all=lc_all, password=password):
                    code, output = self.run_configure(password + "\n", apple_id, lc_all=lc_all)

                    self.assertEqual(code, 0, output)
                    self.assertNotIn(password, output)
                    config = yaml.safe_load(self.read_config())
                    self.assertEqual(config["password"], password)
                    self.assertEqual(config["username"], apple_id)

    def test_line_breaks_are_rejected_without_touching_the_config(self):
        # read stops at the first newline, so a line break can only reach the
        # password as a carriage return, for example from CRLF input.
        cases = (
            ("carriage return in password", "pass\rword\n", ("new@example.com",)),
            ("CRLF-terminated password", "password\r\n", ("new@example.com",)),
            ("newline in Apple ID", "password\n", ("new\n@example.com",)),
        )

        for label, stdin, args in cases:
            with self.subTest(label):
                self.write_config(CUSTOM_CONFIG)

                code, output = self.run_configure(stdin, *args)

                self.assertNotEqual(code, 0)
                self.assertIn("must not contain newlines", output)
                self.assertEqual(self.read_config(), CUSTOM_CONFIG)
                self.assertEqual(self.config_mode(), 0o600)
                self.assertEqual(os.listdir(self.config_dir), ["config.yaml"])

    def test_other_control_characters_are_rejected_but_tabs_are_kept(self):
        self.write_config(CUSTOM_CONFIG)

        code, output = self.run_configure("pa\x1bss\n", "new@example.com")

        self.assertNotEqual(code, 0)
        self.assertIn("must not contain control characters", output)
        self.assertEqual(self.read_config(), CUSTOM_CONFIG)

        code, output = self.run_configure("pa\tss\n", "new@example.com")

        self.assertEqual(code, 0, output)
        self.assertEqual(yaml.safe_load(self.read_config())["password"], "pa\tss")

    def test_rejected_password_does_not_create_a_config(self):
        code, output = self.run_configure("pass\rword\n", "new@example.com")

        self.assertNotEqual(code, 0)
        self.assertIn("must not contain newlines", output)
        self.assertFalse(os.path.exists(self.config_file))

    def test_credential_lines_are_replaced_in_place_or_appended(self):
        new = 'username: "new@example.com"\npassword: "secret"\n'
        cases = (
            ("both missing", "auto_sync: false\n", "auto_sync: false\n" + new),
            (
                "password missing",
                'username: "old"\nauto_sync: false\n',
                'username: "new@example.com"\nauto_sync: false\npassword: "secret"\n',
            ),
            ("no final newline", "fuse_options:\n  ro: false", "fuse_options:\n  ro: false\n" + new),
            ("empty file", "", new),
            (
                "duplicate keys and a space or tab before the colon",
                "username : a\npassword : b\nusername\t: c\npassword\t: d\n",
                new + new,
            ),
        )

        for label, original, expected in cases:
            with self.subTest(label):
                self.write_config(original)

                code, output = self.run_configure("secret\n", "new@example.com")

                self.assertEqual(code, 0, output)
                self.assertEqual(self.read_config(), expected)
                config = yaml.safe_load(self.read_config())
                self.assertEqual(config["username"], "new@example.com")
                self.assertEqual(config["password"], "secret")

    def test_multi_line_values_are_replaced_whole(self):
        # The indented lines under a replaced key belong to its old value and
        # are dropped with it. Blank lines after the old value are kept.
        new = 'username: "new@example.com"\npassword: "secret"\n'
        settings = "# Sync settings\nauto_sync: false\nsync_paths:\n  - /Documents\n"
        cases = (
            (
                "block scalar with a blank line inside",
                'username: "old@example.com"\npassword: |\n  old\n\n  secret\n\n' + settings,
                new + "\n" + settings,
            ),
            (
                "folded block scalar",
                'password: >-\n  old\n  secret\ncache_dir: "/srv/icloud-cache"\n',
                'password: "secret"\ncache_dir: "/srv/icloud-cache"\nusername: "new@example.com"\n',
            ),
            (
                "values on the next line",
                'username:\n  old@example.com\npassword:\n  "old secret"\nfuse_options:\n  ro: true\n',
                new + "fuse_options:\n  ro: true\n",
            ),
            (
                "double-quoted value over two lines",
                'password: "old\n  secret"\nwarmup_mode: "lazy"\n',
                'password: "secret"\nwarmup_mode: "lazy"\nusername: "new@example.com"\n',
            ),
        )

        for label, original, expected in cases:
            with self.subTest(label):
                self.assertIsInstance(yaml.safe_load(original), dict)
                self.write_config(original)

                code, output = self.run_configure("secret\n", "new@example.com")

                self.assertEqual(code, 0, output)
                self.assertEqual(self.read_config(), expected)
                config = yaml.safe_load(self.read_config())
                self.assertEqual(config["username"], "new@example.com")
                self.assertEqual(config["password"], "secret")

    def test_long_password_wrapped_by_yaml_dump_is_replaced_whole(self):
        settings = {
            "username": "old@example.com",
            "password": " ".join(["correct horse battery staple"] * 4),
            "auto_sync": False,
            "sync_paths": ["/Documents"],
        }
        original = yaml.safe_dump(settings)
        self.assertIn("\n  ", original, "expected PyYAML to wrap the long password")
        self.write_config(original)

        code, output = self.run_configure("secret\n", "new@example.com")

        self.assertEqual(code, 0, output)
        self.assertEqual(
            yaml.safe_load(self.read_config()),
            dict(settings, username="new@example.com", password="secret"),
        )

    def test_fresh_install_creates_the_config_from_the_example(self):
        code, output = self.run_configure("secret\n", "new@example.com")

        self.assertEqual(code, 0, output)
        self.assertIn(
            "Created %s from config.example.yaml with your Apple ID and password." % self.config_file,
            output,
        )
        self.assertEqual(self.config_mode(), 0o600)
        self.assertEqual(os.listdir(self.config_dir), ["config.yaml"])
        with open(EXAMPLE_CONFIG, encoding="utf-8") as handle:
            example_text = handle.read()
        expected = "".join(
            'username: "new@example.com"\n' if line.startswith("username:")
            else 'password: "secret"\n' if line.startswith("password:")
            else line
            for line in example_text.splitlines(keepends=True)
        )
        self.assertEqual(self.read_config(), expected)
        config = yaml.safe_load(self.read_config())
        example = yaml.safe_load(example_text)
        self.assertEqual(config.pop("username"), "new@example.com")
        self.assertEqual(config.pop("password"), "secret")
        del example["username"], example["password"]
        self.assertEqual(config, example)

    def test_update_leaves_mode_0600_and_is_idempotent(self):
        # A read-only config is replaced too, because only the directory has
        # to be writable.
        for mode in (0o644, 0o400):
            with self.subTest(mode=oct(mode)):
                self.write_config(CUSTOM_CONFIG, mode=mode)

                code, output = self.run_configure("secret\n", "me@example.com")
                self.assertEqual(code, 0, output)
                first = self.read_config()
                self.assertEqual(self.config_mode(), 0o600)
                code, output = self.run_configure("secret\n", "me@example.com")

                self.assertEqual(code, 0, output)
                self.assertEqual(self.read_config(), first)
                self.assertEqual(self.config_mode(), 0o600)
                self.assertEqual(os.listdir(self.config_dir), ["config.yaml"])

    def test_restrictive_umask_still_updates_the_config(self):
        # mktemp applies the umask to the temp file, so without configure's
        # own umask 077 a umask of 0277 would make the temp file read-only.
        self.write_config(CUSTOM_CONFIG)

        code, output = self.run_configure("secret\n", "new@example.com", umask=0o277)

        self.assertEqual(code, 0, output)
        self.assertEqual(yaml.safe_load(self.read_config())["password"], "secret")
        self.assertEqual(self.config_mode(), 0o600)
        self.assertEqual(os.listdir(self.config_dir), ["config.yaml"])

    @unittest.skipIf(os.geteuid() == 0, "root can read a mode 000 file")
    def test_unreadable_config_is_left_unchanged(self):
        self.write_config(CUSTOM_CONFIG, mode=0o000)

        code, output = self.run_configure("secret\n", "new@example.com")

        self.assertEqual(code, 1, output)
        self.assertIn("Could not update %s; it was left unchanged." % self.config_file, output)
        self.assert_config_unchanged(CUSTOM_CONFIG, mode=0o000)

    @unittest.skipIf(os.geteuid() == 0, "root can write to a read-only directory")
    def test_read_only_config_directory_is_reported(self):
        self.write_config(CUSTOM_CONFIG)
        os.chmod(self.config_dir, 0o500)
        try:
            code, output = self.run_configure("secret\n", "new@example.com")
        finally:
            os.chmod(self.config_dir, 0o700)

        self.assertEqual(code, 1, output)
        self.assertIn("Could not create a temporary file next to %s" % self.config_file, output)
        self.assertEqual(self.read_config(), CUSTOM_CONFIG)

    def test_failed_write_or_move_leaves_the_config_unchanged(self):
        cases = (
            # Some awks, busybox awk among them, exit 0 when a write fails,
            # for example on a full disk, and leave the temp file empty.
            ("awk writes nothing", "awk", "exit 0\n"),
            ("mv fails", "mv", "exit 1\n"),
        )

        for label, command, script in cases:
            with self.subTest(label):
                self.write_config(CUSTOM_CONFIG)
                fake = self.fake_command(command, script)

                try:
                    code, output = self.run_configure("secret\n", "new@example.com")
                finally:
                    os.remove(fake)

                self.assertEqual(code, 1, output)
                self.assertIn("Could not update %s; it was left unchanged." % self.config_file, output)
                self.assert_config_unchanged(CUSTOM_CONFIG)

    def test_interrupted_update_leaves_the_config_unchanged(self):
        # Ctrl-C sends SIGINT to the whole foreground process group. This awk
        # reports that it started, then waits for more input that never comes.
        self.fake_command("awk", "echo awk started >&2\nexec cat >/dev/null\n")
        self.write_config(CUSTOM_CONFIG)
        process = subprocess.Popen(
            ["bash", ICLOUDCTL, "configure", "new@example.com"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(self.env, LC_ALL="C.UTF-8"),
            start_new_session=True,
        )
        try:
            process.stdin.write(b"secret\n")
            process.stdin.flush()
            output = b""
            while b"awk started" not in output:
                ready, _, _ = select.select([process.stdout], [], [], 30)
                self.assertTrue(ready, "awk did not start; output so far: %r" % output)
                chunk = os.read(process.stdout.fileno(), 4096)
                self.assertTrue(chunk, "configure exited early: %r" % output)
                output += chunk
            os.killpg(process.pid, signal.SIGINT)
            rest, _ = process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()

        self.assertNotEqual(process.returncode, 0, output + rest)
        self.assert_no_stub_ran()
        self.assert_config_unchanged(CUSTOM_CONFIG)

    def test_prompts_for_the_apple_id_when_not_given(self):
        self.write_config(CUSTOM_CONFIG)

        code, output = self.run_configure("  prompted@example.com  \n  spaced secret  \n")

        self.assertEqual(code, 0, output)
        config = yaml.safe_load(self.read_config())
        self.assertEqual(config["username"], "prompted@example.com")
        self.assertEqual(config["password"], "  spaced secret  ")

    def test_symlinked_config_is_updated_through_the_link(self):
        real_dir = os.path.join(self.root, "dotfiles")
        real_file = os.path.join(real_dir, "config.yaml")
        os.makedirs(real_dir)
        with open(real_file, "w", encoding="utf-8") as handle:
            handle.write(CUSTOM_CONFIG)
        os.chmod(real_file, 0o600)
        os.makedirs(self.config_dir)
        os.symlink(real_file, self.config_file)

        code, output = self.run_configure("secret\n", "new@example.com")

        self.assertEqual(code, 0, output)
        self.assertTrue(os.path.islink(self.config_file))
        with open(real_file, encoding="utf-8") as handle:
            config = yaml.safe_load(handle)
        self.assertEqual(config["password"], "secret")
        self.assertEqual(stat.S_IMODE(os.stat(real_file).st_mode), 0o600)
        self.assertEqual(os.listdir(real_dir), ["config.yaml"])


if __name__ == "__main__":
    unittest.main()
