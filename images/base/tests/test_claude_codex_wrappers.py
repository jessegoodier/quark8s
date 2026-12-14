"""Tests for the claude and codex API key wrappers (rootfs/usr/local/libexec/quark8s-wrappers/{claude,codex}).

Each wrapper sets a placeholder API key only when egress puts the user's saved key in, which its probe sees as
HTTP 200. Everything else must leave the CLI's own subscription sign-in (or Bedrock for Claude) alone.
"""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

WRAPPERS = Path(__file__).resolve().parents[1] / "rootfs/usr/local/libexec/quark8s-wrappers"

FAKE_CURL = """#!/bin/bash
url=""
for a in "$@"; do case "$a" in https://*) url=$a ;; esac; done
echo "$url" >>"$FAKE_CURL_LOG"
if [ "${FAKE_CURL_FAIL-}" = 1 ]; then printf 000; exit 7; fi
printf '%s' "${FAKE_CURL_CODE:-401}"
"""

FAKE_CLAUDE = """#!/bin/bash
echo "key=${ANTHROPIC_API_KEY-<unset>}"
for a in "$@"; do echo "arg=$a"; done
"""

FAKE_CODEX = """#!/bin/bash
echo "key=${OPENAI_API_KEY-<unset>}"
for a in "$@"; do echo "arg=$a"; done
"""


