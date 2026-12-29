"""Discovery, authorization and token endpoints, against a local identity provider."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from starlette.testclient import TestClient

import plex_mcp_server
from modules import mcp


class Provider(BaseHTTPRequestHandler):
    received = []
    available = True

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        self.reply(200 if self.available else 503, {"authorization_endpoint": base + "/auth", "token_endpoint": base + "/tok",
                                                    "jwks_uri": base + "/jwks"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.received.append((self.path, body, self.headers.get("Authorization"), self.headers.get("X-Other")))
        self.reply(400, {"error": "invalid_grant"})

    def log_message(self, *args):
        pass


class OAuthProxyTests(unittest.TestCase):
    def setUp(self):
        Provider.received.clear()
        Provider.available = True
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.issuer = f"http://127.0.0.1:{self.http.server_port}"
        env = patch.dict("os.environ", {"MCP_OAUTH_ENABLED": "true", "MCP_OAUTH_ISSUER": self.issuer + "/",
                                        "MCP_SERVER_URL": "https://mcp.example.test/", "MCP_OAUTH_AUDIENCE": "client"})
        env.start()
        self.addCleanup(plex_mcp_server.oauth_config.reload)
        self.addCleanup(env.stop)
        plex_mcp_server.oauth_config.reload()
        self.client = TestClient(plex_mcp_server.create_starlette_app(mcp._mcp_server), follow_redirects=False)

    def test_metadata_points_to_this_server(self):
        data = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual((data["authorization_endpoint"], data["token_endpoint"], data["jwks_uri"]), (
            "https://mcp.example.test/authorize", "https://mcp.example.test/token", self.issuer + "/jwks"))
        self.assertEqual(self.client.get("/.well-known/oauth-protected-resource").status_code, 200)

    def test_authorize_redirects_with_its_parameters(self):
        response = self.client.get("/authorize?state=a%26b&client_id=c")
        self.assertEqual((response.status_code, response.headers["location"]),
                         (302, self.issuer + "/auth?state=a%26b&client_id=c"))

    def test_token_request_and_provider_error_are_relayed(self):
        response = self.client.post("/token", content=b"grant_type=x", headers={
            "Content-Type": "application/x-www-form-urlencoded", "Authorization": "Basic abc", "X-Other": "no"})
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_grant"}))
        self.assertEqual(Provider.received, [("/tok", b"grant_type=x", "Basic abc", None)])

    def test_unavailable_provider_is_a_gateway_error(self):
        Provider.available = False
        for method, path in (("GET", "/.well-known/oauth-authorization-server"), ("GET", "/authorize"), ("POST", "/token")):
            self.assertEqual(self.client.request(method, path).status_code, 502)


if __name__ == "__main__":
    unittest.main()
