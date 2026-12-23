"""Tests of install.sh: the real script, installing into a temporary directory
(SKYWATCH_INSTALL_ROOT) with stand-ins for nginx, systemctl and the like.

Skipped as root, so a mistake here can never touch the real system; install.sh
itself runs the tests as root.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

SOURCE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = ["skywatch.py", "install.sh", "README.md", "www/index.html", "deploy/skywatch.cron",
         "deploy/nginx-skywatch.conf", "deploy/logrotate-skywatch"]
SITE = "server {\n    listen 80;\n    include snippets/skywatch.conf;\n}\n"

STUBS = {
    "id": "echo 0",
    "chown": "exit 0",
    "cron": "exit 0",
    "systemctl": 'echo "systemctl $*" >> "$CALLS"',
    "nginx": 'echo "nginx $*" >> "$CALLS"; exit "${NGINX_RC:-0}"',
    # Without the owner options, which need root.
    "install": """args=(); while [ $# -gt 0 ]; do case $1 in -o|-g) shift 2;; *) args+=("$1"); shift;; esac; done
exec "$REAL_INSTALL" "${args[@]}" """,
    # No unit tests inside the unit tests, and no network.
    "python3": """case " $* " in
*" -m unittest "*) exit "${UNIT_RC:-0}";;
*" --force-window "*) echo "live $1" >> "$CALLS"; [ -e "$SKYWATCH_INSTALL_ROOT/opt/skywatch/new" ] && exit 9; exit "${LIVE_RC:-0}";;
esac
exec "$REAL_PYTHON" "$@" """,
}


@unittest.skipIf(os.geteuid() == 0, "never as root")
@unittest.skipUnless(shutil.which("git"), "needs git")
class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.src, self.bin = (os.path.join(tmp.name, d) for d in ("root", "src", "bin"))
        self.calls_file = os.path.join(tmp.name, "calls")
        for d in ("etc/nginx/sites-enabled", "etc/nginx/snippets", "etc/skywatch", "etc/cron.d",
                  "etc/logrotate.d", "var/log", "root"):
            os.makedirs(os.path.join(self.root, d))
        self.put("etc/nginx/sites-enabled/web", SITE)
        self.put("etc/skywatch/ntfy.env", "NTFY_TOKEN=tk_example\nNTFY_TOPIC=example\n")
        os.mkdir(self.bin)
        for name, body in STUBS.items():
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(f"#!/bin/bash\n{body}\n")
            os.chmod(path, 0o755)
        for f in FILES:
            os.makedirs(os.path.dirname(os.path.join(self.src, f)), exist_ok=True)
            shutil.copy(os.path.join(SOURCE, f), os.path.join(self.src, f))
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "CALLS": self.calls_file,
                    "SKYWATCH_INSTALL_ROOT": self.root, "REAL_INSTALL": shutil.which("install"),
                    "REAL_PYTHON": shutil.which("python3"),
                    "SKYWATCH_TOKEN_FILE": os.path.join(self.root, "etc/skywatch/ntfy.env")}
        for name in ("SKYWATCH_NGINX_SITE", "SKYWATCH_PUBLIC_URL", "SKYWATCH_TEST_NTFY", "SKYWATCH_NTFY_TOPIC"):
            self.env.pop(name, None)
        git = ["git", "-C", self.src, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        for cmd in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run(git + cmd, check=True, capture_output=True)

    def put(self, path, text):
        path = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def get(self, path):
        with open(os.path.join(self.root, path)) as f:
            return f.read()

    def calls(self):
        try:
            with open(self.calls_file) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def install(self, **env):
        r = subprocess.run(["bash", os.path.join(self.src, "install.sh")], env={**self.env, **env},
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def assert_nothing_installed(self):
        self.assertEqual(self.get("opt/skywatch/skywatch.py"), "old code")
        self.assertEqual(self.get("etc/nginx/snippets/skywatch.conf"), "old snippet")
        self.assertEqual(self.get("etc/nginx/sites-enabled/web"), SITE)
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/cron.d/skywatch")))
        self.assertNotIn("systemctl reload nginx", self.calls())

    def old_version(self):
        self.put("opt/skywatch/skywatch.py", "old code")
        self.put("etc/nginx/snippets/skywatch.conf", "old snippet")

    def test_install(self):
        self.old_version()
        code, out = self.install()
        self.assertEqual(code, 0, out)
        for f in FILES:
            with open(os.path.join(SOURCE, f)) as src:
                self.assertEqual(self.get(f"opt/skywatch/{f}"), src.read(), f)
        self.assertIn("location", self.get("etc/nginx/snippets/skywatch.conf"))
        self.assertIn("skywatch.py", self.get("etc/cron.d/skywatch"))
        # Checked before use: the live run with the clone's code, then nginx, then the reload.
        order = [c for c in self.calls() if not c.startswith("systemctl is-active")]
        self.assertEqual(order, [f"live {self.src}/skywatch.py", "nginx -t", "systemctl reload nginx"])
        self.assertNotIn("tk_example", out)

    def test_first_install_adds_the_include(self):
        self.put("etc/nginx/sites-enabled/default", "server {\n    listen 80;\n}\n")
        os.unlink(os.path.join(self.root, "etc/nginx/sites-enabled/web"))
        code, out = self.install()
        self.assertEqual(code, 0, out)
        self.assertIn("include snippets/skywatch.conf;", self.get("etc/nginx/sites-enabled/default"))

    def test_failed_live_check_installs_nothing(self):
        self.old_version()
        code, out = self.install(LIVE_RC="1")
        self.assertNotEqual(code, 0)
        self.assertIn("live check failed", out)
        self.assert_nothing_installed()

    def test_failed_unit_tests_install_nothing(self):
        self.old_version()
        self.assertNotEqual(self.install(UNIT_RC="1")[0], 0)
        self.assert_nothing_installed()

    def test_bad_nginx_configuration_is_put_back(self):
        self.old_version()
        code, out = self.install(NGINX_RC="1")
        self.assertNotEqual(code, 0)
        self.assertIn("nginx -t failed", out)
        self.assert_nothing_installed()

    def test_bad_nginx_configuration_on_a_first_install(self):
        plain = "server {\n    listen 80;\n}\n"
        self.put("etc/nginx/sites-enabled/default", plain)
        os.unlink(os.path.join(self.root, "etc/nginx/sites-enabled/web"))
        self.assertNotEqual(self.install(NGINX_RC="1")[0], 0)
        self.assertEqual(self.get("etc/nginx/sites-enabled/default"), plain)
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/nginx/snippets/skywatch.conf")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "opt/skywatch")))

    def test_missing_topic_installs_nothing(self):
        self.old_version()
        self.put("etc/skywatch/ntfy.env", "NTFY_TOKEN=tk_example\n")
        code, out = self.install()
        self.assertNotEqual(code, 0)
        self.assertIn("NTFY_TOPIC", out)
        self.assert_nothing_installed()

    def test_keys_in_other_forms_are_recognised(self):
        self.put("etc/skywatch/ntfy.env", "export NTFY_TOKEN='tk_example'\nNTFY_TOPIC = example # x")
        code, out = self.install()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("already set"), 2)


if __name__ == "__main__":
    unittest.main()