class ClaudeWrapper(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, body in {"curl": FAKE_CURL, "real-claude": FAKE_CLAUDE}.items():
            p = bin_dir / name
            p.write_text(body)
            p.chmod(0o755)
        self.log = self.dir / "probes"
        self.cache = self.dir / "cache/quark8s/anthropic-api-key"
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(self.dir),
            "XDG_CACHE_HOME": str(self.dir / "cache"),
            "CLAUDE_WRAPPER_REAL": str(bin_dir / "real-claude"),
            "FAKE_CURL_LOG": str(self.log),
        }

    def run_wrapper(self, *args, **env):
        r = subprocess.run(
            ["bash", str(WRAPPERS / "claude"), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(r.stderr, "")
        lines = r.stdout.splitlines()
        return lines[0].removeprefix("key="), [a.removeprefix("arg=") for a in lines[1:]]

    def probes(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_key_injected_sets_placeholder(self):
        key, args = self.run_wrapper("-p", "hello world", FAKE_CURL_CODE="200")
        self.assertEqual(key, "sk-ant-placeholder")
        self.assertEqual(args, ["-p", "hello world"])
        self.assertEqual(self.probes(), ["https://api.anthropic.com/v1/models?limit=1"])
        self.assertTrue(self.cache.read_text().strip().endswith(" yes"))

    def test_no_key_leaves_sign_in_alone(self):
        for env in ({}, {"FAKE_CURL_CODE": "403"}, {"FAKE_CURL_FAIL": "1"}):
            with self.subTest(env=env):
                self.cache.unlink(missing_ok=True)
                key, _ = self.run_wrapper("-p", "hi", **env)
                self.assertEqual(key, "<unset>")
                self.assertTrue(self.cache.read_text().strip().endswith(" no"))

    def test_users_own_key_or_bedrock_or_oauth_wins(self):
        for env in (
            {"ANTHROPIC_API_KEY": "sk-ant-mine"},
            {"ANTHROPIC_API_KEY": ""},
            {"CLAUDE_CODE_USE_BEDROCK": "1"},
            {"CLAUDE_CODE_OAUTH_TOKEN": "tok"},
        ):
            with self.subTest(env=env):
                key, _ = self.run_wrapper("-p", "hi", FAKE_CURL_CODE="200", **env)
                self.assertEqual(key, env.get("ANTHROPIC_API_KEY", "<unset>"))
        self.assertEqual(self.probes(), [])

    def test_commands_without_sign_in(self):
        for cmd in (
            "auth",
            "login",
            "logout",
            "setup-token",
            "doctor",
            "update",
            "--version",
            "-v",
            "--help",
            "-h",
        ):
            with self.subTest(cmd=cmd):
                key, args = self.run_wrapper(cmd, "x", FAKE_CURL_CODE="200")
                self.assertEqual((key, args), ("<unset>", [cmd, "x"]))
        self.assertEqual(self.probes(), [])

    def test_cache(self):
        self.cache.parent.mkdir(parents=True)
        now = int(time.time())
        for answer, want in (("yes", "sk-ant-placeholder"), ("no", "<unset>")):
            self.cache.write_text(f"{now - 10} {answer}\n")
            key, _ = self.run_wrapper("-p", "hi", FAKE_CURL_CODE="401" if answer == "yes" else "200")
            self.assertEqual(key, want)
        self.assertEqual(self.probes(), [])
        for stale in (f"{now - 61} yes", f"{now + 3600} yes", "garbage"):
            with self.subTest(stale=stale):
                self.cache.write_text(stale + "\n")
                key, _ = self.run_wrapper("-p", "hi")
                self.assertEqual(key, "<unset>")


class CodexWrapper(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, body in {"curl": FAKE_CURL, "real-codex": FAKE_CODEX}.items():
            p = bin_dir / name
            p.write_text(body)
            p.chmod(0o755)
        self.log = self.dir / "probes"
        self.cache = self.dir / "cache/quark8s/openai-api-key"
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(self.dir),
            "XDG_CACHE_HOME": str(self.dir / "cache"),
            "CODEX_WRAPPER_REAL": str(bin_dir / "real-codex"),
            "FAKE_CURL_LOG": str(self.log),
        }

    def run_wrapper(self, *args, **env):
        r = subprocess.run(
            ["bash", str(WRAPPERS / "codex"), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(r.stderr, "")
        lines = r.stdout.splitlines()
        return lines[0].removeprefix("key="), [a.removeprefix("arg=") for a in lines[1:]]

    def probes(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_key_injected_sets_placeholder(self):
        key, args = self.run_wrapper("exec", "two words", FAKE_CURL_CODE="200")
        self.assertEqual(key, "sk-placeholder")
        self.assertEqual(args, ["exec", "two words"])
        self.assertEqual(self.probes(), ["https://api.openai.com/v1/models"])
        self.assertTrue(self.cache.read_text().strip().endswith(" yes"))

    def test_no_key_leaves_sign_in_alone(self):
        for env in ({}, {"FAKE_CURL_CODE": "403"}, {"FAKE_CURL_FAIL": "1"}):
            with self.subTest(env=env):
                self.cache.unlink(missing_ok=True)
                key, _ = self.run_wrapper("exec", "hi", **env)
                self.assertEqual(key, "<unset>")
                self.assertTrue(self.cache.read_text().strip().endswith(" no"))

    def test_users_own_key_wins(self):
        for own in ("sk-mine", ""):
            with self.subTest(own=own):
                key, _ = self.run_wrapper("exec", "hi", OPENAI_API_KEY=own, FAKE_CURL_CODE="200")
                self.assertEqual(key, own)
        self.assertEqual(self.probes(), [])

    def test_commands_without_sign_in(self):
        for cmd in ("login", "logout", "doctor", "completion", "help", "--version", "-V", "--help", "-h"):
            with self.subTest(cmd=cmd):
                key, args = self.run_wrapper(cmd, "x", FAKE_CURL_CODE="200")
                self.assertEqual((key, args), ("<unset>", [cmd, "x"]))
        self.assertEqual(self.probes(), [])

    def test_cache(self):
        self.cache.parent.mkdir(parents=True)
        now = int(time.time())
        for answer, want in (("yes", "sk-placeholder"), ("no", "<unset>")):
            self.cache.write_text(f"{now - 10} {answer}\n")
            key, _ = self.run_wrapper("exec", "hi", FAKE_CURL_CODE="401" if answer == "yes" else "200")
            self.assertEqual(key, want)
        self.assertEqual(self.probes(), [])
        for stale in (f"{now - 61} yes", f"{now + 3600} yes", "garbage"):
            with self.subTest(stale=stale):
                self.cache.write_text(stale + "\n")
                key, _ = self.run_wrapper("exec", "hi")
                self.assertEqual(key, "<unset>")


if __name__ == "__main__":
    unittest.main()
