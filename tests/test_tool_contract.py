"""Rules every tool must follow, checked on all registered tools."""

import json
import re
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from mcp.server.fastmcp.exceptions import ToolError
from plexapi.exceptions import NotFound, Unauthorized

import plex_mcp_server  # noqa: F401  Registers every tool.
import modules
from modules import (client, collection, library, media, mcp, playlist, server, sessions,
                     user, watchlist)

MODULES = (client, collection, library, media, playlist, server, sessions, user, watchlist)
# Arguments that get past validation; the rest are derived from each tool's schema.
ARGUMENTS = {
    "client_control_playback": {"action": "play"}, "client_navigate": {"action": "select"},
    "client_set_streams": {"audio_stream_id": "1"},
    "collection_create": {"item_ids": [1]}, "collection_add_to": {"item_ids": [1]},
    "collection_remove_from": {"item_titles": ["x"]}, "library_get_contents": {"library_name": "x"},
    "media_set_artwork": {"url": "http://8.8.8.8/a.png"},
}
SAMPLES = {"string": "x", "integer": 1, "boolean": True, "array": ["x"], "number": 1.0, "object": {}}


class ToolContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_plex_is_never_contacted_from_the_event_loop(self):
        event_loop_thread = threading.get_ident()
        for tool in await mcp.list_tools():
            # These contact Plex in their own way; see their dedicated tests.
            if tool.name.startswith("watchlist_") or tool.name == "media_search":
                continue
            schema = tool.inputSchema
            arguments = {name: SAMPLES[schema["properties"][name].get("type", "string")]
                         for name in schema.get("required", [])}
            arguments.update(ARGUMENTS.get(tool.name, {}))
            threads = []

            def connect():
                threads.append(threading.get_ident())
                raise RuntimeError("Plex is down")
            with self.subTest(tool=tool.name):
                patches = [patch.object(module, "connect_to_plex", connect) for module in MODULES]
                for p in patches:
                    p.start()
                try:
                    content, _ = await mcp.call_tool(tool.name, arguments)
                finally:
                    for p in patches:
                        p.stop()
                self.assertTrue(threads, content[0].text)
                self.assertNotIn(event_loop_thread, threads)
                self.assertEqual(json.loads(content[0].text)["status"], "error")

    async def test_plex_objects_are_never_read_from_the_event_loop(self):
        event_loop_thread = threading.get_ident()
        reads = []

        class Spy(MagicMock):
            def __getattr__(self, name):
                # Already loaded, so reading them needs no request.
                if (threading.get_ident() == event_loop_thread and not name.startswith("_")
                        and name != "startAlertListener"):
                    reads.append(name)
                return super().__getattr__(name)

        for tool, arguments in (
            ("media_get_details", {"media_id": 1}), ("user_get_continue_watching", {}),
            ("media_set_watched_status", {"media_id": 1, "watched": True}),
            ("playlist_get_smart_filter_options", {"library_name": "x"}), ("sessions_get_active", {}),
        ):
            with self.subTest(tool=tool):
                plex = Spy()
                plex.continueWatching.return_value = [Spy(type="movie", viewOffset=1, duration=2)]
                patches = [patch.object(module, "connect_to_plex", return_value=plex) for module in MODULES]
                for p in patches:
                    p.start()
                reads.clear()
                try:
                    await mcp.call_tool(tool, arguments)
                finally:
                    seen = list(reads)
                    for p in patches:
                        p.stop()
                self.assertEqual(seen, [])

    async def test_media_search_runs_in_a_thread(self):
        threads = []

        def get(*args, **kwargs):
            threads.append(threading.get_ident())
            raise RuntimeError("Plex is down")
        with patch.dict("os.environ", {"PLEX_URL": "http://plex.test", "PLEX_TOKEN": "t"}), \
                patch("requests.get", get):
            await mcp.call_tool("media_search", {"query": "x"})
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())

    async def test_readme_lists_the_real_parameters(self):
        readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
        rows = dict(re.findall(r"^\| `(\w+)` *\|[^|\n]*\|([^|\n]*)\|$", readme, re.M))
        for tool in await mcp.list_tools():
            with self.subTest(tool=tool.name):
                self.assertIn(f"`{tool.name}`", readme)
                if tool.name in rows:
                    documented = {re.match(r"\w+", name)[0] for name in re.findall(r"`([^`]+)`", rows[tool.name])}
                    self.assertEqual(documented, set(tool.inputSchema["properties"]))


class UnknownArgumentTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_tool_refuses_unknown_arguments(self):
        with patch.object(modules, "PlexServer") as connect:
            for tool in await mcp.list_tools():
                with self.subTest(tool=tool.name):
                    self.assertIs(tool.inputSchema["additionalProperties"], False)
                    with self.assertRaisesRegex(ToolError, "Unknown argument: not_a_parameter"):
                        await mcp.call_tool(tool.name, {"not_a_parameter": 1})
        connect.assert_not_called()

    async def test_trash_is_not_emptied_everywhere_by_mistake(self):
        plex = Mock()
        plex.library.section.side_effect = NotFound("no such library")
        plex.library.sections.return_value = []
        with patch.object(server, "connect_to_plex", return_value=plex):
            with self.assertRaisesRegex(ToolError, "Valid arguments: library_name"):
                await mcp.call_tool("server_empty_trash", {"library": "Films"})
            content, _ = await mcp.call_tool("server_empty_trash", {"library_name": ""})
        self.assertEqual(json.loads(content[0].text)["status"], "error")
        plex.library.emptyTrash.assert_not_called()


class ReadOnlyTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_reading_tools_are_listed_and_allowed(self):
        everything = await mcp.list_tools()
        with patch.dict("os.environ", {"MCP_READ_ONLY": "true"}), patch.object(modules, "PlexServer") as connect:
            listed = {tool.name for tool in await mcp.list_tools()}
            self.assertEqual(listed, {t.name for t in everything if t.annotations.readOnlyHint})
            self.assertIn("library_list", listed)
            for tool in everything:
                if tool.name not in listed:
                    with self.subTest(tool=tool.name), self.assertRaisesRegex(ToolError, "read-only"):
                        await mcp.call_tool(tool.name, {})
            connect.assert_not_called()
        self.assertGreater(len(everything), len(listed))

    async def test_unclear_setting_refuses_rather_than_allows(self):
        with patch.dict("os.environ", {"MCP_READ_ONLY": "maybe"}):
            with self.assertRaisesRegex(ValueError, "MCP_READ_ONLY"):
                await mcp.call_tool("server_empty_trash", {})


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_plex", None), ("last_check_time", 0), ("_last_failure", None),
                            ("plex_url", "http://plex.test"), ("plex_token", "t")):
            p = patch.object(modules, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(modules.time, "sleep")
        self.sleep = p.start()
        self.addCleanup(p.stop)

    def plex(self, libraries):
        """A server caching its library like PlexAPI: stored on the instance at first use."""
        from functools import cached_property

        class Plex:
            @cached_property
            def library(self):
                result = libraries.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result
        return Plex()

    def test_library_list_is_refreshed_after_the_interval(self):
        plex = self.plex(["old", "new"])
        with patch.object(modules, "PlexServer", return_value=plex) as connect:
            self.assertEqual(modules.connect_to_plex().library, "old")
            self.assertEqual(modules.connect_to_plex().library, "old")
            modules.last_check_time -= modules.CHECK_INTERVAL
            self.assertEqual(modules.connect_to_plex().library, "new")
        connect.assert_called_once()

    def test_lost_connection_is_replaced(self):
        broken, fresh = self.plex([OSError("gone")]), self.plex(["fresh"])
        with patch.object(modules, "PlexServer", side_effect=[broken, OSError("restarting"), fresh]):
            modules.connect_to_plex()
            modules.last_check_time -= modules.CHECK_INTERVAL
            self.assertIs(modules.connect_to_plex(), fresh)

    def test_missing_settings_fail_without_retrying(self):
        modules.plex_token = ""
        with self.assertRaisesRegex(ValueError, "required"):
            modules.connect_to_plex()
        self.sleep.assert_not_called()

    def test_an_outage_is_attempted_once_for_all_callers(self):
        errors = []

        def call():
            try:
                modules.connect_to_plex()
            except ValueError as error:
                errors.append(str(error))
        with patch.object(modules, "PlexServer", side_effect=OSError("down")) as connect:
            threads = [threading.Thread(target=call) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual((connect.call_count, len(errors), len(set(errors))), (3, 6, 1))
            modules._last_failure = (modules._last_failure[0] - modules.RETRY_INTERVAL, "")
            connect.side_effect = None
            self.assertIs(modules.connect_to_plex(), connect.return_value)
        self.assertIsNone(modules._last_failure)

    def test_rejected_token_or_silent_host_is_not_retried(self):
        for error, timeout in ((Unauthorized("bad token"), 30), (OSError("timed out"), 0)):
            modules._last_failure = None
            with self.subTest(error=error), patch.object(modules, "CONNECTION_TIMEOUT", timeout), \
                    patch.object(modules, "PlexServer", side_effect=error) as connect:
                with self.assertRaisesRegex(ValueError, "after 1 attempt"):
                    modules.connect_to_plex()
                connect.assert_called_once()

    def test_threads_share_one_connection(self):
        with patch.object(modules, "PlexServer", side_effect=lambda *a, **k: Mock()) as connect:
            threads = [threading.Thread(target=modules.connect_to_plex) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        connect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
