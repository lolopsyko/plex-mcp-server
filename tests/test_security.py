import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests
from starlette.testclient import TestClient

import plex_mcp_server as server
from modules import auth, collection, mcp, media, playlist, safety, user
from modules import server as server_tools

TOKEN = "secretsecretsecret12"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


async def call(name, arguments):
    content, _ = await mcp.call_tool(name, arguments)
    return content[0].text


def resolves_to(address):
    return patch.object(safety.socket, "getaddrinfo", return_value=[(0, 0, 0, "", (address, 443))])


class TokenLeakTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_errors_do_not_reveal_the_token(self):
        def fail(url, headers, **kwargs):
            self.assertEqual(headers["X-Plex-Token"], TOKEN)
            raise requests.ConnectionError(f"failed: {url}")
        with patch.dict(os.environ, {"PLEX_URL": "http://plex.test", "PLEX_TOKEN": TOKEN}), \
                patch("requests.get", side_effect=fail):
            self.assertNotIn(TOKEN, await call("media_search", {"query": "x"}))

    async def test_artwork_url_and_errors_do_not_reveal_the_token(self):
        item = Mock(thumbUrl=f"http://plex.test/thumb/1?w=2&X-Plex-Token={TOKEN}")
        item.title = "Example"
        item.posters.return_value = []
        with patch.object(media, "connect_to_plex") as connect:
            plex = connect.return_value
            plex._token = TOKEN
            plex.fetchItem.return_value = item
            result = json.loads(await call("media_get_artwork", {"media_id": 1, "output_format": "url"}))
            self.assertEqual(result["poster"]["url"], "http://plex.test/thumb/1?w=2")
            plex._session.get.side_effect = lambda url, **kw: (_ for _ in ()).throw(requests.ConnectionError(url))
            self.assertNotIn(TOKEN, await call("media_get_artwork", {"media_id": 1}))

    async def test_user_info_has_no_token(self):
        account = Mock(username="owner", email="e", title="t", uuid="u", authenticationToken=TOKEN,
                       subscriptionActive=False, joinedAt="now")
        with patch.object(user, "connect_to_plex") as connect:
            connect.return_value.myPlexAccount.return_value = account
            result = json.loads(await call("user_get_info", {}))
        self.assertEqual(result["role"], "Owner")
        self.assertNotIn("authToken", result)

    def test_redact(self):
        text = safety.redact(f"GET /a?X-Plex-Token=other123&b=1 {TOKEN}", TOKEN)
        self.assertEqual(text, "GET /a?X-Plex-Token=[redacted]&b=1 [redacted]")


class ButlerTests(unittest.IsolatedAsyncioTestCase):
    async def run_task(self, name):
        with patch.object(server_tools, "connect_to_plex") as connect:
            plex = connect.return_value
            plex._baseurl = "https://plex.test"
            plex.butlerTasks.return_value = [SimpleNamespace(name="BackupDatabase")]
            plex._session.post.return_value = Mock(status_code=202, text="")
            return json.loads(await call("server_run_butler_task", {"task_name": name})), plex._session.post

    async def test_only_listed_tasks_reach_plex(self):
        result, post = await self.run_task("../library/sections/1/refresh")
        self.assertEqual(result["status"], "error")
        post.assert_not_called()

    async def test_valid_task_keeps_tls_verification(self):
        result, post = await self.run_task("BackupDatabase")
        self.assertEqual(result["status"], "success")
        self.assertEqual(post.call_args.args, ("https://plex.test/butler/BackupDatabase",))
        self.assertNotIn("verify", post.call_args.kwargs)


class FileAndUrlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outside = Path(tmp.name).resolve()
        self.root = self.outside / "root"
        self.root.mkdir()
        for folder in (self.root, self.outside):
            (folder / "ok.png").write_bytes(PNG)
        (self.root / "secret.png").write_text("password")
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MCP_FILES_DIR", None)
        os.environ.pop("MCP_ALLOW_PRIVATE_IMAGE_URLS", None)

    def test_http_has_no_file_access_by_default(self):
        with patch.object(safety, "remote", True), self.assertRaisesRegex(ValueError, "disabled over HTTP"):
            safety.image_file(str(self.root / "ok.png"))

    def test_stdio_reads_images_only(self):
        with patch.object(safety, "remote", False):
            self.assertEqual(safety.image_file(str(self.root / "ok.png")), str(self.root / "ok.png"))
            with self.assertRaisesRegex(ValueError, "not a PNG"):
                safety.image_file(str(self.root / "secret.png"))

    def test_files_dir_confines_paths_and_links(self):
        os.environ["MCP_FILES_DIR"] = str(self.root)
        (self.root / "link.png").symlink_to(self.outside / "ok.png")
        self.assertEqual(safety.image_file("ok.png"), str(self.root / "ok.png"))
        for path in ("../ok.png", str(self.outside / "ok.png"), "link.png"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "outside"):
                safety.image_file(path)
        self.assertEqual(Path(safety.output_file("./", "../../a/b_poster")).parent, self.root)

    def test_image_urls(self):
        for url in ("file:///etc/passwd", "ftp://host/a", "/library/x", "http://"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                safety.image_url(url)
        for address in ("127.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "::ffff:10.0.0.1", "fe80::1%en0"):
            with self.subTest(address=address), resolves_to(address):
                with self.assertRaisesRegex(ValueError, "private"):
                    safety.image_url("https://images.test/a.png")
                with patch.dict(os.environ, {"MCP_ALLOW_PRIVATE_IMAGE_URLS": "true"}):
                    safety.image_url("https://images.test/a.png")
        with resolves_to("8.8.8.8"):
            safety.image_url("https://images.test/a.png")

    async def test_tools_enforce_the_limits_before_uploading(self):
        target = Mock(ratingKey=1, type="collection", labels=[])
        target.title = "Example"
        cases = [
            (media, "media_set_artwork", {"media_title": "Example"}, "filepath", "url"),
            (playlist, "playlist_upload_poster", {"playlist_id": 1}, "poster_filepath", "poster_url"),
            (collection, "collection_edit", {"collection_id": 1, "new_title": "New"}, "poster_path", "poster_url"),
            (collection, "collection_edit", {"collection_id": 1, "new_title": "New"}, "background_path", "background_url"),
        ]
        for module, tool, base, path_arg, url_arg in cases:
            for argument, value in ((path_arg, str(self.root / "ok.png")), (url_arg, "http://10.0.0.1/a.png")):
                with self.subTest(tool=tool, argument=argument), patch.object(safety, "remote", True), \
                        patch.object(module, "connect_to_plex") as connect:
                    plex = connect.return_value
                    plex.fetchItem.return_value = target
                    plex.search.return_value = plex.playlists.return_value = [target]
                    text = await call(tool, {**base, argument: value})
                    self.assertRegex(text, "disabled over HTTP|private address")
                    target.uploadPoster.assert_not_called()
                    target.uploadArt.assert_not_called()
                    target.edit.assert_not_called()


class ScopeTests(unittest.TestCase):
    """Exercise real HTTP requests, so the claims checked are those of each caller."""

    CLAIMS = {
        "reader": {"sub": "reader", "aud": "client", "iss": "i", "scope": "openid"},
        "writer": {"sub": "writer", "aud": "client", "iss": "i", "scope": "openid plex:write"},
        "admin": {"sub": "admin", "aud": "client", "iss": "i", "scp": ["plex:write", "plex:delete"]},
    }

    def setUp(self):
        self.config = SimpleNamespace(enabled=True, server_url="http://localhost", issuer="i",
                                      resource_server_url="http://localhost",
                                      write_scope="plex:write", destructive_scope="plex:delete")
        for target in (patch.object(server, "oauth_config", self.config),
                       patch.object(auth, "oauth_config", self.config),
                       patch.object(server, "validate_token", AsyncMock(side_effect=self.CLAIMS.__getitem__)),
                       contextlib.redirect_stdout(io.StringIO())):
            target.__enter__()
            self.addCleanup(target.__exit__, None, None, None)
        self.http = TestClient(server.create_streamable_http_app(mcp._mcp_server), base_url="http://localhost")
        self.http.__enter__()
        self.addCleanup(self.http.__exit__, None, None, None)

    def post(self, who, method, params, session=None, id=1):
        headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {who}"}
        if session:
            headers.update({"Mcp-Session-Id": session, "MCP-Protocol-Version": "2025-03-26"})
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        return self.http.post("/mcp", headers=headers, json={**body, "id": id} if id else body)

    def open(self, who):
        response = self.post(who, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                                  "clientInfo": {"name": "t", "version": "1"}})
        session = response.headers["mcp-session-id"]
        self.post(who, "notifications/initialized", {}, session, id=None)
        return session

    def denied(self, who, tool, arguments, module):
        with patch.object(module, "connect_to_plex", side_effect=RuntimeError("reached Plex")):
            response = self.post(who, "tools/call", {"name": tool, "arguments": arguments}, self.open(who))
        self.assertEqual(response.status_code, 200)
        self.assertTrue("requires the OAuth scope" in response.text or "reached Plex" in response.text)
        return "requires the OAuth scope" in response.text

    def test_levels(self):
        read = ("collection_list", {}, collection)
        write = ("collection_create", {"collection_title": "a", "library_name": "b", "item_ids": [1]}, collection)
        delete = ("media_delete", {"media_id": 1}, media)
        for who, expected in (("reader", [False, True, True]), ("writer", [False, False, True]),
                              ("admin", [False, False, False])):
            with self.subTest(who=who):
                self.assertEqual([self.denied(who, *tool) for tool in (read, write, delete)], expected)

    def test_without_scopes_every_valid_token_is_allowed(self):
        self.config.write_scope = self.config.destructive_scope = ""
        self.assertFalse(self.denied("reader", "media_delete", {"media_id": 1}, media))

    def test_session_belongs_to_the_user_who_opened_it(self):
        session = self.open("reader")
        self.assertEqual(self.post("reader", "tools/list", {}, session).status_code, 200)
        self.assertEqual(self.post("admin", "tools/list", {}, session).status_code, 404)

    def test_metadata_advertises_scopes(self):
        metadata = self.http.get("/.well-known/oauth-protected-resource").json()
        self.assertEqual(metadata["scopes_supported"], ["plex:delete", "plex:write"])


class StartupTests(unittest.TestCase):
    def start(self, env, *flags):
        self.addCleanup(server.oauth_config.reload)
        errors = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["plex-mcp-server", *flags]), \
                patch.object(server.uvicorn, "run") as run, patch.object(server.mcp, "run"), \
                patch.object(safety, "remote", True), contextlib.redirect_stderr(errors):
            try:
                server.main()
            except SystemExit:
                return None, errors.getvalue()
            return run.call_args, errors.getvalue()

    def test_listens_on_loopback_by_default_and_warns_otherwise(self):
        run, errors = self.start({})
        self.assertEqual(run.kwargs["host"], "127.0.0.1")
        self.assertNotIn("without OAuth", errors)
        run, errors = self.start({}, "--host", "0.0.0.0")
        self.assertEqual(run.kwargs["host"], "0.0.0.0")
        self.assertIn("without OAuth", errors)

    def test_oauth_flag_is_never_silently_ignored(self):
        complete = {"MCP_OAUTH_ISSUER": "https://i", "MCP_SERVER_URL": "https://s", "MCP_OAUTH_AUDIENCE": "a"}
        for value in ("1", "yes", "True", "on"):
            with self.subTest(value=value):
                self.assertIsNotNone(self.start({"MCP_OAUTH_ENABLED": value, **complete})[0])
                run, errors = self.start({"MCP_OAUTH_ENABLED": value})
                self.assertIsNone(run)
                self.assertIn("MCP_OAUTH_AUDIENCE", errors)
        run, errors = self.start({"MCP_OAUTH_ENABLED": "ture", **complete})
        self.assertIsNone(run)
        self.assertIn("must be true or false", errors)


if __name__ == "__main__":
    unittest.main()
