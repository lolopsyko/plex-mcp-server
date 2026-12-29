import json
import unittest
from unittest.mock import Mock, patch

import plex_mcp_server  # noqa: F401  Registers every tool.
from modules import collection, mcp, media


async def call(name, arguments):
    content, _ = await mcp.call_tool(name, arguments)
    return json.loads(content[0].text)


def item(title, kind, key=42):
    result = Mock(ratingKey=key, type=kind, year=1979, media=[], librarySectionTitle="Library")
    result.title = title
    return result


class CollectionDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def delete_by_id(self, target):
        with patch.object(collection, "connect_to_plex") as connect:
            connect.return_value.fetchItem.return_value = target
            return await call("collection_delete", {"collection_id": 42})

    async def test_refuses_ids_that_are_not_collections(self):
        for kind in ("movie", "show", "season", "episode", "artist", "album", "track", "playlist"):
            with self.subTest(kind=kind):
                target = item("Example", kind)
                result = await self.delete_by_id(target)
                self.assertEqual(result["status"], "error")
                self.assertIn("not a collection", result["message"])
                target.delete.assert_not_called()

    async def test_deletes_a_collection(self):
        target = item("Example", "collection")
        self.assertTrue((await self.delete_by_id(target))["deleted"])
        target.delete.assert_called_once_with()


class MediaDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def delete_by_title(self, title, results):
        with patch.object(media, "connect_to_plex") as connect:
            connect.return_value.search.return_value = results
            return await call("media_delete", {"media_title": title})

    async def test_single_inexact_result_is_not_deleted(self):
        target = item("Aliens", "movie")
        result = await self.delete_by_title("Alien", [target])
        self.assertEqual(result["status"], "error")
        self.assertEqual([m["id"] for m in result["matches"]], [42])
        target.delete.assert_not_called()

    async def test_single_exact_result_ignores_case(self):
        target = item("Alien", "movie")
        self.assertTrue((await self.delete_by_title(" alien ", [target]))["deleted"])
        target.delete.assert_called_once_with()

    async def test_multiple_results_are_not_deleted(self):
        targets = [item("Alien", "movie", 1), item("Aliens", "movie", 2)]
        await self.delete_by_title("Alien", targets)
        for target in targets:
            target.delete.assert_not_called()


class AnnotationTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_tool_is_annotated(self):
        for tool in await mcp.list_tools():
            with self.subTest(tool=tool.name):
                self.assertIsNotNone(tool.annotations)
                self.assertIsNotNone(tool.annotations.readOnlyHint)
                if not tool.annotations.readOnlyHint:
                    self.assertIsNotNone(tool.annotations.destructiveHint)

    async def test_deletions_are_destructive(self):
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        for name in ("media_delete", "collection_delete", "playlist_delete", "server_empty_trash",
                     "collection_remove_from", "playlist_remove_from", "watchlist_remove"):
            with self.subTest(tool=name):
                self.assertFalse(tools[name].annotations.readOnlyHint)
                self.assertTrue(tools[name].annotations.destructiveHint)


if __name__ == "__main__":
    unittest.main()
