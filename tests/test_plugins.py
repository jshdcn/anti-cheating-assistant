"""Tests for the stdlib fetch/git MCP plugins (run with unittest)."""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FETCH_BIN = ROOT / "plugins" / "mcp-server-fetch" / "bin" / "mcp-server-fetch"
GIT_BIN = ROOT / "plugins" / "mcp-server-git" / "bin" / "mcp-server-git"


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    html = b"""<!doctype html>
<html><head><title>Sample Page</title><meta charset="utf-8"></head>
<body><nav>skip navigation</nav>
<article><h1>Heading</h1><p>Hello <strong>world</strong> and <a href="/next">link</a>.</p>
<ul><li>One</li><li>Two</li></ul>
<pre><code class="language-python">print(1)</code></pre></article></body></html>"""

    def do_GET(self):
        if self.path == "/robots.txt":
            body = b"User-agent: *\nDisallow: /private\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/private":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"secret")
            return
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/page")
            self.end_headers()
            return
        if self.path.startswith("/page"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(self.html)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


def _start_http_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _run_mcp(binary, requests, *args, timeout=15):
    payload = "\n".join(json.dumps(item) for item in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, str(binary), *args],
        input=payload.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    responses = {}
    for line in proc.stdout.decode("utf-8").splitlines():
        if line.strip():
            obj = json.loads(line)
            responses[obj.get("id")] = obj
    if proc.returncode != 0:
        raise AssertionError(
            f"{binary.name} exited {proc.returncode}: {proc.stderr.decode('utf-8', errors='replace')}"
        )
    return responses


def _discover(rid=1):
    return {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "server/discover",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            }
        },
    }


