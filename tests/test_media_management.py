"""Collections, playlists, clients and server maintenance."""

import json
import unittest
from xml.etree import ElementTree
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from plexapi.collection import Collection
from plexapi.exceptions import NotFound
from plexapi.library import MovieSection

import plex_mcp_server  # noqa: F401  Registers every tool.
from modules import client, collection, mcp, media, playlist, server


def item(key, title, kind="movie", **attributes):
    return SimpleNamespace(ratingKey=key, title=title, type=kind, **attributes)


def container(key, title, kind, items):
    result = Mock(ratingKey=key, type=kind, childCount=len(items), leafCount=len(items),
                  playlistType="video", librarySectionTitle="Movies", smart=False, summary="")
    result.title = title
    result.items.return_value = items
    return result


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old, self.new = item(1, "Dune", year=1984), item(2, "Dune", year=2021)
        self.alien, self.aliens = item(3, "Alien"), item(4, "Aliens")
        self.items = {i.ratingKey: i for i in (self.old, self.new, self.alien, self.aliens)}
        self.section = Mock(type="movie")
        self.section.title = "Movies"
        self.section.search.side_effect = lambda title: [
            i for i in self.items.values() if title.lower() in i.title.lower()]
        self.plex = Mock()
        self.plex.library.sections.return_value = [self.section]
        self.plex.library.section.side_effect = self.find_section
        self.plex.fetchItem.side_effect = self.fetch
        for module in (client, collection, media, playlist, server):
            p = patch.object(module, "connect_to_plex", return_value=self.plex)
            p.start()
            self.addCleanup(p.stop)

    def find_section(self, name):
        if name.lower() != "movies":
            raise NotFound(name)
        return self.section

    def fetch(self, key):
        if key not in self.items:
            raise NotFound(key)
        return self.items[key]

    async def call(self, tool, **arguments):
        content, _ = await mcp.call_tool(tool, arguments)
        return json.loads(content[0].text)


