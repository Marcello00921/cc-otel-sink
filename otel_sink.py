# -*- coding: utf-8 -*-
"""otel_sink: a tiny LOCAL OTLP/HTTP-JSON collector for Claude Code telemetry. Nothing leaves the machine.

Claude Code exports telemetry through OpenTelemetry with four exporters: `otlp`, `prometheus`,
`console`, `none`.
  * `console` writes into the interactive session's terminal and garbles the TUI;
  * `prometheus` opens ONE port per process: with many `claude` processes alive they fight for it;
  * `otlp` with `OTEL_EXPORTER_OTLP_PROTOCOL=http/json` to 127.0.0.1:14318 -> this collector, which
    only appends each body to `<dir>/<date>_<signal>.jsonl`. With no collector up, the SDK drops data.
No Docker, no Grafana, standard library only. Protobuf or garbage bodies are dropped, never crash it.
Prompt and tool content are not captured unless you turn on OTEL_LOG_USER_PROMPTS / OTEL_LOG_TOOL_*
yourself; this collector does not need them.

    python otel_sink.py --ensure     (SessionStart hook: start detached if the port is free; ~ms otherwise)
    python otel_sink.py --serve      (the server itself, in the foreground)
    python otel_sink.py --summary [--day=YYYY-MM-DD]   (cost and tokens per session from api_request events)

Settings (environment):
  CC_OTEL_SINK_DIR    where the .jsonl files go (default: ~/.claude/otel-sink)
  CC_OTEL_SINK_PORT   port on 127.0.0.1 (default 14318; 4318 falls in a range Windows often reserves,
                      see `netsh interface ipv4 show excludedportrange protocol=tcp`)
The older names without CC_ are still read, but they never reach a hook: Claude Code does not pass
OTEL_* variables to the processes it starts.
"""
from __future__ import annotations

import datetime
import gzip
import io
import json
import os
import pathlib
import socket
import socketserver
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

for _f in (sys.stdout, sys.stderr):
    try:
        _f.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _setting(name):
    # CC_ first: Claude Code strips OTEL_* from the environment of hooks, so with OTEL_SINK_PORT the
    # SessionStart hook started the collector on the default port and the exporter found nobody.
    return os.environ.get("CC_" + name) or os.environ.get(name)


def _parse_port(raw: "str | None") -> "tuple[int | None, str | None]":
    if not raw:
        return 14318, None
    try:
        n = int(raw, 10)
    except ValueError:
        return None, raw
    if not (1 <= n <= 65535):
        return None, raw
    return n, None


DIR = pathlib.Path(_setting("OTEL_SINK_DIR") or (pathlib.Path.home() / ".claude" / "otel-sink"))
HOST = "127.0.0.1"
PORT, _PORT_ERROR = _parse_port(_setting("OTEL_SINK_PORT"))
SIGNALS = {"/v1/metrics": "metrics", "/v1/logs": "logs", "/v1/traces": "traces"}
MAX_BODY = 8_000_000


class _H(BaseHTTPRequestHandler):
    def _chunk_line(self):
        # Cap size lines, extensions and individual trailer lines.
        line = self.rfile.readline(8193)
        if len(line) > 8192 or not line.endswith(b"\r\n"):
            raise ValueError("invalid chunk line")
        return line[:-2]

    def _read_chunked(self):
        body = bytearray()
        oversized = False
        while True:
            token = self._chunk_line().split(b";", 1)[0]
            if not token or any(c not in b"0123456789abcdefABCDEF" for c in token):
                raise ValueError("invalid chunk size")
            size = int(token, 16)
            if size == 0:
                # Consume optional trailers through the empty line without retaining them.
                total = 0
                while True:
                    line = self._chunk_line()
                    total += len(line) + 2
                    if total > 65536:
                        raise ValueError("chunk trailers too large")
                    if not line:
                        return b"" if oversized else body
            if size > MAX_BODY - len(body):
                oversized = True
                body.clear()
            # Read even discarded chunks in bounded pieces so the sender can finish its
            # request and receive the usual 200 response, without buffering its whole body.
            while size:
                n = min(size, 65536)
                data = self.rfile.read(n)
                if len(data) != n:
                    raise ValueError("truncated chunk")
                if not oversized:
                    body.extend(data)
                size -= n
            if self.rfile.read(2) != b"\r\n":
                raise ValueError("invalid chunk terminator")

    def do_POST(self):  # noqa: N802
        signal = SIGNALS.get(self.path.split("?")[0])
        try:
            encoding = self.headers.get("Transfer-Encoding", "").strip().lower()
            if encoding == "chunked":
                body = self._read_chunked()
            elif not encoding:
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(n, MAX_BODY)) if n else b""
            else:
                body = b""  # unsupported transfer coding
        except (ValueError, OSError):
            body = b""  # malformed framing: drop it, just like malformed JSON
        if signal and body:
            try:
                if self.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                    with gzip.GzipFile(fileobj=io.BytesIO(body), mode="rb") as stream:
                        body = stream.read(MAX_BODY + 1)  # distinguish an exact fit from a larger body
                    if len(body) > MAX_BODY:
                        raise ValueError("expanded body too large")
                d = json.loads(body)
                if not isinstance(d, dict):
                    raise ValueError("JSON body must be an object")
                DIR.mkdir(parents=True, exist_ok=True)
                with open(DIR / ("%s_%s.jsonl" % (time.strftime("%Y-%m-%d"), signal)), "a", encoding="utf-8") as f:
                    f.write(json.dumps({"t": time.time(), "d": d}, ensure_ascii=False) + "\n")
            except Exception:
                pass                                     # protobuf or garbage: drop it, never crash
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def is_up(port: "int | None" = None) -> bool:
    # Read PORT at call time: a default of `port=PORT` is frozen when the module loads.
    port = PORT if port is None else port
    if port is None:
        return False
    try:
        with socket.create_connection((HOST, port), timeout=0.2):
            return True
    except OSError:
        return False


