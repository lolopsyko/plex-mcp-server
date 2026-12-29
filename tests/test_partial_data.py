"""Plex omits attributes: one incomplete item must not fail a whole tool."""

import json
import unittest
from datetime import datetime
from types import SimpleNamespace as Item
from unittest.mock import Mock, patch

from modules import library, mcp, media, playlist, server, sessions, user


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plex = Mock(machineIdentifier="this", friendlyName="NAS")
        for module in (library, media, playlist, server, sessions, user):
            p = patch.object(module, "connect_to_plex", return_value=self.plex)
            p.start()
            self.addCleanup(p.stop)

    async def call(self, tool, **arguments):
        content, _ = await mcp.call_tool(tool, arguments)
        return json.loads(content[0].text)


class PartialDataTests(Base):
    async def test_sessions(self):
        player = Item(state="playing", title="TV")
        self.plex.sessions.return_value = [
            Item(type="movie", title="Film", usernames=["a"], player=player, viewOffset=30000, duration=120000),
            Item(type="clip", title="Live", usernames=[], player=player, viewOffset=0, duration=None),
            Item(type="movie", title="No player", usernames=["b"], player=None, viewOffset=None, duration=60000)]
        result = await self.call("sessions_get_active")
        self.assertEqual([s["progress"] for s in result["sessions"]], [
            {"percent": 25.0, "minutes_remaining": 1}, {}, {"percent": 0.0, "minutes_remaining": 0}])
        self.assertEqual(result["sessions"][1]["user"], "Unknown User")

    async def test_on_deck(self):
        self.plex.library.onDeck.return_value = [
            Item(type="movie", title="a", viewOffset=1, duration=None), Item(type="movie", title="b", viewOffset=1, duration=4)]
        self.assertEqual([i.get("progress") for i in (await self.call("user_get_on_deck"))["items"]], [None, 25.0])
        self.plex.library.onDeck.return_value = []
        self.assertNotIn("None", (await self.call("user_get_on_deck"))["message"])

    async def test_library_and_playlist_dates(self):
        common = {"type": "movie", "key": 1, "totalSize": 1, "uuid": "u", "locations": []}
        self.plex.library.sections.return_value = [
            Item(title="A", updatedAt=datetime(2020, 1, 1), **common), Item(title="B", updatedAt=None, **common)]
        result = await self.call("library_list")
        self.assertEqual([v["updatedAt"] for v in result.values()], ["2020-01-01T00:00:00", None])
        target = Mock(ratingKey=1, key="/playlists/1", playlistType="video", summary="", duration=1, smart=False)
        target.title = "P"
        target.items.return_value = [Item(title="x", type="movie", ratingKey=2, addedAt=None)]
        self.plex.playlists.return_value = [target]
        self.assertEqual((await self.call("playlist_get_contents", playlist_id=1))["itemCount"], 1)

    async def test_bandwidth(self):
        self.plex.systemAccounts.return_value = [Item(id=1, name="Owner")]
        self.plex.systemDevices.return_value = []
        self.plex.bandwidth.return_value = [
            Item(accountID=1, deviceID=99, at="now", bytes=5, lan=True, timespan=6),
            Item(accountID=2, deviceID=99, at="now", bytes=5, lan=True, timespan=6)]
        rows = (await self.call("server_get_bandwidth", timespan="Days", lan="false"))["data"]
        self.assertEqual([(r["account"], r["device_name"]) for r in rows], [("Owner", None), (None, None)])
        self.plex.bandwidth.assert_called_once_with(timespan="days", lan=False)
        for arguments in ({"timespan": "year"}, {"lan": "maybe"}):
            self.assertEqual((await self.call("server_get_bandwidth", **arguments))["status"], "error")
        self.plex.bandwidth.assert_called_once()

    async def test_alert_duration_is_limited(self):
        for timeout in (-1, 0, 121, 10**9):
            self.assertIn("between 1 and 120", (await self.call("server_get_alerts", timeout=timeout))["message"])
        self.plex.startAlertListener.assert_not_called()

    async def test_edit_without_change_does_not_refresh(self):
        target = Mock(ratingKey=1, type="movie")
        target.title = "x"
        self.plex.fetchItem.return_value = target
        await self.call("media_edit_metadata", media_id=1)
        target.refresh.assert_not_called()
        await self.call("media_edit_metadata", media_id=1, new_title="y")
        target.refresh.assert_called_once_with()


class SharedUserTests(Base):
    def setUp(self):
        super().setUp()
        def share(machine, all_libraries=False):
            return Item(machineIdentifier=machine, name="any", allLibraries=all_libraries, sections=lambda: [
                Item(title="Films", shared=True), Item(title="Private", shared=False)])
        self.friend = Item(id=5, username="Friend", title="Friend", email="f@example.test",
                           servers=[share("other", True), share("this")])
        self.managed = Item(id=6, username="", title="Kid", email=None, servers=[])
        self.account = Mock(username="owner", title="Owner", email="o@example.test")
        self.account.users.side_effect = lambda: [self.friend, self.managed]
        self.plex.myPlexAccount.return_value = self.account

    async def test_only_libraries_shared_from_this_server(self):
        self.assertEqual((await self.call("user_get_info", username="friend"))["serverAccess"],
                         [{"name": "NAS", "libraries": ["Films"]}])
        found = await self.call("user_search_users", search_term="friend")
        self.assertEqual(found["users"][0]["libraries"], ["Films"])
        self.friend.servers[1].allLibraries = True
        self.assertEqual((await self.call("user_get_info", username="friend"))["serverAccess"][0]["libraries"],
                         ["Films", "Private"])

    async def test_managed_user_without_username_or_email(self):
        self.assertEqual((await self.call("user_get_info", username="kid"))["id"], 6)
        self.assertEqual((await self.call("user_search_users", search_term="kid"))["usersFound"], 1)


if __name__ == "__main__":
    unittest.main()