class CollectionTests(Base):
    def setUp(self):
        super().setUp()
        self.target = container(10, "Sci-Fi", "collection", [self.alien])
        self.target.section.return_value = self.section
        self.items[10] = self.target
        self.section.collections.return_value = [self.target]

    async def test_list(self):
        for arguments in ({}, {"library_name": "movies"}):
            result = await self.call("collection_list", **arguments)
            rows = result if arguments else result["Movies"]["collections"]
            self.assertEqual([(row["ID"], row["items"]) for row in rows], [(10, 1)])

    async def test_create(self):
        self.section.createCollection.return_value = container(11, "New", "collection", [])
        result = await self.call("collection_create", collection_title="New", library_name="Movies",
                                 item_ids=[1, 99], item_titles=["alien", "Dune"])
        self.section.createCollection.assert_called_once_with(title="New", items=[self.old, self.alien])
        self.assertEqual(result["items_not_found"], ["99", "Dune"])
        self.assertEqual([m["id"] for m in result["possible_matches"]], [1, 2])

    async def test_create_refuses_an_existing_name(self):
        result = await self.call("collection_create", collection_title="sci-fi", library_name="Movies", item_ids=[1])
        self.assertIn("already exists", result["message"])
        self.section.createCollection.assert_not_called()

    async def test_add_skips_items_already_present(self):
        result = await self.call("collection_add_to", collection_id=10, item_titles=["Alien", "Aliens"])
        self.target.addItems.assert_called_once_with([self.aliens])
        self.assertEqual((result["items_added"], result["items_already_in_collection"], result["total_items"]),
                         (["Aliens"], ["Alien"], 2))

    async def test_remove(self):
        result = await self.call("collection_remove_from", collection_title="Sci-Fi", library_name="Movies",
                                 item_titles=["alien", "Missing"])
        self.target.removeItems.assert_called_once_with([self.alien])
        self.assertEqual((result["items_not_found"], result["remaining_items"]), (["Missing"], 0))

    async def test_edit_uses_the_field_names_plex_expects(self):
        sent = []
        server_mock = Mock()
        server_mock.query.side_effect = lambda path, **kwargs: sent.append(path)
        real = Collection(server_mock, ElementTree.fromstring(
            '<Directory type="collection" subtype="movie" ratingKey="10" title="Old" librarySectionID="1"/>'))
        real._autoReload = False
        section = MovieSection(server_mock, ElementTree.fromstring('<Directory key="1" type="movie" title="Movies"/>'))
        self.items[10] = real
        with patch.object(Collection, "section", return_value=section):
            result = await self.call("collection_edit", collection_id=10, new_title="New", new_summary="Text",
                                     new_sort_title="Sort", new_content_rating="PG")
        self.assertTrue(result["updated"], result)
        self.assertEqual(len(sent), 1)
        values = parse_qs(urlsplit(sent[0]).query)
        self.assertEqual({k: v[0] for k, v in values.items() if k.endswith(".value")}, {
            "title.value": "New", "titleSort.value": "Sort", "summary.value": "Text", "contentRating.value": "PG"})

    async def test_delete_by_title(self):
        self.assertTrue((await self.call("collection_delete", collection_title="sci-fi",
                                         library_name="Movies"))["deleted"])
        self.target.delete.assert_called_once_with()

    async def test_ambiguous_or_unknown_targets_change_nothing(self):
        twin = container(12, "Sci-Fi", "collection", [])
        self.section.collections.return_value = [self.target, twin]
        for arguments, status in (
            ({"collection_title": "Sci-Fi", "library_name": "Movies"}, "multiple_matches"),
            ({"collection_title": "Other", "library_name": "Movies"}, "error"),
            ({"collection_title": "Sci-Fi", "library_name": "Nope"}, "error"),
            ({"collection_title": "Sci-Fi"}, "error"), ({"collection_id": 3}, "error"),
            ({"collection_id": 99}, "error"), ({}, "error"),
        ):
            for tool, extra in (("collection_delete", {}), ("collection_edit", {"new_title": "x"}),
                                ("collection_add_to", {"item_ids": [1]}),
                                ("collection_remove_from", {"item_titles": ["Alien"]})):
                with self.subTest(tool=tool, arguments=arguments):
                    self.assertEqual((await self.call(tool, **arguments, **extra))["status"], status)
        for target in (self.target, twin):
            for method in (target.delete, target.edit, target.addItems, target.removeItems):
                method.assert_not_called()


class PlaylistTests(Base):
    def setUp(self):
        super().setUp()
        self.target = container(20, "Evening", "playlist", [self.alien])
        self.plex.playlists.return_value = [self.target]

    async def test_create_resolves_every_item_or_nothing(self):
        result = await self.call("playlist_create", playlist_title="New", item_titles=["Alien", "Dune"])
        self.assertEqual([m["id"] for m in result["possible_matches"]], [1, 2])
        self.plex.createPlaylist.assert_not_called()
        self.plex.createPlaylist.return_value = SimpleNamespace(title="New", key="/playlists/1", ratingKey=1)
        result = await self.call("playlist_create", playlist_title="New", item_titles=["Alien"], item_ids=[2])
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.plex.createPlaylist.call_args.kwargs["items"], [self.new, self.alien])

    async def test_add_and_remove(self):
        result = await self.call("playlist_add_to", playlist_title="evening", item_ids=[1, 2, 99])
        self.target.addItems.assert_called_once_with([self.old, self.new])
        self.assertEqual(result["items_not_found"], ["99"])
        await self.call("playlist_remove_from", playlist_id=20, item_titles=["alien"])
        self.target.removeItems.assert_called_once_with([self.alien])

    async def test_edit(self):
        await self.call("playlist_edit", playlist_id=20, new_title="Night", new_summary="s")
        self.assertEqual([c.kwargs for c in self.target.edit.call_args_list], [{"title": "Night"}, {"summary": "s"}])

    async def test_same_name_needs_an_id(self):
        twin = container(21, "Evening", "playlist", [])
        self.plex.playlists.return_value = [self.target, twin]
        for tool in ("playlist_delete", "playlist_get_contents", "playlist_edit_smart_filters"):
            with self.subTest(tool=tool):
                result = await self.call(tool, playlist_title="Evening")
                self.assertEqual([m["id"] for m in result["matches"]], [20, 21])
        self.target.delete.assert_not_called()
        await self.call("playlist_delete", playlist_id=21)
        twin.delete.assert_called_once_with()