def _spawn_detached(cmd):
    """Start a process that outlives the hook that launched it, with no console window."""
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED | NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, **kw)


def ensure() -> int:
    if PORT is None:
        print(f"invalid CC_OTEL_SINK_PORT {_PORT_ERROR!r}; expected a whole number from 1 to 65535", file=sys.stderr)
        return 0
    if is_up():
        return 0
    exe = sys.executable
    w = pathlib.Path(exe).with_name("pythonw.exe")
    _spawn_detached([str(w) if w.exists() else exe, str(pathlib.Path(__file__).resolve()), "--serve"])
    return 0


class _ExclusiveServer(ThreadingHTTPServer):
    """ThreadingHTTPServer sets SO_REUSEADDR, and on Windows that lets a SECOND server bind a port that is
    already listening: two collectors would split the data. Bind exclusively instead."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Skip HTTPServer.server_bind(): it calls socket.getfqdn() between bind() and listen(), and on
        # macOS 15+ that lookup can stall ~35 s (actions/runner-images#14409). The port would be taken
        # with nothing listening, and Claude Code's first events of the session would be lost.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve(port: "int | None" = None) -> int:
    port = PORT if port is None else port
    if port is None:
        print(f"invalid CC_OTEL_SINK_PORT {_PORT_ERROR!r}; expected a whole number from 1 to 65535", file=sys.stderr)
        return 2
    if is_up(port):
        return 0
    try:
        srv = _ExclusiveServer((HOST, port), _H)
    except OSError:
        return 0                                         # another collector won the port
    srv.serve_forever()
    return 0


def _attrs(items) -> dict:
    out = {}
    for a in items or []:
        v = a.get("value") or {}
        out[a.get("key")] = next(iter(v.values()), None) if v else None
    return out


def summary(day: str | None = None) -> dict:
    """{session.id: {cost_usd, input, output, cache_read, cache_creation, requests}} from the day's api_request events."""
    day = day or time.strftime("%Y-%m-%d")
    out: dict = {}
    p = DIR / ("%s_logs.jsonl" % day)
    if not p.exists():
        return out
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(ln)["d"]
            if not isinstance(d, dict):
                continue
        except Exception:
            continue
        for rl in d.get("resourceLogs") or []:
            for sl in rl.get("scopeLogs") or []:
                for lr in sl.get("logRecords") or []:
                    a = _attrs(lr.get("attributes"))
                    if a.get("event.name") not in ("api_request", "claude_code.api_request"):
                        continue
                    s = out.setdefault(str(a.get("session.id")),
                                       {"cost_usd": 0.0, "input": 0, "output": 0, "cache_read": 0,
                                        "cache_creation": 0, "requests": 0})
                    s["requests"] += 1
                    for k, c in (("cost_usd", "cost_usd"), ("input", "input_tokens"), ("output", "output_tokens"),
                                 ("cache_read", "cache_read_tokens"), ("cache_creation", "cache_creation_tokens")):
                        try:
                            s[k] += float(a.get(c) or 0) if k == "cost_usd" else int(float(a.get(c) or 0))
                        except Exception:
                            pass
    return out


def why_empty(day: str | None = None) -> str:
    """What to look at when the summary is `{}`."""
    day = day or time.strftime("%Y-%m-%d")
    p = DIR / ("%s_logs.jsonl" % day)
    if p.exists():
        return "%s has data, but no api_request event yet: send a prompt in Claude Code first" % p
    if PORT is None:
        return "no data for %s in %s; CC_OTEL_SINK_PORT %r is invalid (expected 1..65535)" % (day, DIR, _PORT_ERROR)
    if is_up():
        state = ("something is listening on %s:%d. Only sessions started after you turned telemetry on send data, "
                 "and the port in OTEL_EXPORTER_OTLP_ENDPOINT must be %d" % (HOST, PORT, PORT))
    else:
        state = "nothing is listening on %s:%d. Start the collector with --ensure" % (HOST, PORT)
    return "no data for %s in %s; %s" % (day, DIR, state)


def main(argv=None) -> int:
    a = sys.argv[1:] if argv is None else argv
    if "--serve" in a:
        return serve()
    if "--summary" in a:
        day = None
        for i, arg in enumerate(a):
            if arg == "--day":
                day = a[i + 1] if i + 1 < len(a) else ""
            elif arg.startswith("--day="):
                day = arg.split("=", 1)[1]
            else:
                continue
            try:
                if datetime.date.fromisoformat(day).isoformat() != day:
                    raise ValueError
            except ValueError:
                print("--day requires a valid date in YYYY-MM-DD format", file=sys.stderr)
                return 2
        found = summary(day)
        print(json.dumps(found, ensure_ascii=False, indent=1), flush=True)
        if not found:
            print(why_empty(day), file=sys.stderr)       # stdout stays plain JSON
        return 0
    if "--ensure" in a:
        try:
            return ensure()
        except Exception:
            return 0                                     # a SessionStart hook must never break the session
    print(__doc__)
    return 0 if ("--help" in a or "-h" in a) else 2   # asking for help is not a usage error


if __name__ == "__main__":
    sys.exit(main())
