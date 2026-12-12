"""Unit tests for workspace-pairing SSH key validation and atomic authorized_keys writes."""

import base64
import http.server
import json
import os
import socket
import sqlite3
import stat
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import ClassVar
from unittest import mock

PAIRING_PATH = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "local" / "bin" / "workspace-pairing"


def _load_workspace_pairing():
    loader = SourceFileLoader("workspace_pairing", str(PAIRING_PATH))
    spec = spec_from_loader("workspace_pairing", loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


wp = _load_workspace_pairing()


def _make_openssh_key(key_type: str, payload_len: int = 32, comment: str = "") -> str:
    """Build a syntactically valid OpenSSH public key line with wire-format type prefix."""
    type_bytes = key_type.encode("ascii")
    blob = struct.pack(">I", len(type_bytes)) + type_bytes + (b"\x42" * payload_len)
    b64 = base64.b64encode(blob).decode("ascii")
    return f"{key_type} {b64} {comment}".strip()


class ValidateSshPublicKeyTests(unittest.TestCase):
    def test_accepts_all_allowed_key_types(self) -> None:
        for key_type in sorted(wp.ALLOWED_SSH_KEY_TYPES):
            line = _make_openssh_key(key_type, payload_len=32, comment="alice@laptop")
            normalized = wp.validate_ssh_public_key(line)
            self.assertTrue(normalized.startswith(f"{key_type} "))
            self.assertTrue(normalized.endswith(" alice@laptop"))

    def test_accepts_key_without_comment_and_normalizes_whitespace(self) -> None:
        raw = _make_openssh_key("ssh-ed25519")
        self.assertEqual(wp.validate_ssh_public_key(f"  {raw}  "), raw)

    def test_rejects_private_key_markers(self) -> None:
        samples = [
            # Concatenated so pre-commit detect-private-key does not flag synthetic rejection fixtures.
            "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
            "-----BEGIN " + "RSA PRIVATE KEY-----",
            "ssh-ed25519 AAAA... PRIVATE KEY",
        ]
        for sample in samples:
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                wp.validate_ssh_public_key(sample)

    def test_rejects_authorized_keys_prefix_options(self) -> None:
        key = _make_openssh_key("ssh-ed25519", comment="user@host")
        for prefix in (
            'command="/bin/sh"',
            'no-port-forwarding,command="id"',
            'environment="FOO=bar"',
            "restrict",
        ):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                wp.validate_ssh_public_key(f"{prefix} {key}")

    def test_rejects_disallowed_key_types(self) -> None:
        for bad_type in ("ssh-dss", "ecdsa-sha2-nistp192", "unknown-algo"):
            bad = _make_openssh_key(bad_type)
            with self.subTest(bad_type=bad_type), self.assertRaises(ValueError):
                wp.validate_ssh_public_key(bad)

    def test_rejects_mismatched_wire_format_key_type(self) -> None:
        rsa_blob = _make_openssh_key("ssh-rsa").split()[1]
        mismatched = f"ssh-ed25519 {rsa_blob} spoof@host"
        with self.assertRaises(ValueError):
            wp.validate_ssh_public_key(mismatched)

    def test_rejects_truncated_or_oversized_blob(self) -> None:
        short_b64 = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519").decode("ascii")
        with self.assertRaises(ValueError):
            wp.validate_ssh_public_key(f"ssh-ed25519 {short_b64}")

        huge = _make_openssh_key("ssh-rsa", payload_len=17000)
        with self.assertRaises(ValueError):
            wp.validate_ssh_public_key(huge)

        with self.assertRaises(ValueError):
            wp.validate_ssh_public_key("ssh-ed25519 not-valid-base64!!!")

    def test_rejects_newlines_carriage_returns_and_control_chars(self) -> None:
        key = _make_openssh_key("ssh-ed25519", comment="user@host")
        for bad in (
            f"{key}\n{key}",
            f"{key}\r",
            f"{key}\tcomment",
            f"{key}\x00",
            f"{key}\x1b[31m",
            f"{key} café",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wp.validate_ssh_public_key(bad)

    def test_rejects_overlong_comment(self) -> None:
        key = _make_openssh_key("ssh-ed25519", comment="a" * (wp.MAX_SSH_COMMENT_LEN + 1))
        with self.assertRaises(ValueError):
            wp.validate_ssh_public_key(key)


class AuthorizedKeysWriteAndHttpTests(unittest.TestCase):
    def test_atomic_write_sets_0700_dir_and_0600_file_permissions(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"HOME": tmp}),
        ):
            ssh_dir = Path(tmp) / ".ssh"
            ssh_dir.mkdir(mode=0o755)

            k1 = _make_openssh_key("ssh-ed25519", comment="one@host")
            k2 = _make_openssh_key("ecdsa-sha2-nistp256", comment="two@host")
            out_path = wp.write_authorized_keys([k1, k2])

            self.assertEqual(out_path, str(ssh_dir / "authorized_keys"))
            self.assertEqual(stat.S_IMODE(ssh_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(Path(out_path).stat().st_mode), 0o600)
            self.assertEqual(
                Path(out_path).read_text(encoding="utf-8"),
                f"{wp.AUTHORIZED_KEYS_HEADER}{k1}\n{k2}\n",
            )
            self.assertEqual(os.listdir(ssh_dir), ["authorized_keys"])

    def test_empty_key_list_revokes_all_keys(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"HOME": tmp}),
        ):
            k1 = _make_openssh_key("ssh-ed25519", comment="one@host")
            out_path = wp.write_authorized_keys([k1])
            self.assertIn(k1, Path(out_path).read_text(encoding="utf-8"))

            wp.write_authorized_keys([])
            self.assertEqual(Path(out_path).read_text(encoding="utf-8"), wp.AUTHORIZED_KEYS_HEADER)

    def test_http_endpoint_returns_204_and_400_appropriately(self) -> None:
        server = wp.http.server.ThreadingHTTPServer(("127.0.0.1", 0), wp.Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.dict(os.environ, {"HOME": tmp}),
            ):
                valid_key = _make_openssh_key("sk-ssh-ed25519@openssh.com", comment="yubikey")

                # Valid non-empty keys -> 204
                status = self._post(port, "/authorized-keys", json.dumps({"keys": [valid_key]}).encode())
                self.assertEqual(status, 204)
                ak = Path(tmp) / ".ssh" / "authorized_keys"
                self.assertEqual(
                    ak.read_text(encoding="utf-8"),
                    f"{wp.AUTHORIZED_KEYS_HEADER}{valid_key}\n",
                )

                # Empty keys -> 204 (revoke)
                status = self._post(port, "/authorized-keys", json.dumps({"keys": []}).encode())
                self.assertEqual(status, 204)
                self.assertEqual(ak.read_text(encoding="utf-8"), wp.AUTHORIZED_KEYS_HEADER)

                # Invalid key -> 400 and preserves previous file
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._post(
                        port,
                        "/authorized-keys",
                        json.dumps({"keys": ['command="id" ' + valid_key]}).encode(),
                    )
                self.assertEqual(ctx.exception.code, 400)

                # Too many keys -> 400
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._post(
                        port,
                        "/authorized-keys",
                        json.dumps({"keys": [valid_key] * (wp.MAX_AUTHORIZED_KEYS_COUNT + 1)}).encode(),
                    )
                self.assertEqual(ctx.exception.code, 400)

                # Body too large -> 400
                oversized = b'{"keys": ["' + (b"A" * wp.MAX_AUTHORIZED_KEYS_BODY_BYTES) + b'"]}'
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._post(port, "/authorized-keys", oversized)
                self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()

    def _post(self, port: int, path: str, data: bytes) -> int:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status