class RemovalTests(Base):
    async def test_same_title_needs_an_id(self):
        for tool, kind, argument in (("collection_remove_from", "collection", "collection_id"),
                                     ("playlist_remove_from", "playlist", "playlist_id")):
            with self.subTest(tool=tool):
                # The same item twice is not ambiguous; two films with one title are.
                target = container(30, "Mix", kind, [self.old, self.new, self.alien, self.alien])
                self.items[30] = target
                self.plex.playlists.return_value = [target]
                result = await self.call(tool, **{argument: 30}, item_titles=["Alien", "Dune"])
                self.assertEqual(result["status"], "multiple_matches")
                self.assertEqual([m["id"] for m in result["matches"]], [1, 2])
                target.removeItems.assert_not_called()
                result = await self.call(tool, **{argument: 30}, item_ids=[2, 99], item_titles=["alien"])
                target.removeItems.assert_called_once_with([self.new, self.alien])
                self.assertEqual(result["items_not_found"], ["99"])


class MediaDeleteTests(Base):
    async def test_delete_by_id_reports_files(self):
        version = SimpleNamespace(parts=[SimpleNamespace(file="/media/a.mkv")])
        target = Mock(ratingKey=5, type="movie", media=[version])
        target.title = "Example"
        self.items[5] = target
        result = await self.call("media_delete", media_id=5)
        self.assertEqual(result["files_on_disk"], ["/media/a.mkv"])
        target.delete.assert_called_once_with()

    async def test_containers_need_confirmation_and_list_their_files(self):
        for kind, children in (("show", "episodes"), ("season", "episodes"), ("artist", "tracks"), ("album", "tracks")):
            with self.subTest(kind=kind):
                members = [SimpleNamespace(media=[SimpleNamespace(parts=[SimpleNamespace(file=f"/media/{n}")])])
                           for n in range(30)]
                target = Mock(spec=["ratingKey", "type", "title", "delete", children], ratingKey=5, type=kind)
                target.title = "Example"
                getattr(target, children).return_value = members
                self.items[5] = target
                result = await self.call("media_delete", media_id=5)
                self.assertEqual(result["status"], "confirmation_required")
                self.assertEqual((result[f"{children}_count"], result["files_count"], len(result["files_preview"])),
                                 (30, 30, 20))
                target.delete.assert_not_called()
                result = await self.call("media_delete", media_id=5, confirm=True)
                self.assertTrue(result["deleted"])
                self.assertEqual(len(result["files_on_disk"]), 30)
                target.delete.assert_called_once_with()

    async def test_nothing_is_deleted_when_contents_cannot_be_listed(self):
        target = Mock(ratingKey=5, type="show")
        target.title = "Example"
        target.episodes.side_effect = RuntimeError("timeout")
        self.items[5] = target
        self.assertEqual((await self.call("media_delete", media_id=5, confirm=True))["status"], "error")
        target.delete.assert_not_called()

    async def test_plex_refusal_is_an_error(self):
        target = Mock(ratingKey=5, type="movie", media=[])
        target.title = "Example"
        target.delete.side_effect = RuntimeError("deletion disabled")
        self.items[5] = target
        self.assertIn("deletion disabled", (await self.call("media_delete", media_id=5))["message"])

    async def test_containers_have_their_own_tools(self):
        for kind in ("collection", "playlist"):
            self.items[5] = container(5, "Example", kind, [])
            self.assertEqual((await self.call("media_delete", media_id=5))["status"], "error")
            self.items[5].delete.assert_not_called()

    async def test_edits_need_an_exact_title(self):
        target = Mock(ratingKey=4, type="movie", year=1986, librarySectionTitle="Movies")
        target.title = "Aliens"
        self.plex.search.return_value = [target]
        result = await self.call("media_edit_metadata", media_title="Alien", new_title="x")
        self.assertEqual(result["matches"][0]["id"], 4)
        target.editTitle.assert_not_called()


