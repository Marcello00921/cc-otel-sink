# -*- coding: utf-8 -*-
"""The README is copied into people's settings, so its examples are tested too.

A SessionStart hook in ~/.claude/settings.json runs in whatever folder Claude Code was opened in.
With a relative path (`python tools/otel_sink.py --ensure`) it runs the otel_sink.py of that
folder, which may be someone else's file. The hook must name the script by an absolute path, and
the install line must save the file to that same path.
"""
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
GUIDE = "https://marcello00921.github.io/claude-code-token-usage-cost/"

FENCE = re.compile(r"```(\w*)\n(.*?)```", re.S)
SCRIPT = re.compile(r"(\S*otel_sink\.py)")


def blocks(text, lang):
    return [body for kind, body in FENCE.findall(text) if kind == lang]


def hook_commands(text):
    """Every `command` of every hook in the README's JSON blocks."""
    out = []
    for body in blocks(text, "json"):
        data = json.loads(body)
        for groups in (data.get("hooks") or {}).values():
            for group in groups:
                out += [h.get("command", "") for h in group.get("hooks", [])]
    return out


def is_absolute(path):
    return path.startswith(("~/", "$HOME/", "${HOME}/", "/")) or bool(re.match(r"^[A-Za-z]:[/\\]", path))


def problems(text):
    found = []
    for body in blocks(text, "json"):
        try:
            json.loads(body)
        except ValueError as e:
            found.append("JSON block does not parse: %s" % e)
            return found
    hooks = [c for c in hook_commands(text) if "otel_sink.py" in c]
    if not hooks:
        found.append("no hook runs otel_sink.py")
    paths = set()
    for cmd in hooks:
        m = SCRIPT.search(cmd)
        path = m.group(1) if m else cmd
        paths.add(path)
        if not is_absolute(path):
            found.append("hook uses a relative path: %r" % cmd)
    for path in paths:
        if not re.search(r"curl\S*\s.*-o\s+" + re.escape(path) + r"\s", text):
            found.append("no install line saves the file to %s" % path)
    for line in text.splitlines():
        m = re.match(r"\s*python3?\s+(\S*otel_sink\.py)\b", line)
        if m and not is_absolute(m.group(1)):
            found.append("command with a relative path: %r" % line.strip())
    if GUIDE not in text:
        found.append("no link to the guide page")
    return found


class ReadmeTest(unittest.TestCase):
    def setUp(self):
        self.text = README.read_text(encoding="utf-8")

    def test_1_examples_use_the_installed_absolute_path(self):
        self.assertEqual(problems(self.text), [])

    def test_2_negative_control_relative_hook_is_caught(self):
        # the README as it was before 2026-12-19: the check must fail on it, or it proves nothing
        bad = self.text.replace("~/.claude/otel_sink.py --ensure", "tools/otel_sink.py --ensure")
        self.assertNotEqual(bad, self.text)
        self.assertTrue(any("relative path" in p for p in problems(bad)))

    def test_3_negative_control_install_path_must_match(self):
        bad = re.sub(r"-o ~/\.claude/otel_sink\.py", "-o otel_sink.py", self.text)
        self.assertNotEqual(bad, self.text)
        self.assertTrue(any("install line" in p for p in problems(bad)))

    def test_4_negative_control_broken_json_is_caught(self):
        bad = self.text.replace('"CLAUDE_CODE_ENABLE_TELEMETRY": "1",', '"CLAUDE_CODE_ENABLE_TELEMETRY": "1"')
        self.assertNotEqual(bad, self.text)
        self.assertTrue(any("does not parse" in p for p in problems(bad)))


if __name__ == "__main__":
    unittest.main()