def _call(rid, name, arguments):
    return {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


class FetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.base = _start_http_server()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_protocol_and_schema(self):
        responses = _run_mcp(
            FETCH_BIN,
            [_discover(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}],
            "--transport", "stdio",
        )
        self.assertEqual(
            responses[1]["result"]["supportedVersions"], ["2026-07-28"]
        )
        tools = responses[2]["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["fetch"])
        schema = tools[0]["inputSchema"]
        self.assertEqual(schema["required"], ["url"])

    def test_private_address_refused_by_default(self):
        response = _run_mcp(
            FETCH_BIN,
            [_call(1, "fetch", {"url": self.base + "/page"})],
            "--transport", "stdio",
            "--ignore-robots-txt",
        )
        result = response[1]["result"]
        self.assertTrue(result["isError"])
        self.assertIn("not a public address", result["content"][0]["text"])

    def test_allowed_private_fetch_markdown_and_robots(self):
        responses = _run_mcp(
            FETCH_BIN,
            [
                _call(1, "fetch", {"url": self.base + "/page"}),
                _call(2, "fetch", {"url": self.base + "/private"}),
                _call(3, "fetch", {"url": self.base + "/redirect"}),
                _call(4, "fetch", {"url": self.base + "/page", "max_length": 30}),
            ],
            "--transport", "stdio",
            "--no-readability-js",
            "--allow-private-ips",
            "--timeout-ms", "5000",
        )
        text = responses[1]["result"]["content"][0]["text"]
        self.assertFalse(responses[1]["result"]["isError"])
        self.assertIn("# Sample Page", text)
        self.assertIn("**world**", text)
        self.assertIn("[link](" + self.base + "/next)", text)
        self.assertIn("- One", text)
        self.assertIn("```python", text)
        self.assertNotIn("skip navigation", text)

        blocked = responses[2]["result"]
        self.assertTrue(blocked["isError"])
        self.assertIn("robots.txt", blocked["content"][0]["text"])

        redirected = responses[3]["result"]
        self.assertFalse(redirected["isError"])
        self.assertIn("Contents of " + self.base + "/redirect", redirected["content"][0]["text"])

        truncated = responses[4]["result"]["content"][0]["text"]
        self.assertIn("Content truncated", truncated)

    def test_raw_and_no_more_content(self):
        responses = _run_mcp(
            FETCH_BIN,
            [
                _call(1, "fetch", {"url": self.base + "/page", "raw": True}),
                _call(2, "fetch", {"url": self.base + "/page", "start_index": 999999}),
                _call(3, "fetch", {"url": "ftp://example.com/"}),
            ],
            "--transport", "stdio",
            "--ignore-robots-txt",
            "--allow-private-ips",
        )
        raw_text = responses[1]["result"]["content"][0]["text"]
        self.assertIn("<html", raw_text)
        self.assertIn("Contents of", raw_text)
        self.assertIn("No more content available", responses[2]["result"]["content"][0]["text"])
        self.assertTrue(responses[3]["result"]["isError"])


class GitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nopass-git-test-")
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-q", "-m", "initial commit")

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        proc = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout

    def test_protocol_lists_all_tools(self):
        responses = _run_mcp(
            GIT_BIN,
            [_discover(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}],
            "--transport", "stdio",
        )
        names = [tool["name"] for tool in responses[2]["result"]["tools"]]
        self.assertEqual(
            set(names),
            {
                "git_status", "git_diff_unstaged", "git_diff_staged", "git_diff",
                "git_diff_summary", "git_commit", "git_add", "git_reset",
                "git_log", "git_create_branch", "git_checkout", "git_merge",
                "git_show", "git_branch", "git_remote",
            },
        )
        self.assertEqual(len(names), 15)

    def test_read_and_write_tools(self):
        (self.repo / "README.md").write_text("hello\nworld\n", encoding="utf-8")
        responses = _run_mcp(
            GIT_BIN,
            [
                _call(1, "git_status", {"repo_path": str(self.repo)}),
                _call(2, "git_diff_unstaged", {"repo_path": str(self.repo)}),
                _call(3, "git_diff_summary", {"repo_path": str(self.repo), "scope": "unstaged"}),
                _call(4, "git_log", {"repo_path": str(self.repo)}),
                _call(5, "git_show", {"repo_path": str(self.repo), "revision": "HEAD"}),
                _call(6, "git_branch", {"repo_path": str(self.repo), "branch_type": "local"}),
                _call(7, "git_remote", {"repo_path": str(self.repo)}),
                _call(8, "git_create_branch", {"repo_path": str(self.repo), "branch_name": "feature"}),
                _call(9, "git_add", {"repo_path": str(self.repo), "files": ["README.md"]}),
                _call(10, "git_commit", {"repo_path": str(self.repo), "message": "second"}),
                _call(11, "git_checkout", {"repo_path": str(self.repo), "branch_name": "feature"}),
                _call(12, "git_checkout", {"repo_path": str(self.repo), "branch_name": "main"}),
                _call(13, "git_merge", {"repo_path": str(self.repo), "source_branch": "feature"}),
                _call(14, "git_show", {"repo_path": str(self.repo), "revision": "HEAD:README.md"}),
            ],
            "--transport", "stdio",
            "--repository", str(self.repo),
        )
        status = responses[1]["result"]["content"][0]["text"]
        self.assertIn("modified:   README.md", status)
        self.assertIn("+world", responses[2]["result"]["content"][0]["text"])
        summary = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertEqual(summary["files"][0]["path"], "README.md")
        self.assertIn("Commit:", responses[4]["result"]["content"][0]["text"])
        self.assertIn("initial commit", responses[5]["result"]["content"][0]["text"])
        self.assertIn("main", responses[6]["result"]["content"][0]["text"])
        self.assertEqual(responses[7]["result"]["content"][0]["text"], "No remotes configured")
        self.assertIn("Created branch 'feature'", responses[8]["result"]["content"][0]["text"])
        self.assertIn("Files staged successfully", responses[9]["result"]["content"][0]["text"])
        self.assertIn("Changes committed successfully", responses[10]["result"]["content"][0]["text"])
        self.assertIn("Switched to branch 'feature'", responses[11]["result"]["content"][0]["text"])
        self.assertIn("Switched to branch 'main'", responses[12]["result"]["content"][0]["text"])
        self.assertIn("Already up to date", responses[13]["result"]["content"][0]["text"])
        self.assertEqual(responses[14]["result"]["content"][0]["text"].strip(), "hello\nworld")

    def test_repository_confinement_and_guards(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        responses = _run_mcp(
            GIT_BIN,
            [
                _call(1, "git_status", {"repo_path": str(outside)}),
                _call(2, "git_diff", {"repo_path": str(self.repo), "target": "--help"}),
                _call(3, "git_add", {"repo_path": str(self.repo), "files": ["../outside"]}),
                _call(4, "git_branch", {"repo_path": str(self.repo), "branch_type": "local"}),
            ],
            "--transport", "stdio",
            "--repository", str(self.repo),
        )
        self.assertTrue(responses[1]["result"]["isError"])
        self.assertIn("outside the allowed repository", responses[1]["result"]["content"][0]["text"])
        self.assertTrue(responses[2]["result"]["isError"])
        self.assertIn("cannot start with '-'", responses[2]["result"]["content"][0]["text"])
        self.assertTrue(responses[3]["result"]["isError"])
        self.assertIn("outside the repository", responses[3]["result"]["content"][0]["text"])
        self.assertFalse(responses[4]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