class TcpBridgePolicyTests(unittest.TestCase):
    def test_validate_tcp_bridge_port_allows_valid_ports(self) -> None:
        for raw, expected in (
            ("1", 1),
            ("22", 22),
            ("2222", 2222),
            ("3000", 3000),
            ("65535", 65535),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(wp.validate_tcp_bridge_port(raw), expected)

    def test_validate_tcp_bridge_port_forbids_pairing_port_8081(self) -> None:
        with self.assertRaises(PermissionError):
            wp.validate_tcp_bridge_port("8081")

    def test_validate_tcp_bridge_port_rejects_invalid_inputs(self) -> None:
        for bad in (
            "",
            "0",
            "00",
            "022",
            "-1",
            "+22",
            "65536",
            "999999",
            "2222/foo",
            "../pairing-token",
            " 2222",
            "٢٢",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wp.validate_tcp_bridge_port(bad)

    def test_ws_accept_key_rfc6455_vector_and_rejections(self) -> None:
        self.assertEqual(
            wp.ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )
        for bad in ("", "not-base64!!!", base64.b64encode(b"short").decode("ascii")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wp.ws_accept_key(bad)


class BridgeActivityTests(unittest.TestCase):
    def test_input_counts_until_the_connection_is_too_old(self) -> None:
        limit = wp.BRIDGE_ACTIVE_SECONDS
        with mock.patch.object(wp, "bridge_last_input", 0):
            wp.note_bridge_input(1000, 1000 + limit)
            self.assertEqual(wp.bridge_last_input, 1000 + limit)
            wp.note_bridge_input(1000, 1001 + limit)  # too old: no longer counts
            self.assertEqual(wp.bridge_last_input, 1000 + limit)
            wp.note_bridge_input(900, 950)  # never goes back
            self.assertEqual(wp.bridge_last_input, 1000 + limit)


class QuarkdActivityMappingTests(unittest.TestCase):
    """map_quarkd_activity is pure: quarkd's idle probe + SSH input time -> the gateway's /activity contract."""

    PROBE: ClassVar[dict] = {"version": 1, "busy": False, "waiting": True}

    def probe(self, **over) -> dict:
        return {**self.PROBE, **over}

    def test_maps_a_full_probe_to_unix_seconds(self) -> None:
        got = wp.map_quarkd_activity(
            self.probe(busy=True, last_activity="2026-11-21T19:08:54.817Z", next_due="2026-11-21T20:00:00Z"),
            0,
        )
        self.assertEqual(
            got,
            {"busy": True, "waiting": True, "lastActivity": 1795288134, "nextScheduled": 1795291200},
        )

    def test_absent_or_null_timestamps_are_zero(self) -> None:
        for extra in ({}, {"last_activity": None, "next_due": None}):
            with self.subTest(extra=extra):
                got = wp.map_quarkd_activity(self.probe(**extra), 0)
                self.assertEqual((got["lastActivity"], got["nextScheduled"]), (0, 0))

    def test_offset_timestamps_are_converted_to_utc(self) -> None:
        got = wp.map_quarkd_activity(self.probe(last_activity="2026-11-21T20:08:54+01:00"), 0)
        self.assertEqual(got["lastActivity"], 1795288134)

    def test_bridge_input_newer_than_last_activity_wins(self) -> None:
        got = wp.map_quarkd_activity(self.probe(last_activity="2026-11-21T19:08:54Z"), 1795288134 + 60)
        self.assertEqual(got["lastActivity"], 1795288134 + 60)

    def test_bridge_input_older_than_last_activity_loses(self) -> None:
        got = wp.map_quarkd_activity(self.probe(last_activity="2026-11-21T19:08:54Z"), 5)
        self.assertEqual(got["lastActivity"], 1795288134)

    def test_bridge_input_alone_counts_when_quarkd_has_no_last_activity(self) -> None:
        self.assertEqual(wp.map_quarkd_activity(self.probe(), 777)["lastActivity"], 777)

    def test_rejects_anything_unexpected(self) -> None:
        bad = {
            "not an object": [1],
            "null": None,
            "missing version": {"busy": False, "waiting": False},
            "other version": self.probe(version=2),
            "version 0": self.probe(version=0),
            "version true": self.probe(version=True),
            "version string": self.probe(version="1"),
            "missing busy": {"version": 1, "waiting": False},
            "missing waiting": {"version": 1, "busy": False},
            "busy null": self.probe(busy=None),
            "busy int": self.probe(busy=0),
            "waiting string": self.probe(waiting="false"),
            "bad last_activity": self.probe(last_activity="yesterday"),
            "empty last_activity": self.probe(last_activity=""),
            "numeric last_activity": self.probe(last_activity=1795288134),
            "last_activity without timezone": self.probe(last_activity="2026-11-21T19:08:54"),
            "bad next_due": self.probe(next_due="soon"),
            "next_due without timezone": self.probe(next_due="2026-11-21T19:08:54"),
        }
        for name, probe in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                wp.map_quarkd_activity(probe, 0)


def make_t3_state(
    path: str,
    run: str | None = None,
    pending: bool = False,
    event: object = None,
    next_run: object = None,
    enabled: object = 1,
) -> None:
    """The slice of T3's statev2.sqlite schema (0.1.15 column types) that read_t3_activity reads, one row per table."""
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, status TEXT);"
        "CREATE TABLE orchestration_v2_projection_runtime_requests (thread_id TEXT, status TEXT);"
        "CREATE TABLE orchestration_events (sequence INTEGER, occurred_at TEXT);"
        "CREATE TABLE orchestration_v2_events (sequence INTEGER, occurred_at TEXT);"
        "CREATE TABLE scheduled_tasks (next_run_at TEXT, enabled INTEGER NOT NULL);"
    )
    if run:
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t1', ?)", (run,))
    if pending:
        con.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('t1', 'pending')")
    if event is not None:
        con.execute("INSERT INTO orchestration_v2_events VALUES (1, ?)", (event,))
    if next_run is not None:
        con.execute("INSERT INTO scheduled_tasks VALUES (?, ?)", (next_run, enabled))
    con.commit()
    con.close()


class T3ActivityTests(unittest.TestCase):
    """read_t3_activity reads T3's state database read-only; merge_activity combines it with Quark's."""

    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = str(Path(d.name) / "statev2.sqlite")

    def test_missing_database_means_no_t3_activity(self) -> None:
        self.assertIsNone(wp.read_t3_activity(self.path))

    def test_empty_database_is_idle(self) -> None:
        make_t3_state(self.path)
        self.assertEqual(
            wp.read_t3_activity(self.path),
            {"busy": False, "waiting": False, "lastActivity": 0, "nextScheduled": 0},
        )

    def test_running_run_is_busy(self) -> None:
        make_t3_state(self.path, run="running", event="2026-11-21T19:08:54.817Z")
        got = wp.read_t3_activity(self.path)
        self.assertEqual((got["busy"], got["waiting"], got["lastActivity"]), (True, False, 1795288134))

    def test_run_waiting_on_the_user_is_waiting_not_busy(self) -> None:
        make_t3_state(self.path, run="running", pending=True)
        got = wp.read_t3_activity(self.path)
        self.assertEqual((got["busy"], got["waiting"]), (False, True))

    def test_finished_run_is_not_busy(self) -> None:
        make_t3_state(self.path, run="completed")
        self.assertFalse(wp.read_t3_activity(self.path)["busy"])

    def test_enabled_scheduled_task_is_next(self) -> None:
        make_t3_state(self.path, next_run="2026-11-21T20:00:00.000Z")
        self.assertEqual(wp.read_t3_activity(self.path)["nextScheduled"], 1795291200)

    def test_disabled_scheduled_task_is_ignored(self) -> None:
        for off in (0, "0", "false"):
            with self.subTest(enabled=off):
                Path(self.path).unlink(missing_ok=True)
                make_t3_state(self.path, next_run="2026-11-21T20:00:00Z", enabled=off)
                self.assertEqual(wp.read_t3_activity(self.path)["nextScheduled"], 0)

    def test_schema_change_raises(self) -> None:
        sqlite3.connect(self.path).close()  # a database without T3's tables
        with self.assertRaises(sqlite3.Error):
            wp.read_t3_activity(self.path)

    def test_bad_timestamp_raises(self) -> None:
        make_t3_state(self.path, event="yesterday")
        with self.assertRaises(ValueError):
            wp.read_t3_activity(self.path)

    def test_database_is_not_modified(self) -> None:
        make_t3_state(self.path, run="running")
        before = Path(self.path).read_bytes()
        wp.read_t3_activity(self.path)
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_t3_time_parsing(self) -> None:
        cases = {
            None: 0,
            "": 0,
            1795288134: 1795288134,
            1795288134000: 1795288134,
            "2026-11-21T19:08:54Z": 1795288134,
        }
        for value, want in cases.items():
            with self.subTest(value=value):
                self.assertEqual(wp.parse_t3_time(value), want)
        for bad in ("2026-11-21T19:08:54", "x", True, [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wp.parse_t3_time(bad)


class MergeActivityTests(unittest.TestCase):
    IDLE: ClassVar[dict] = {"busy": False, "waiting": False, "lastActivity": 0, "nextScheduled": 0}

    def act(self, **over) -> dict:
        return {**self.IDLE, **over}

    def test_no_t3_state_keeps_quark(self) -> None:
        quark = self.act(busy=True, lastActivity=5, nextScheduled=9)
        self.assertEqual(wp.merge_activity(quark, None), quark)

    def test_either_app_busy_or_waiting_counts(self) -> None:
        self.assertTrue(wp.merge_activity(self.act(), self.act(busy=True))["busy"])
        self.assertTrue(wp.merge_activity(self.act(busy=True), self.act())["busy"])
        self.assertTrue(wp.merge_activity(self.act(), self.act(waiting=True))["waiting"])
        self.assertFalse(wp.merge_activity(self.act(), self.act())["busy"])

    def test_latest_activity_wins(self) -> None:
        self.assertEqual(
            wp.merge_activity(self.act(lastActivity=10), self.act(lastActivity=20))["lastActivity"], 20
        )
        self.assertEqual(
            wp.merge_activity(self.act(lastActivity=30), self.act(lastActivity=20))["lastActivity"], 30
        )

    def test_earliest_schedule_wins_and_zero_means_none(self) -> None:
        merge = wp.merge_activity
        self.assertEqual(merge(self.act(nextScheduled=50), self.act(nextScheduled=40))["nextScheduled"], 40)
        self.assertEqual(merge(self.act(nextScheduled=0), self.act(nextScheduled=40))["nextScheduled"], 40)
        self.assertEqual(merge(self.act(nextScheduled=50), self.act(nextScheduled=0))["nextScheduled"], 50)
        self.assertEqual(merge(self.act(), self.act())["nextScheduled"], 0)


class QuarkdActivityEndpointTests(unittest.TestCase):
    """GET /activity against a fake quarkd: every failure must be a 5xx so the gateway never suspends on it."""

    def setUp(self) -> None:
        self.fake_status, self.fake_body, self.fake_path = 200, b"", None
        outer = self

        class FakeQuarkd(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.fake_path = self.path
                outer.fake_origin = self.headers.get("Origin")
                self.send_response(outer.fake_status)
                self.send_header("Content-Length", str(len(outer.fake_body)))
                self.end_headers()
                self.wfile.write(outer.fake_body)

            def log_message(self, *args) -> None:
                pass

        self.fake = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeQuarkd)
        self.server = wp.PairingServer(("127.0.0.1", 0), wp.Handler)
        for srv in (self.fake, self.server):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        patch = mock.patch.object(wp, "QUARKD_PORT", self.fake.server_address[1])
        patch.start()
        self.addCleanup(patch.stop)
        # Never the developer's own ~/.t3: no T3 state unless a test makes one.
        self.t3_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.t3_dir.cleanup)
        t3 = mock.patch.object(wp, "T3_STATE", str(Path(self.t3_dir.name) / "statev2.sqlite"))
        t3.start()
        self.addCleanup(t3.stop)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.fake.shutdown)

    def get(self, path: str) -> tuple[int, bytes]:
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_good_probe_is_mapped_with_bridge_input(self) -> None:
        self.fake_body = b'{"version":1,"busy":true,"waiting":false,"next_due":"2026-11-21T20:00:00Z"}'
        with mock.patch.object(wp, "bridge_last_input", 42):
            status, body = self.get("/activity")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {"busy": True, "waiting": False, "lastActivity": 42, "nextScheduled": 1795291200},
        )
        self.assertEqual(self.fake_path, "/v1/internal/activity")
        self.assertIsNone(self.fake_origin, "no Origin header: quarkd rejects disallowed origins")

    def test_editor_edits_advance_workspace_activity(self) -> None:
        self.fake_body = b'{"version":1,"busy":false,"waiting":false}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "activity"
            with mock.patch.dict(os.environ, {"WORKSPACE_EDITOR_ACTIVITY": str(path)}):
                self.assertEqual(json.loads(self.get("/activity")[1])["lastActivity"], 0)
                path.touch()
                os.utime(path, (1795288134, 1795288134))
                status, body = self.get("/activity")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["lastActivity"], 1795288134)

    def test_bad_probes_are_5xx(self) -> None:
        cases = {
            "http 500": (500, b'{"version":1,"busy":false,"waiting":false}'),
            "http 404": (404, b'{"version":1,"busy":false,"waiting":false}'),
            "http 204": (204, b""),
            "not json": (200, b"<html>"),
            "empty body": (200, b""),
            "json array": (200, b"[]"),
            "missing busy": (200, b'{"version":1,"waiting":false}'),
            "bad timestamp": (200, b'{"version":1,"busy":false,"waiting":false,"last_activity":"x"}'),
            "wrong version": (200, b'{"version":2,"busy":false,"waiting":false}'),
        }
        for name, (status, body) in cases.items():
            with self.subTest(name):
                self.fake_status, self.fake_body = status, body
                self.assertGreaterEqual(self.get("/activity")[0], 500)

    def test_inactive_t3_state_ignored(self) -> None:
        self.fake_body = b'{"version":1,"busy":false,"waiting":false,"last_activity":"2026-11-21T19:00:00Z"}'
        make_t3_state(
            wp.T3_STATE, run="running", event="2026-11-21T19:08:54Z", next_run="2026-11-21T20:00:00Z"
        )
        status, body = self.get("/activity")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {"busy": False, "waiting": False, "lastActivity": 1795287600, "nextScheduled": 0},
        )

    def test_inactive_corrupt_t3_state_ignored(self) -> None:
        self.fake_body = b'{"version":1,"busy":false,"waiting":false}'
        con = sqlite3.connect(wp.T3_STATE)
        con.execute("CREATE TABLE unrelated (x)")  # a T3 schema change: the probe's tables are gone
        con.commit()
        con.close()
        self.assertEqual(self.get("/activity")[0], 200)

    def test_connection_refused_is_5xx(self) -> None:
        self.fake.shutdown()
        self.fake.server_close()
        self.assertGreaterEqual(self.get("/activity")[0], 500)

    def test_pairing_token_is_gone(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}/pairing-token", data=b""
        )
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.addCleanup(cm.exception.close)
        self.assertEqual(cm.exception.code, 404)


class TcpBridgeEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = wp.PairingServer(("127.0.0.1", 0), wp.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _raw_upgrade(self, path: str, extra_headers: str | None = None) -> tuple[socket.socket, bytes]:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        if extra_headers is None:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
        else:
            req = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n{extra_headers}\r\n\r\n"
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        return sock, buf

    def test_rejects_forbidden_port_bad_port_missing_upgrade_and_unreachable_port(
        self,
    ) -> None:
        sock, resp = self._raw_upgrade("/tcp/8081")
        sock.close()
        self.assertTrue(resp.startswith((b"HTTP/1.0 403 ", b"HTTP/1.1 403 ")), resp)

        sock, resp = self._raw_upgrade("/tcp/0")
        sock.close()
        self.assertIn(b" 400 ", resp)

        sock, resp = self._raw_upgrade("/tcp/2222", extra_headers="Connection: close")
        sock.close()
        self.assertIn(b" 400 ", resp)

        # Grab an unused port and immediately close it so loopback connect fails with 502.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        unused_port = probe.getsockname()[1]
        probe.close()

        sock, resp = self._raw_upgrade(f"/tcp/{unused_port}")
        sock.close()
        self.assertIn(b" 502 ", resp)

    def test_bridges_bidirectional_stream_and_ping_pong(self) -> None:
        # Local echo server that emits an SSH-like banner first.
        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(1)
        target_port = echo_srv.getsockname()[1]

        def serve_echo() -> None:
            try:
                conn, _ = echo_srv.accept()
            except OSError:
                return
            with conn:
                conn.sendall(b"SSH-2.0-Test\r\n")
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    conn.sendall(data)

        t = threading.Thread(target=serve_echo, daemon=True)
        t.start()
        try:
            key = "dGhlIHNhbXBsZSBub25jZQ=="
            sock, raw = self._raw_upgrade(
                f"/tcp/{target_port}",
                extra_headers=(
                    "Upgrade: websocket\r\n"
                    "Connection: keep-alive, Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    "Sec-WebSocket-Version: 13"
                ),
            )
            try:
                head, leftover = raw.split(b"\r\n\r\n", 1)
                self.assertTrue(head.startswith(b"HTTP/1.1 101 Switching Protocols\r\n"), head)
                self.assertIn(b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", head)

                rfile = sock.makefile("rb")

                # Feed any bytes already read past \r\n\r\n ahead of rfile.
                class _Prefixed:
                    def __init__(self, prefix: bytes, base):
                        self._buf = prefix
                        self._base = base

                    def read(self, n: int) -> bytes:
                        if self._buf:
                            out, self._buf = self._buf[:n], self._buf[n:]
                            return out
                        return self._base.read(n)

                stream = _Prefixed(leftover, rfile)

                # Read initial banner frame.
                frame = wp.ws_read_frame(stream, require_masked=False)
                self.assertIsNotNone(frame)
                assert frame is not None
                self.assertEqual(frame[1], wp.WS_OP_BINARY)
                self.assertEqual(frame[2], b"SSH-2.0-Test\r\n")

                # Send a PING frame and expect a PONG back.
                wp.bridge_last_input = 0
                sock.sendall(wp.ws_build_frame(wp.WS_OP_PING, b"ping!", mask=b"\x11\x22\x33\x44"))
                pong = wp.ws_read_frame(stream, require_masked=False)
                self.assertEqual(wp.bridge_last_input, 0, "a ping is not activity")
                self.assertIsNotNone(pong)
                assert pong is not None
                self.assertEqual((pong[1], pong[2]), (wp.WS_OP_PONG, b"ping!"))

                # Send a 96 KiB binary payload and verify exact echo across frames.
                big = os.urandom(96 * 1024)
                sock.sendall(wp.ws_build_frame(wp.WS_OP_BINARY, big, mask=b"\xaa\xbb\xcc\xdd"))
                received = bytearray()
                while len(received) < len(big):
                    f = wp.ws_read_frame(stream, require_masked=False)
                    self.assertIsNotNone(f)
                    assert f is not None
                    self.assertEqual(f[1], wp.WS_OP_BINARY)
                    received.extend(f[2])
                self.assertEqual(bytes(received), big)
                self.assertGreater(wp.bridge_last_input, 0)

                # Send Close frame and confirm clean close reply.
                sock.sendall(
                    wp.ws_build_frame(
                        wp.WS_OP_CLOSE,
                        struct.pack("!H", 1000),
                        mask=b"\x01\x02\x03\x04",
                    )
                )
                closing = wp.ws_read_frame(stream, require_masked=False)
                self.assertIsNotNone(closing)
                assert closing is not None
                self.assertEqual(closing[1], wp.WS_OP_CLOSE)
            finally:
                sock.close()
        finally:
            echo_srv.close()
            t.join(timeout=2)


class T3OnlyModeAndPairingTests(unittest.TestCase):
    """WORKSPACE_UI=t3 skips quarkd on GET /activity and issues pairing tokens on POST /t3-pair."""

    def setUp(self) -> None:
        self.server = wp.PairingServer(("127.0.0.1", 0), wp.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.t3_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.t3_dir.cleanup)
        t3_patch = mock.patch.object(wp, "T3_STATE", str(Path(self.t3_dir.name) / "statev2.sqlite"))
        t3_patch.start()
        self.addCleanup(t3_patch.stop)

    def request(self, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()), e.read()

    def test_paperclip_deadline_and_local_input(self) -> None:
        state = {"busy": False, "waiting": False, "lastActivity": 20, "nextScheduled": 999}
        with (
            mock.patch.dict(os.environ, {"WORKSPACE_UI": "paperclip"}),
            mock.patch.object(wp, "bridge_last_input", 77),
            mock.patch.object(wp.subprocess, "run", return_value=mock.Mock(stdout=json.dumps(state))),
        ):
            status, _, body = self.request("GET", "/activity")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {**state, "lastActivity": 77})

    def test_paperclip_probe_fails_closed(self) -> None:
        with (
            mock.patch.dict(os.environ, {"WORKSPACE_UI": "paperclip"}),
            mock.patch.object(wp.subprocess, "run", return_value=mock.Mock(stdout="{}")) as run,
        ):
            self.assertEqual(self.request("GET", "/activity")[0], 500)
            run.side_effect = subprocess.TimeoutExpired("node", 12)
            self.assertEqual(self.request("GET", "/activity")[0], 500)

    def test_activity_in_t3_mode_skips_quarkd(self) -> None:
        with (
            mock.patch.dict(os.environ, {"WORKSPACE_UI": "t3"}),
            mock.patch.object(
                wp, "fetch_quarkd_activity", side_effect=AssertionError("must not call quarkd")
            ),
            mock.patch.object(wp, "bridge_last_input", 77),
        ):
            status, _headers, body = self.request("GET", "/activity")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {"busy": False, "waiting": False, "lastActivity": 77, "nextScheduled": 0},
        )

    def test_activity_in_t3_mode_fails_closed_on_corrupt_db(self) -> None:
        Path(wp.T3_STATE).write_text("not sqlite")
        with mock.patch.dict(os.environ, {"WORKSPACE_UI": "t3"}):
            status, _headers, _body = self.request("GET", "/activity")
        self.assertEqual(status, 500)

    def test_t3_pair_returns_credential(self) -> None:
        fake = subprocess.CompletedProcess(
            ["t3"], 0, stdout=json.dumps({"credential": "KHQEEYFYZPP9", "id": "1"}), stderr=""
        )
        with mock.patch.object(wp.subprocess, "run", return_value=fake):
            status, headers, body = self.request("POST", "/t3-pair")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(body), {"credential": "KHQEEYFYZPP9"})

    def test_t3_pair_rejects_bad_credential(self) -> None:
        fake = subprocess.CompletedProcess(
            ["t3"], 0, stdout=json.dumps({"credential": "bad token with spaces"}), stderr=""
        )
        with mock.patch.object(wp.subprocess, "run", return_value=fake):
            status, _headers, _body = self.request("POST", "/t3-pair")
        self.assertEqual(status, 500)


if __name__ == "__main__":
    unittest.main()
