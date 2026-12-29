import contextlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec, patch

from aiohttp import web
from plexapi.alert import AlertListener
from plexapi.exceptions import NotFound
from plexapi.library import LibrarySection

import plex_mcp_server  # noqa: F401  Registers every tool.
from modules import client, collection, mcp, media, sessions
from modules import server as server_tools


async def call(name, arguments):
    content, _ = await mcp.call_tool(name, arguments)
    return content[0].text


def item(title, key, kind="movie"):
    result = Mock(ratingKey=key, type=kind, year=2000, media=[], librarySectionTitle="Library", labels=[], genres=[], directors=[])
    result.title = title
    return result


class LibraryNameTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        connect = patch.object(media, "connect_to_plex")
        self.plex = connect.start().return_value
        self.addCleanup(connect.stop)
        self.section = create_autospec(LibrarySection, instance=True)
        # PlexAPI treats unknown keywords as filter fields and rejects this one.
        self.section.search.side_effect = NotFound('Unknown filter field "query"')
        self.plex.library.section.return_value = self.section
        self.movie = item("Alien", 7)
        self.section.hubSearch.return_value = [self.movie]

    async def test_every_media_tool_searches_the_named_library(self):
        self.movie.posters.return_value = []
        self.movie.thumbUrl = "http://plex.test/thumb"
        for tool, extra in {
            "media_get_details": {}, "media_edit_metadata": {"new_title": "New"},
            "media_get_artwork": {"output_format": "url"}, "media_list_available_artwork": {},
            "media_set_artwork": {"url": "http://8.8.8.8/a.png"}, "media_delete": {},
        }.items():
            with self.subTest(tool=tool):
                self.section.hubSearch.reset_mock()
                with patch.object(media, "get_media_details", return_value={}):
                    text = await call(tool, {"media_title": "Alien", "library_name": "Movies", **extra})
                self.section.hubSearch.assert_called_once_with("Alien")
                self.assertNotIn("not found", text)
        self.movie.delete.assert_called_once_with()

    async def test_homonyms_can_be_chosen_by_id(self):
        self.plex.search.return_value = [item("Alien", 7), item("Alien", 8), SimpleNamespace(tag="Alien")]
        self.plex.fetchItem.return_value = self.movie
        for tool, extra in (("media_edit_metadata", {"new_title": "New"}),
                            ("media_set_artwork", {"url": "http://8.8.8.8/a.png"})):
            with self.subTest(tool=tool):
                text = await call(tool, {"media_title": "Alien", **extra})
                self.assertIn('"id": 7', text)
                self.assertIn('"id": 8', text)
                self.assertIn('"status": "success"', await call(tool, {"media_id": 7, **extra}))
        self.movie.editTitle.assert_called_once_with("New")
        self.movie.uploadPoster.assert_called_once_with(url="http://8.8.8.8/a.png")


class FakeLabels:
    """Reproduces PlexAPI: addLabel resends the labels loaded last, replacing the saved set."""

    type, ratingKey, title = "collection", 1, "Example"

    def __init__(self, *labels):
        self.saved = list(labels)
        self.reload()

    def reload(self):
        self.labels = [SimpleNamespace(tag=tag) for tag in self.saved]

    def addLabel(self, labels):
        self.saved = [label.tag for label in self.labels] + list(labels)

    def removeLabel(self, labels):
        self.saved = [tag for tag in self.saved if tag not in labels]


class LabelTests(unittest.IsolatedAsyncioTestCase):
    async def edit(self, target, **arguments):
        with patch.object(collection, "connect_to_plex") as connect:
            connect.return_value.fetchItem.return_value = target
            return json.loads(await call("collection_edit", {"collection_id": 1, **arguments}))

    async def test_labels_end_up_as_requested(self):
        for arguments, expected in (
            ({"remove_labels": ["old"]}, ["Keep"]),
            ({"add_labels": ["A", "B"]}, ["Keep", "Old", "A", "B"]),
            ({"add_labels": ["A"], "remove_labels": ["Old"]}, ["Keep", "A"]),
            ({"new_labels": ["Keep", "A"]}, ["Keep", "A"]),
            ({"new_labels": []}, []),
        ):
            with self.subTest(arguments=arguments):
                target = FakeLabels("Keep", "Old")
                self.assertTrue((await self.edit(target, **arguments))["updated"])
                self.assertEqual(target.saved, expected)

    async def test_no_change_is_not_reported_as_one(self):
        result = await self.edit(FakeLabels("Keep"), remove_labels=["Missing"], add_labels=["keep"])
        self.assertFalse(result["updated"])

    async def test_advanced_settings_reach_plex_and_errors_are_reported(self):
        target = FakeLabels()
        target.editAdvanced = Mock()
        await self.edit(target, new_advanced_settings={"collectionMode": 2})
        target.editAdvanced.assert_called_once_with(collectionMode=2)
        target.editAdvanced.side_effect = NotFound("unknown setting")
        self.assertIn("unknown setting", (await self.edit(target, new_advanced_settings={"x": 1}))["message"])

    async def test_media_tags_are_added_together(self):
        target = item("Alien", 7)
        with patch.object(media, "connect_to_plex") as connect:
            connect.return_value.fetchItem.return_value = target
            await call("media_edit_metadata", {"media_id": 7, "new_tags": ["A", "B"]})
        target.addLabel.assert_called_once_with(["A", "B"])


