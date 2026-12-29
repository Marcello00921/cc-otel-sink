# cc-otel-sink

[![tests](https://github.com/Marcello00921/cc-otel-sink/actions/workflows/tests.yml/badge.svg)](https://github.com/Marcello00921/cc-otel-sink/actions/workflows/tests.yml)

A tiny **local** OpenTelemetry collector for Claude Code. It takes the OTLP/HTTP-JSON that Claude
Code exports and appends it to one `.jsonl` file per day and signal. Nothing leaves the machine.
No Docker, no Grafana, standard library only.

Once it is [installed](#install):

```sh
python ~/.claude/otel_sink.py --ensure                  # start the collector detached, if it is not up yet
python ~/.claude/otel_sink.py --summary                 # cost and tokens per session, today
python ~/.claude/otel_sink.py --summary --day=2026-10-05
```

Guide: [How to see Claude Code token usage and cost per session](https://marcellozamproni.com/claude-code-token-usage-cost/)
(status line, `/usage` and this collector, side by side).

## The problem

Claude Code reports cost, tokens and API events through OpenTelemetry, but you need somewhere to
send them. The exporters it offers are `otlp`, `prometheus`, `console` and `none`:

- `console` writes into the interactive session's terminal and garbles the UI;
- `prometheus` opens one port **per process**: with several `claude` processes alive (subagents,
  background sessions, scheduled runs) they fight over it;
- `otlp` needs a collector. With none listening, the SDK drops the data, and the usual collector
  stacks (Docker, the OpenTelemetry Collector, Grafana) are a lot for one machine.

## How it works

- `--serve` listens on `127.0.0.1:14318` and accepts `POST /v1/metrics`, `/v1/logs` and
  `/v1/traces`. JSON can be plain or sent with `Content-Encoding: gzip`. The collector appends
  each decoded body to `<dir>/<date>_<signal>.jsonl` with a timestamp. It drops broken bodies,
  protobuf and gzip payloads that expand beyond 8,000,000 bytes. It still replies with 200 so
  the exporter does not retry.
- `--ensure` is meant for a `SessionStart` hook. If the port already answers, it returns in
  milliseconds. If not, it starts `--serve` fully detached (no console window on Windows, a new
  session elsewhere) and returns. It always exits 0, so it cannot break a session.
- On Windows the port is bound with `SO_EXCLUSIVEADDRUSE`. Python's HTTP server sets
  `SO_REUSEADDR`, and on Windows that lets a **second** server bind a port that is already
  listening, so two collectors would split the data between them.
- `--summary` reads the day's `logs` file and adds up the `api_request` events per `session.id`:
  `cost_usd`, input, output, cache-read and cache-creation tokens, and the number of requests.

The default port is 14318, not the usual 4318: Windows often reserves ranges around 4318 for
Hyper-V and WSL (`netsh interface ipv4 show excludedportrange protocol=tcp`).

## Install

Python 3.8+ and the standard library only. One file, no clone needed:

```sh
curl -fsSL -o ~/.claude/otel_sink.py https://raw.githubusercontent.com/Marcello00921/cc-otel-sink/main/otel_sink.py
python ~/.claude/otel_sink.py --help
```

On Windows PowerShell type `curl.exe` instead of `curl`. Keep the file in `~/.claude/` and call it
by that absolute path: a hook in your user settings runs in whatever folder you open, so a
relative path such as `tools/otel_sink.py` would run the `otel_sink.py` of that folder, which may
not be yours.

| environment variable | default | meaning |
|---|---|---|
| `CC_OTEL_SINK_DIR` | `~/.claude/otel-sink` | where the `.jsonl` files go |
| `CC_OTEL_SINK_PORT` | `14318` | port on `127.0.0.1` |

To change one, set it in the `env` block [below](#using-it-with-claude-code), where the hook gets it, and also in
the shell where you run `--summary`. With another port, change `OTEL_EXPORTER_OTLP_ENDPOINT` too. The older names,
`OTEL_SINK_DIR` and `OTEL_SINK_PORT`, still work in a shell but not in the hook: Claude Code
[does not pass `OTEL_*` variables](https://code.claude.com/docs/en/monitoring-usage#administrator-configuration)
to the processes it starts.

## Using it with Claude Code

Turn telemetry on and point it at the collector, in `~/.claude/settings.json` (or the project's
`.claude/settings.json`), and start the collector from a `SessionStart` hook:

```json
{
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_METRICS_EXPORTER": "otlp",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:14318"
  },
  "hooks": {
    "SessionStart": [
      { "hooks": [ { "type": "command", "command": "python ~/.claude/otel_sink.py --ensure" } ] }
    ]
  }
}
```

Claude Code runs a hook command through `sh` on macOS and Linux and Git Bash on Windows, which
expand `~`. On Windows without Git Bash hooks run in PowerShell, which does not expand `~` for
`python`; there, write `$HOME/.claude/otel_sink.py`. Use `python3` where that is your
interpreter's name.

The protocol must be `http/json`: the collector does not decode protobuf. Prompt text and tool
content are **not** exported unless you turn on `OTEL_LOG_USER_PROMPTS` or the `OTEL_LOG_TOOL_*`
options yourself, and this collector does not need them.

An `env` block in `~/.claude/settings.json` wins over variables set in your shell. If you already
point telemetry somewhere in your user settings and want one run to go to another collector, pass
the block with `--settings '{"env": {...}}'` instead of exporting it in the shell: an exported
`OTEL_EXPORTER_OTLP_ENDPOINT` is silently ignored and the data goes to the endpoint in the file.

Then ask for the day's numbers:

```sh
python ~/.claude/otel_sink.py --summary
```

```json
{
 "5f0c2a7e-1b3d-4c8e-9a10-7d2b6e4f8c31": {"cost_usd": 1.42, "input": 18233, "output": 9120, "cache_read": 2210554, "cache_creation": 10240, "requests": 61}
}
```

`{}` means there is nothing to add up yet. The message after it (on stderr) says whether the collector is up and
where it looked. Sessions that were already open when you changed the settings do not send data.

## Example (measured, real Claude Code run)

Claude Code 2.1.351 on Windows 11, Python 3.13, collector on a free port with a throwaway
`OTEL_SINK_DIR`. One headless call, `claude -p "Reply with the single word: ok" --model haiku
--max-turns 1`, with the five settings above passed through `--settings` and short export intervals
(`OTEL_METRIC_EXPORT_INTERVAL=2000`, `OTEL_LOGS_EXPORT_INTERVAL=1000`):

- `logs.jsonl` got 4 bodies (`user_prompt` and `api_request` events), `metrics.jsonl` 3 bodies
  (`claude_code.session.count`, `claude_code.token.usage`, `claude_code.cost.usage`);
- `--summary` returned one session (shown in the current format, with the default 0 for unreported cache creation): `{"cost_usd": 0.0068338, "input": 2, "output": 4, "cache_read": 0, "cache_creation": 0, "requests": 1}`;
- the prompt text was not in any file (prompt logging was off).

## Example (measured, synthetic data)

A run on Windows 11, Python 3.13, with a throwaway `OTEL_SINK_DIR` and a free port. Four OTLP-JSON
log bodies were posted to `/v1/logs`: three `api_request` events from two made-up sessions and one
`tool_result` event with `cost_usd: 9.99` that the summary must ignore.

- all 4 bodies were answered 200 and written, one line each;
- `--ensure` with the collector already up returned 0 in 0.2 s, without starting a second one;
- `--summary` added up only the `api_request` events (the 9.99 is not in the total). The output below shows the current format with zero as the default for missing cache creation counts.

```json
{
 "demo-session-a": {"cost_usd": 0.2, "input": 2400, "output": 650, "cache_read": 113000, "cache_creation": 0, "requests": 2},
 "demo-session-b": {"cost_usd": 0.3, "input": 4200, "output": 1100, "cache_read": 0, "cache_creation": 0, "requests": 1}
}
```

(The real output is indented one field per line; it is folded here to save space.)

## Platform notes

- Tested on Windows 11 (Python 3.12 and 3.13) and Ubuntu under WSL (Python 3.14); CI runs the
  suite on Ubuntu and Windows (3.10 and 3.13). macOS runs in CI without blocking; reports are welcome.
- The `.jsonl` files grow by a few MB per busy day. Nothing rotates or deletes them; remove old
  days yourself.
- `--summary` reads the event names `api_request` and `claude_code.api_request`. If a Claude Code
  release renames the event or its attributes, the summary goes to zero while the raw files keep
  everything.

## Tests

```sh
python -m unittest -v
```

The suite starts a collector on a free port, posts real OTLP-JSON bodies and checks the file and
the summary. It also checks that unknown paths are not written, that `--serve` yields a busy port,
and has a negative control: with the `event.name` filter switched off, the summary must count a
`tool_result` event it should ignore. That proves the filter test can fail.

`tests/test_readme.py` checks this README too: every JSON example parses, the hook calls the
script by an absolute path, and the install line saves the file to that same path. Each check
has a negative control (a relative hook path, a mismatched install path, a broken JSON block).

## License

MIT, see [LICENSE](LICENSE).