class ClientTests(Base):
    def setUp(self):
        super().setUp()
        self.player = Mock(machineIdentifier="tv", timeline=None, protocolCapabilities=["navigation"])
        self.session = Mock(viewOffset=30, duration=120, type="movie")
        self.session.title = "Alien"
        self.session.player = SimpleNamespace(machineIdentifier="tv", state="paused", title="TV")
        self.plex.sessions.return_value = [self.session]
        self.found = patch.object(client, "_find_client", return_value=(self.player, None, "TV"))
        self.found.start()
        self.addCleanup(self.found.stop)

    async def test_start_playback(self):
        await self.call("client_start_playback", rating_key=3, client_name="TV", offset=5)
        self.player.playMedia.assert_called_once_with(self.alien, offset=5)

    async def test_timeline_falls_back_to_the_session(self):
        for timeline, found in ((None, (self.player, None, "TV")), (None, (None, self.session, "TV"))):
            client._find_client.return_value = found
            result = await self.call("client_get_timelines", client_name="TV")
            self.assertEqual((result["source"], result["timeline"]["progress"]), ("session", 25.0))

    async def test_navigation_and_streams(self):
        for action, method in (("moveUp", "moveUp"), ("back", "goBack"), ("home", "goToHome")):
            await self.call("client_navigate", client_name="TV", action=action)
            getattr(self.player, method).assert_called_once_with()
        await self.call("client_set_streams", client_name="TV", subtitle_stream_id="0")
        self.player.setSubtitleStream.assert_called_once_with("0")
        self.plex.sessions.return_value = []
        result = await self.call("client_set_streams", client_name="TV", audio_stream_id="1")
        self.assertIn("not currently playing", result["message"])

    async def test_volume_limits(self):
        for level in (-1, 101):
            self.assertEqual((await self.call("client_control_playback", client_name="TV", action="setVolume",
                                              parameter=level))["status"], "error")
        self.player.setVolume.assert_not_called()


class MaintenanceTests(Base):
    async def test_trash_is_limited_to_the_named_library(self):
        await self.call("server_empty_trash", library_name="movies")
        self.section.emptyTrash.assert_called_once_with()
        self.assertEqual((await self.call("server_empty_trash", library_name="Nope"))["status"], "error")
        self.plex.library.emptyTrash.assert_not_called()
        await self.call("server_empty_trash")
        self.plex.library.emptyTrash.assert_called_once_with()

    async def test_maintenance(self):
        await self.call("server_optimize_database")
        self.plex.library.optimize.assert_called_once_with()
        await self.call("server_clean_bundles")
        self.plex.library.cleanBundles.assert_called_once_with()

    async def test_butler_task_list(self):
        self.plex._baseurl, self.plex._token = "http://plex.test", "t"
        self.plex._session.get.return_value = Mock(
            status_code=200, text='<ButlerTasks><ButlerTask name="BackupDatabase" interval="3" enabled="true"/></ButlerTasks>')
        result = await self.call("server_get_butler_tasks")
        self.assertEqual(result["data"], [{"name": "BackupDatabase", "interval": 3, "enabled": True}])


if __name__ == "__main__":
    unittest.main()