class AlertTests(unittest.IsolatedAsyncioTestCase):
    async def listen(self, port):
        plex = Mock(_token="secret-token")
        plex.url.return_value = f"http://127.0.0.1:{port}/alerts?X-Plex-Token=secret-token"

        def start(callback, on_error):
            listener = AlertListener(plex, callback, on_error)
            listener.daemon = True
            listener.start()
            return listener
        plex.startAlertListener.side_effect = start
        stdout = io.StringIO()
        with patch.object(server_tools, "connect_to_plex", return_value=plex), contextlib.redirect_stdout(stdout):
            result = await call("server_get_alerts", {"timeout": 1})
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("secret-token", result)
        return json.loads(result)

    async def test_alerts_are_received_and_parsed(self):
        async def alerts(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.send_json({"NotificationContainer": {
                "type": "playing", "size": 1, "PlaySessionStateNotification": [{"state": "paused"}]}})
            async for _ in socket:
                pass
            return socket
        app = web.Application()
        app.router.add_get("/alerts", alerts)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        result = await self.listen(site._server.sockets[0].getsockname()[1])
        self.assertEqual(result, {"status": "success", "data": [
            {"type": "playing", "details": {"PlaySessionStateNotification": [{"state": "paused"}]}}]})

    async def test_connection_failure_is_an_error(self):
        self.assertEqual((await self.listen(1))["status"], "error")


class LogTests(unittest.IsolatedAsyncioTestCase):
    async def test_logs_work_from_a_read_only_directory(self):
        used = []

        def download(savepath):
            used.append(savepath)
            path = os.path.join(savepath, "logs.zip")
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("Plex Media Server.log", "first\nlast")
            return path
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o500)
            os.chdir(directory)
            try:
                with patch.object(server_tools, "connect_to_plex") as connect:
                    connect.return_value._token = "secret-token"
                    connect.return_value.downloadLogs.side_effect = download
                    text = await call("server_get_plex_logs", {"num_lines": 1})
            finally:
                os.chdir(start)
                os.chmod(directory, 0o700)
        self.assertTrue(text.endswith("last"), text)
        self.assertFalse(os.path.exists(used[0]))


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_and_device_are_named(self):
        movie = item("Alien", 7)
        movie.key = "/library/metadata/7"
        movie.history.return_value = [SimpleNamespace(accountID=1, deviceID=5, viewedAt=datetime(2026, 1, 2))]
        with patch.object(sessions, "connect_to_plex") as connect:
            plex = connect.return_value
            plex.fetchItem.return_value = movie
            plex.myPlexAccount.return_value = Mock(id=999, title="Owner", users=Mock(return_value=[]))
            device = SimpleNamespace(id=5, clientIdentifier="abc", name="Living room TV")
            plex.systemDevices.return_value = [device]
            result = json.loads(await call("sessions_get_media_playback_history", {"media_id": 7}))
        self.assertEqual(result["history"], [
            {"user": "Owner", "viewed_at": "2026-01-02 00:00", "device": "Living room TV"}])


class VolumeTests(unittest.IsolatedAsyncioTestCase):
    async def control(self, player, action, **arguments):
        with patch.object(client, "connect_to_plex"), patch.object(client.time, "sleep"), \
                patch.object(client, "_find_client", return_value=(player, None, "TV")):
            return json.loads(await call("client_control_playback",
                                         {"client_name": "TV", "action": action, **arguments}))

    async def test_unmute_restores_the_previous_volume(self):
        player = Mock(machineIdentifier="restores", timeline=SimpleNamespace(volume=35))
        await self.control(player, "mute")
        player.timeline.volume = 0
        await self.control(player, "mute")
        await self.control(player, "unmute")
        self.assertEqual([c.args[0] for c in player.setVolume.call_args_list], [0, 0, 35])

    async def test_unmute_never_guesses(self):
        player = Mock(machineIdentifier="unknown", timeline=None)
        self.assertEqual((await self.control(player, "unmute"))["status"], "error")
        player.setVolume.assert_not_called()
        await self.control(player, "unmute", parameter=20)
        player.setVolume.assert_called_once_with(20, mtype="video")


if __name__ == "__main__":
    unittest.main()
