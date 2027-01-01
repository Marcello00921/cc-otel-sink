# -*- coding: utf-8 -*-
"""Tests for otel_sink. Run: python -m unittest"""
import gzip
import http.client
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import otel_sink as os_  # noqa: E402


def event(session, cost, inp, cache, name="api_request"):
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"attributes": [
        {"key": "event.name", "value": {"stringValue": name}},
        {"key": "session.id", "value": {"stringValue": session}},
        {"key": "cost_usd", "value": {"doubleValue": cost}},
        {"key": "input_tokens", "value": {"intValue": str(inp)}},
        {"key": "cache_read_tokens", "value": {"intValue": str(cache)}}]}]}]}]}


class OtelSinkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_dir = os_.DIR
        os_.DIR = pathlib.Path(tempfile.mkdtemp(prefix="otel_sink_test_"))
        s = socket.socket()
        s.bind((os_.HOST, 0))
        cls.port = s.getsockname()[1]
        s.close()
        threading.Thread(target=os_.serve, args=(cls.port,), daemon=True).start()
        for _ in range(100):
            if os_.is_up(cls.port):
                break
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(os_.DIR, ignore_errors=True)
        os_.DIR = cls.old_dir

    def post(self, path, body, ctype="application/json", encoding=None):
        req = urllib.request.Request("http://%s:%d%s" % (os_.HOST, self.port, path), data=body,
                                     headers={"Content-Type": ctype})
        if encoding:
            req.add_header("Content-Encoding", encoding)
        return urllib.request.urlopen(req, timeout=5)

    def post_chunked(self, body, encoding=None, *, raw=False):
        headers = {"Content-Type": "application/json", "Transfer-Encoding": "chunked"}
        if encoding:
            headers["Content-Encoding"] = encoding
        conn = http.client.HTTPConnection(os_.HOST, self.port, timeout=5)
        try:
            conn.request("POST", "/v1/logs", body=body, headers=headers,
                         encode_chunked=not raw)
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"{}")
        finally:
            conn.close()

    def logs_file(self):
        return os_.DIR / ("%s_logs.jsonl" % time.strftime("%Y-%m-%d"))

    def posted_logs(self, *requests):
        with tempfile.TemporaryDirectory() as tmp, patch.object(os_, "DIR", pathlib.Path(tmp)):
            for body, encoding in requests:
                with self.post("/v1/logs", body, encoding=encoding) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"{}")
            return [json.loads(line)["d"] for path in sorted(os_.DIR.glob("*_logs.jsonl"))
                    for line in path.read_text(encoding="utf-8").splitlines()]

    def test_gzip_and_plain_json_write_the_same_logs(self):
        body = b'{"resourceLogs":[]}'
        logs = self.posted_logs((body, None), (gzip.compress(body), "gzip"))
        self.assertEqual(logs, [json.loads(body)] * 2)

    def test_chunked_plain_and_gzip_write_the_same_logs(self):
        body = b'{"resourceLogs":[]}'
        zipped = gzip.compress(body)
        with tempfile.TemporaryDirectory() as tmp, patch.object(os_, "DIR", pathlib.Path(tmp)):
            self.post_chunked([body[:5], body[5:]])
            self.post_chunked([zipped[:7], zipped[7:]], "gzip")
            data = [json.loads(line)["d"] for line in self.logs_file().read_text(encoding="utf-8").splitlines()]
            self.assertEqual(data, [json.loads(body)] * 2)

    @patch.object(os_, "MAX_BODY", 128)
    def test_chunked_limit_applies_across_chunks(self):
        exact = b'{"ok":true}'.ljust(os_.MAX_BODY)
        over = b'{"too_big":true}'.ljust(os_.MAX_BODY + 1)
        with tempfile.TemporaryDirectory() as tmp, patch.object(os_, "DIR", pathlib.Path(tmp)):
            self.post_chunked([over[:64], over[64:]])
            self.assertFalse(self.logs_file().exists())
            self.post_chunked([exact[:64], exact[64:]])
            data = [json.loads(line)["d"] for line in self.logs_file().read_text(encoding="utf-8").splitlines()]
            self.assertEqual(data, [{"ok": True}])

    @patch.object(os_, "MAX_BODY", 128)
    def test_chunked_gzip_limit_applies_to_expanded_body(self):
        over = gzip.compress(b'{"too_big":true}'.ljust(os_.MAX_BODY + 1))
        self.assertLess(len(over), os_.MAX_BODY)
        with tempfile.TemporaryDirectory() as tmp, patch.object(os_, "DIR", pathlib.Path(tmp)):
            self.post_chunked([over[:8], over[8:]], "gzip")
            self.assertFalse(self.logs_file().exists())

    def test_malformed_chunk_is_dropped_and_next_request_is_written(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(os_, "DIR", pathlib.Path(tmp)):
            # Includes a valid JSON prefix followed by a malformed size; it must not be saved.
            self.post_chunked(b"2\r\n{}\r\nnot-hex\r\n", raw=True)
            self.assertFalse(self.logs_file().exists())
            self.post_chunked([b"{}", b" "])
            data = [json.loads(line)["d"] for line in self.logs_file().read_text(encoding="utf-8").splitlines()]
            self.assertEqual(data, [{}])

    def test_chunk_extensions_and_trailers_are_consumed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(os_, "DIR", pathlib.Path(tmp)):
            self.post_chunked(b"2;sample=value\r\n{}\r\n0\r\nX-Sample: value\r\n\r\n", raw=True)
            data = [json.loads(line)["d"] for line in self.logs_file().read_text(encoding="utf-8").splitlines()]
            self.assertEqual(data, [{}])

    def test_broken_gzip_is_dropped_and_the_next_request_is_written(self):
        truncated = gzip.compress(b'{"partial":true}')[:-8]  # complete JSON, missing gzip trailer
        logs = self.posted_logs((b"broken", "gzip"), (truncated, "gzip"), (b"{}", None))
        self.assertEqual(logs, [{}])

    @patch.object(os_, "MAX_BODY", 128)
    def test_gzip_limit_applies_to_the_expanded_body(self):
        exact = gzip.compress(b'{"ok":true}'.ljust(os_.MAX_BODY))
        over = gzip.compress(b'{"ok":false}'.ljust(os_.MAX_BODY + 1))
        self.assertLess(len(over), os_.MAX_BODY)
        logs = self.posted_logs((exact, "GZip"), (over, "gzip"))
        self.assertEqual(logs, [{"ok": True}])

    def test_1_receives_writes_and_sums(self):
        self.assertTrue(os_.is_up(self.port))
        for _ in range(2):
            self.assertEqual(self.post("/v1/logs", json.dumps(event("s1", 0.25, 10, 1000)).encode()).status, 200)
        self.post("/v1/logs", json.dumps(event("s1", 9.0, 1, 1, name="tool_result")).encode())
        r = self.post("/v1/logs", b"\x0a\x00protobuf", "application/x-protobuf")
        self.assertEqual(r.status, 200)                      # garbage is answered 200 and dropped
        self.post("/v1/metrics", json.dumps({"resourceMetrics": []}).encode())
        self.assertEqual(len(self.logs_file().read_text(encoding="utf-8").splitlines()), 3)
        s = os_.summary()["s1"]
        self.assertAlmostEqual(s["cost_usd"], 0.5)
        self.assertEqual((s["input"], s["cache_read"], s["requests"]), (20, 2000, 2))
        self.assertTrue((os_.DIR / ("%s_metrics.jsonl" % time.strftime("%Y-%m-%d"))).exists())

    def test_summary_counts_cache_creation_per_session(self):
        for count in (120, 80):
            payload = event("writer", 0.1, 10, 30)
            attrs = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["attributes"]
            attrs.append({"key": "cache_creation_tokens", "value": {"intValue": str(count)}})
            self.post("/v1/logs", json.dumps(payload).encode())
        self.post("/v1/logs", json.dumps(event("reader", 0.1, 10, 30)).encode())

        sessions = os_.summary()
        self.assertEqual(sessions["writer"]["cache_creation"], 200)
        self.assertEqual(sessions["writer"]["cache_read"], 60)
        self.assertEqual(sessions["reader"]["cache_creation"], 0)

    def test_2_unknown_path_is_not_written(self):
        before = len(list(os_.DIR.glob("*.jsonl")))
        self.post("/v1/other", b"{}")
        self.assertEqual(len(list(os_.DIR.glob("*.jsonl"))), before)

    def test_3_ensure_does_nothing_when_up_and_serve_yields_busy_port(self):
        old = os_.PORT
        os_.PORT = self.port
        try:
            self.assertEqual(os_.ensure(), 0)
        finally:
            os_.PORT = old
        self.assertEqual(os_.serve(self.port), 0)           # port taken: returns instead of raising
        with self.assertRaises(OSError):                     # and a second server cannot bind it at all
            os_._ExclusiveServer((os_.HOST, self.port), os_._H).server_close()

    def test_3b_ensure_follows_the_configured_port(self):
        # ensure() must look at the port it is configured with right now. A frozen default
        # (`is_up(port=PORT)`) checks 14318 instead: on a machine with 14318 free it spawned a real
        # detached collector during the tests, and with 14318 busy it never spawned at all.
        calls = []
        real_spawn, old = os_._spawn_detached, os_.PORT
        os_._spawn_detached = lambda cmd: calls.append(cmd)
        try:
            os_.PORT = self.port                      # up: nothing to start
            self.assertEqual(os_.ensure(), 0)
            self.assertEqual(calls, [])
            s = socket.socket()
            s.bind((os_.HOST, 0))
            free = s.getsockname()[1]
            s.close()
            os_.PORT = free                           # down: start exactly one --serve
            self.assertEqual(os_.ensure(), 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][-1], "--serve")
        finally:
            os_._spawn_detached, os_.PORT = real_spawn, old

    def test_3c_listens_at_once_even_when_hostname_lookup_stalls(self):
        # http.server.HTTPServer.server_bind() calls socket.getfqdn() between bind() and listen().
        # On macOS 15+ that lookup can stall ~35 s (actions/runner-images#14409): the port is taken
        # but nothing listens, so Claude Code's first events are lost. Simulate the stall here.
        real = socket.getfqdn
        socket.getfqdn = lambda *a, **k: (time.sleep(3), real(*a, **k))[1]
        try:
            s = socket.socket()
            s.bind((os_.HOST, 0))
            port = s.getsockname()[1]
            s.close()
            threading.Thread(target=os_.serve, args=(port,), daemon=True).start()
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not os_.is_up(port):
                time.sleep(0.05)
            self.assertTrue(os_.is_up(port), "collector not listening 1.5 s after serve() started")
        finally:
            socket.getfqdn = real

    def test_3d_ensure_in_tests_never_spawns_a_real_collector(self):
        # Guard for the suite itself: with the server up, ensure() must not start a process.
        calls, real_spawn, old = [], os_._spawn_detached, os_.PORT
        os_._spawn_detached = lambda cmd: calls.append(cmd)
        os_.PORT = self.port
        try:
            os_.ensure()
        finally:
            os_._spawn_detached, os_.PORT = real_spawn, old
        self.assertEqual(calls, [])

    def test_summary_day_arguments(self):
        import contextlib
        import io

        record = {"d": event("historical", 0.25, 10, 1000)}
        (os_.DIR / "2000-02-29_logs.jsonl").write_text(json.dumps(record), encoding="utf-8")
        for args in (["--day=2000-02-29"], ["--day", "2000-02-29"]):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(os_.main(["--summary", *args]), 0)
                self.assertEqual(json.loads(output.getvalue())["historical"]["requests"], 1)
        for args in (["--day"], ["--day="], ["--day", "2001-02-29"], ["--day=20000229"], ["--day", "2000-2-9"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(os_.main(["--summary", *args]), 2)
                self.assertEqual(len(error.getvalue().splitlines()), 1)

    def run_python(self, args, env):
        base = {k: v for k, v in os.environ.items() if "OTEL_SINK" not in k}
        return subprocess.run([sys.executable, *args], env={**base, **env}, cwd=str(ROOT), timeout=60,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def test_settings_survive_the_environment_of_a_hook(self):
        # Claude Code does not pass OTEL_* variables to hooks, so OTEL_SINK_PORT never got to `--ensure`.
        def settings(env, in_hook):
            env = {k: v for k, v in env.items() if not (in_hook and k.startswith("OTEL_"))}
            return self.run_python(["-c", "import otel_sink as s; print(s.PORT, s.DIR.name)"], env).stdout.strip()
        new = {"CC_OTEL_SINK_PORT": "15001", "CC_OTEL_SINK_DIR": "new"}
        old = {"OTEL_SINK_PORT": "15002", "OTEL_SINK_DIR": "old"}
        self.assertEqual(settings(new, in_hook=True), "15001 new")
        self.assertEqual(settings(old, in_hook=True), "14318 otel-sink")   # the bug: why the names changed
        self.assertEqual(settings(old, in_hook=False), "15002 old")        # still read in a shell
        self.assertEqual(settings({**old, **new}, in_hook=False), "15001 new")

    def test_empty_summary_says_why(self):
        def summary(folder, port, *day):
            r = self.run_python(["otel_sink.py", "--summary", *day],
                                {"CC_OTEL_SINK_DIR": folder, "CC_OTEL_SINK_PORT": str(port)})
            self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {}))
            return r.stderr
        with tempfile.TemporaryDirectory() as folder:
            self.assertIn("nothing is listening on 127.0.0.1:1.", summary(folder, 1))
            self.assertIn("something is listening", summary(folder, self.port))
            pathlib.Path(folder, "2001-01-01_logs.jsonl").write_text(
                json.dumps({"d": event("s", 1, 1, 1, name="user_prompt")}), encoding="utf-8")
            self.assertIn("no api_request event yet", summary(folder, 1, "--day=2001-01-01"))

    def test_4_summary_of_missing_day_is_empty(self):
        self.assertEqual(os_.summary("1999-01-01"), {})

    def test_5_negative_control_filter_matters(self):
        # if the summary did not filter by event.name, the tool_result event (cost 9.0) would be counted
        orig = os_._attrs
        os_._attrs = lambda items: dict(orig(items), **{"event.name": "api_request"})
        try:
            self.assertNotAlmostEqual(os_.summary().get("s1", {}).get("cost_usd", 0), 0.5)
        finally:
            os_._attrs = orig

    def test_6_help_exits_zero_unknown_option_exits_two(self):
        # the README's install line runs `python otel_sink.py --help`; under `set -e` a non-zero rc
        # stopped the copy-pasted install, so asking for help must succeed and a typo must not
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(os_.main(["--help"]), 0)
            self.assertEqual(os_.main(["-h"]), 0)
            self.assertEqual(os_.main(["--sevre"]), 2)

    def test_invalid_port_does_not_traceback_or_fall_back(self):
        today = time.strftime("%Y-%m-%d")
        for bad in ("auto", "99999", "0"):
            with self.subTest(port=bad), tempfile.TemporaryDirectory() as folder:
                env = {"CC_OTEL_SINK_DIR": folder, "CC_OTEL_SINK_PORT": bad}

                r_ensure = self.run_python(["otel_sink.py", "--ensure"], env)
                self.assertEqual(r_ensure.returncode, 0)
                self.assertEqual(len(r_ensure.stderr.splitlines()), 1)
                self.assertIn("CC_OTEL_SINK_PORT", r_ensure.stderr)
                self.assertIn(bad, r_ensure.stderr)

                r_serve = self.run_python(["otel_sink.py", "--serve"], env)
                self.assertEqual(r_serve.returncode, 2)
                self.assertEqual(len(r_serve.stderr.splitlines()), 1)
                self.assertIn("CC_OTEL_SINK_PORT", r_serve.stderr)
                self.assertIn(bad, r_serve.stderr)

                r_empty = self.run_python(["otel_sink.py", "--summary"], env)
                self.assertEqual(r_empty.returncode, 0)
                self.assertEqual(json.loads(r_empty.stdout), {})
                self.assertNotIn("Traceback", r_empty.stderr)

                pathlib.Path(folder, f"{today}_logs.jsonl").write_text(
                    json.dumps({"d": event("s-bad-port", 0.25, 10, 5)}), encoding="utf-8")
                r_data = self.run_python(["otel_sink.py", "--summary"], env)
                self.assertEqual(r_data.returncode, 0)
                self.assertEqual(json.loads(r_data.stdout)["s-bad-port"]["requests"], 1)


if __name__ == "__main__":
    unittest.main()

    def test_non_object_json_bodies_are_answered_200_and_not_written(self):
        good = json.dumps(event("good", 0.25, 10, 1000)).encode()
        for body in (b"[1]", b'"hello"', b"null"):
            logs = self.posted_logs((body, None), (good, None))
            self.assertEqual(logs, [json.loads(good)])

    def test_summary_skips_non_object_lines_and_counts_good_neighbors(self):
        day = time.strftime("%Y-%m-%d")
        p = os_.DIR / ("%s_logs.jsonl" % day)
        before = p.read_text(encoding="utf-8") if p.exists() else ""
        good = event("s_bad_neighbors", 0.5, 20, 300)
        with patch.object(os_, "DIR", os_.DIR):
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.time(), "d": good}) + "\n")
                for bad in ([1], "hello", None):
                    f.write(json.dumps({"t": time.time(), "d": bad}) + "\n")
                f.write(json.dumps({"t": time.time(), "d": good}) + "\n")
            try:
                result = os_.summary(day)["s_bad_neighbors"]
                self.assertEqual(result["requests"], 2)
                self.assertAlmostEqual(result["cost_usd"], 1.0)
                self.assertEqual(result["input"], 40)
            finally:
                p.write_text(before, encoding="utf-8")
