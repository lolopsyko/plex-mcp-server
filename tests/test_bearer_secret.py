import io
import contextlib
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

import plex_mcp_server
from modules import mcp

SECRET = "0123456789abcdef0123456789abcdef"
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


class BearerSecretTests(unittest.TestCase):
    def setUp(self):
        p = patch.dict("os.environ", {"MCP_BEARER_SECRET": SECRET, "MCP_OAUTH_ENABLED": "false"})
        p.start()
        self.addCleanup(p.stop)
        plex_mcp_server.oauth_config.reload()

    def test_every_endpoint_requires_the_secret(self):
        app = plex_mcp_server.create_streamable_http_app(mcp._mcp_server)
        accept = {"Accept": "application/json, text/event-stream"}
        with TestClient(app, base_url="http://localhost:3001") as client:
            for value in (None, "", SECRET, "Bearer", "Bearer ", "Bearer wrong", f"Bearer {SECRET}x",
                          f"Basic {SECRET}", "Bearer \u00e9".encode("latin-1")):
                headers = {**accept, **({} if value is None else {"Authorization": value})}
                for method, path in (("POST", "/mcp"), ("GET", "/mcp"), ("DELETE", "/mcp"),
                                     ("GET", "/sse"), ("POST", "/messages/")):
                    with self.subTest(value=value, path=path, method=method):
                        self.assertEqual(client.request(method, path, headers=headers).status_code, 401)
            response = client.post("/mcp", json=INITIALIZE, headers={**accept, "Authorization": f"Bearer {SECRET}"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(client.get("/health").json(), {"ok": True})
            self.assertEqual(client.get("/.well-known/oauth-protected-resource").status_code, 404)

    def start(self, **env):
        errors = io.StringIO()
        with patch.dict("os.environ", env), patch("sys.argv", ["plex-mcp-server", "--transport", "streamable-http"]), \
                patch("uvicorn.run") as run, contextlib.redirect_stderr(errors):
            try:
                plex_mcp_server.main()
            except SystemExit:
                pass
        return run.called, errors.getvalue()

    def test_weak_secret_or_oauth_conflict_prevents_startup(self):
        for env in ({"MCP_BEARER_SECRET": "short"}, {"MCP_BEARER_SECRET": "a" * 40}, {"MCP_OAUTH_ENABLED": "true"}):
            with self.subTest(env=env):
                started, errors = self.start(**env)
                self.assertFalse(started)
                self.assertIn("MCP_BEARER_SECRET", errors)
        self.assertTrue(self.start()[0])


if __name__ == "__main__":
    unittest.main()
