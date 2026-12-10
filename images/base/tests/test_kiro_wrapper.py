"""Tests for the kiro-cli wrapper (agents-rootfs/usr/local/bin/kiro-cli), with a fake curl and a fake kiro-cli.

The wrapper sets KIRO_API_KEY=ksk_placeholder only when egress puts the user's saved key in, which its probe
(Kiro's GetProfile with the placeholder) sees as HTTP 200. Everything else must leave kiro-cli's own sign-in alone.
"""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[1] / "agents-rootfs/usr/local/bin/kiro-cli"

# Fake curl: answers per region from FAKE_CURL_<region> (default 400) and logs each probe's region to FAKE_CURL_LOG.
# FAKE_CURL_FAIL=1: a network error (curl prints 000 and exits 7).
FAKE_CURL = """#!/bin/bash
url=""
for a in "$@"; do case "$a" in https://*) url=$a ;; esac; done
region=${url#https://management.}; region=${region%%.kiro.dev/}
echo "$region" >>"$FAKE_CURL_LOG"
if [ "${FAKE_CURL_FAIL-}" = 1 ]; then printf 000; exit 7; fi
var="FAKE_CURL_${region//-/_}"
printf '%s' "${!var:-400}"
"""

# Fake kiro-cli: prints the KIRO_API_KEY it got (or <unset>) and its arguments, one per line.
FAKE_KIRO = """#!/bin/bash
echo "key=${KIRO_API_KEY-<unset>}"
for a in "$@"; do echo "arg=$a"; done
"""


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, body in {"curl": FAKE_CURL, "real-kiro-cli": FAKE_KIRO}.items():
            p = bin_dir / name
            p.write_text(body)
            p.chmod(0o755)
        self.log = self.dir / "probes"
        self.cache = self.dir / "cache/quark8s/kiro-api-key"
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(self.dir),
            "XDG_CACHE_HOME": str(self.dir / "cache"),
            "KIRO_WRAPPER_REAL": str(bin_dir / "real-kiro-cli"),
            "FAKE_CURL_LOG": str(self.log),
        }

    def run_wrapper(self, *args, **env):
        r = subprocess.run(
            ["bash", str(WRAPPER), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(r.stderr, "")
        lines = r.stdout.splitlines()
        return lines[0].removeprefix("key="), [a.removeprefix("arg=") for a in lines[1:]]

    def probes(self):
        return self.log.read_text().split() if self.log.exists() else []

    def test_key_injected_sets_placeholder(self):
        key, args = self.run_wrapper("chat", "--no-interactive", "two words", FAKE_CURL_us_east_1="200")
        self.assertEqual(key, "ksk_placeholder")
        self.assertEqual(args, ["chat", "--no-interactive", "two words"])
        self.assertEqual(self.probes(), ["us-east-1"])
        self.assertTrue(self.cache.read_text().strip().endswith(" yes"))

    def test_eu_profile(self):
        key, _ = self.run_wrapper("acp", FAKE_CURL_eu_central_1="200")
        self.assertEqual(key, "ksk_placeholder")
        self.assertEqual(self.probes(), ["us-east-1", "eu-central-1"])

    def test_no_key_leaves_sign_in_alone(self):
        for codes in ({}, {"FAKE_CURL_us_east_1": "403"}, {"FAKE_CURL_FAIL": "1"}):
            with self.subTest(codes=codes):
                self.cache.unlink(missing_ok=True)
                key, _ = self.run_wrapper("whoami", **codes)
                self.assertEqual(key, "<unset>")
                self.assertTrue(self.cache.read_text().strip().endswith(" no"))

    def test_bare_kiro_cli_launches_chat_with_key(self):
        key, args = self.run_wrapper(FAKE_CURL_us_east_1="200")
        self.assertEqual((key, args), ("ksk_placeholder", []))

    def test_users_own_key_wins(self):
        for own in ("ksk_mine", ""):
            with self.subTest(own=own):
                key, _ = self.run_wrapper("chat", KIRO_API_KEY=own, FAKE_CURL_us_east_1="200")
                self.assertEqual(key, own)
        self.assertEqual(self.probes(), [])

    def test_commands_without_sign_in(self):
        for cmd in ("login", "logout", "settings", "help", "update", "--version", "-V", "--help", "-h"):
            with self.subTest(cmd=cmd):
                key, args = self.run_wrapper(cmd, "x", FAKE_CURL_us_east_1="200")
                self.assertEqual((key, args), ("<unset>", [cmd, "x"]))
        self.assertEqual(self.probes(), [])

    def test_cache(self):
        self.cache.parent.mkdir(parents=True)
        now = int(time.time())
        # Fresh: used without probing, either way.
        for answer, want in (("yes", "ksk_placeholder"), ("no", "<unset>")):
            self.cache.write_text(f"{now - 10} {answer}\n")
            key, _ = self.run_wrapper("chat", FAKE_CURL_us_east_1="400" if answer == "yes" else "200")
            self.assertEqual(key, want)
        self.assertEqual(self.probes(), [])
        # Stale, from the future, or garbage: probed again.
        for stale in (f"{now - 61} yes", f"{now + 3600} yes", "garbage"):
            with self.subTest(stale=stale):
                self.cache.write_text(stale + "\n")
                key, _ = self.run_wrapper("chat")
                self.assertEqual(key, "<unset>")
        self.assertEqual(len(self.probes()), 6)

    def test_unwritable_cache_still_works(self):
        key, _ = self.run_wrapper("chat", XDG_CACHE_HOME="/proc/nope", FAKE_CURL_us_east_1="200")
        self.assertEqual(key, "ksk_placeholder")


if __name__ == "__main__":
    unittest.main()
