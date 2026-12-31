"""Tools that read libraries, media, users and server state."""

import base64
import json
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as Item
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from plexapi.exceptions import NotFound

from modules import client, library, mcp, media, safety, server, sessions, user


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plex = Mock(_baseurl="http://plex.test", _token="SECRET", machineIdentifier="this")
        for module in (client, library, media, server, sessions, user):
            p = patch.object(module, "connect_to_plex", return_value=self.plex)
            p.start()
            self.addCleanup(p.stop)

    async def text(self, tool, **arguments):
        content, _ = await mcp.call_tool(tool, arguments)
        return content[0].text

    async def call(self, tool, **arguments):
        return json.loads(await self.text(tool, **arguments))


class LibraryTests(Base):
    def serve(self, sections, pages):
        """Answer Plex requests; pages maps (path, type or artist) to items."""
        async def get(session, url, headers):
            self.assertEqual(headers["X-Plex-Token"], "SECRET")
            parts = urlsplit(url)
            if parts.path == "/library/sections":
                return {"MediaContainer": {"Directory": sections}}
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            requests.append((parts.path, query))
            rows = pages(parts.path, query)
            start = int(headers.get("X-Plex-Container-Start", 0))
            page = rows[start:start + int(headers.get("X-Plex-Container-Size", len(rows)))]
            return {"MediaContainer": {"size": len(page), "totalSize": len(rows), "Metadata": page}}
        requests = []
        p = patch.object(library, "async_get_json", get)
        p.start()
        self.addCleanup(p.stop)
        return requests

    async def test_movie_stats(self):
        films = [{"Genre": [{"tag": "Drama"}], "Director": [{"tag": "A"}], "studio": "S", "year": 1994},
                 {"Genre": [{"tag": "Drama"}, {"tag": "War"}], "year": 1999}, {}]
        self.serve([{"title": "Films", "key": "1", "type": "movie"}],
                   lambda path, query: films[:1] if "unwatched" in query else films)
        stats = (await self.call("library_get_stats", library_name="films"))["movieStats"]
        self.assertEqual(stats, {"count": 3, "unwatched": 1, "topGenres": {"Drama": 2, "War": 1},
                                 "topDirectors": {"A": 1}, "topStudios": {"S": 1}, "byDecade": {"1990": 2}})
        self.assertIn("not found", (await self.call("library_get_stats", library_name="x"))["message"])

    async def test_show_stats(self):
        rows = {"3": [{}] * 2, "4": [{}] * 5}
        self.serve([{"title": "TV", "key": "2", "type": "show"}],
                   lambda path, query: rows.get(query.get("type"), [{"studio": "HBO", "year": 2001, "Genre": [{"tag": "War"}]}]))
        result = await self.call("library_get_stats", library_name="TV")
        self.assertEqual(result["totalItems"], 1)
        stats = result["showStats"]
        self.assertEqual((stats["shows"], stats["seasons"], stats["episodes"]), (1, 2, 5))
        self.assertEqual((stats["topStudios"], stats["byDecade"]), ({"HBO": 1}, {"2000": 1}))

    async def test_music_stats_and_contents(self):
        track = {"parentTitle": "LP", "viewCount": 2, "skipCount": 1, "parentYear": 1970,
                 "Genre": [{"tag": "Rock"}], "Media": [{"audioCodec": "flac"}], "grandparentRatingKey": "7"}
        requests = self.serve(
            [{"title": "Music", "key": "3", "type": "artist"}],
            lambda path, query: [track, track] if query.get("type") == "10" else [{"ratingKey": "7", "title": "Band"},
                                                                                  {"ratingKey": "8", "title": "Silent"}])
        stats = (await self.call("library_get_stats", library_name="Music"))["musicStats"]
        self.assertEqual(len(requests), 2)  # Not one per artist
        self.assertEqual((stats["count"], stats["topArtists"]), (2, {"Band": 4}))
        self.assertEqual((stats["totalTracks"], stats["totalAlbums"], stats["totalPlays"]), (2, 1, 4))
        self.assertEqual((stats["topAlbums"], stats["audioFormats"]), ({"Band - LP": 4}, {"flac": 2}))
        item = (await self.call("library_get_contents", library_name="Music"))["items"][0]
        self.assertEqual((item["albumCount"], item["trackCount"], item["viewCount"], item["skipCount"]), (1, 2, 4, 2))

    async def test_stats_read_every_page_and_only_count_the_rest(self):
        requests = self.serve([{"title": "Films", "key": "1", "type": "movie"}],
                              lambda path, query: [{"year": 1990}] * (2 if "unwatched" in query else 5))
        with patch.object(library, "PAGE_SIZE", 2):
            result = await self.call("library_get_stats", library_name="Films")
        self.assertEqual((result["totalItems"], result["movieStats"]["byDecade"], result["movieStats"]["unwatched"]),
                         (5, {"1990": 5}, 2))
        self.assertEqual(len(requests), 4)  # Three pages and one count

    async def test_shows_use_the_counts_of_the_listing(self):
        full = {"ratingKey": "1", "title": "A", "childCount": 1, "leafCount": 4, "viewedLeafCount": 4}
        partial = {"ratingKey": "2", "title": "B"}
        requests = self.serve([{"title": "TV", "key": "2", "type": "show"}],
                              lambda path, query: [{**partial, "childCount": 2, "leafCount": 6, "viewedLeafCount": 1}]
                              if "metadata" in path else [full, partial])
        items = (await self.call("library_get_contents", library_name="TV"))["items"]
        self.assertEqual([(i["media_id"], i["episodeCount"], i["watchStatus"]) for i in items],
                         [("1", 4, "watched"), ("2", 6, "partial")])
        self.assertEqual([path for path, _ in requests if "metadata" in path], ["/library/metadata/2"])

    async def test_recently_added_is_sorted_even_without_dates(self):
        def row(kind, title, day):
            return Item(type=kind, title=title, addedAt=day and datetime(2024, 1, day), parentTitle="P",
                        grandparentTitle="G", index=1, parentIndex=2, year=2000)
        self.plex.library.recentlyAdded.return_value = [
            row("movie", "old", 1), row("movie", "undated", None), row("movie", "new", 9)]
        result = await self.call("library_get_recently_added", count=2)
        self.assertEqual([m["title"] for m in result["items"]["movie"]], ["new", "old"])
        kinds = ("show", "season", "episode", "artist", "album", "track", "photo")
        self.plex.library.section.return_value.recentlyAdded.return_value = [row(k, k, 1) for k in kinds]
        result = await self.call("library_get_recently_added", library_name="TV", count=9)
        self.assertEqual(set(result["items"]), set(kinds))
        self.assertEqual(result["items"]["episode"][0]["showTitle"], "G")
        self.plex.library.section.return_value.recentlyAdded.assert_called_once_with(maxresults=9)

    async def test_details_refresh_and_scan(self):
        section = Item(title="Films", type="movie", uuid="u", totalSize=1, locations=["/m"], agent="a",
                       scanner="s", language="fr", refresh=Mock(), update=Mock())
        self.plex.library.section.return_value = section
        self.assertEqual((await self.call("library_get_details", library_name="Films"))["locations"], ["/m"])
        await self.call("library_refresh", library_name="Films")
        section.refresh.assert_called_once_with()
        self.plex.library.refresh.assert_not_called()
        await self.call("library_refresh")
        self.plex.library.refresh.assert_called_once_with()
        await self.call("library_scan", library_name="Films")
        await self.call("library_scan", library_name="Films", path="/m/x")
        self.assertEqual([c.kwargs for c in section.update.call_args_list], [{}, {"path": "/m/x"}])
        section.update.side_effect = NotFound("x")
        self.assertIn("not found", (await self.call("library_scan", library_name="Films", path="/y"))["message"])


class MediaTests(Base):
    def item(self, kind, **attributes):
        values = {"title": "T", "ratingKey": 1, "addedAt": None, "rating": 5.0, "userRating": 8.0, "contentRating": "PG",
                  "duration": 3_723_000, "studio": "S", "year": 2000, "summary": "text", "viewedLeafCount": 1,
                  "leafCount": 2, "parentTitle": "Parent", "grandparentTitle": "Grand", "index": 3, "parentIndex": 4}
        self.plex.fetchItem.return_value = Item(type=kind, **{**values, **attributes})

    async def test_details_by_type(self):
        episode = Item(title="E", ratingKey=9, parentRatingKey=8, index=1, duration=60_000)
        season = Item(title="S1", ratingKey=8, index=1)
        self.item("show", seasons=lambda: [season], episodes=lambda: [episode], genres=[Item(tag="War")])
        show = await self.call("media_get_details", media_id=1)
        self.assertEqual((show["watch_status"], show["seasons"][0]["episodes"][0]["duration"], show["genres"]),
                         ("partial", "00:01:00", ["War"]))
        track = Item(title="Song", ratingKey=5, index=1, duration=90_000_000)
        album = Item(title="LP", ratingKey=6, year=1970, tracks=lambda: [track], viewedLeafCount=1, leafCount=1)
        self.item("artist", albums=lambda: [album], tracks=lambda: [track])
        artist = await self.call("media_get_details", media_id=1)
        self.assertEqual((artist["albums"][0]["tracks_count"], artist["watched"]), (1, True))
        self.item("album", tracks=lambda: [track])
        self.assertEqual((await self.call("media_get_details", media_id=1))["duration"], "1:01:00:00")
        self.item("track", year=None, album=lambda: album, viewCount=2)
        details = await self.call("media_get_details", media_id=1)
        self.assertEqual((details["artist"], details["album"], details["year"]), ("Grand", "Parent", 1970))
        self.item("episode", viewOffset=372_300)
        details = await self.call("media_get_details", media_id=1)
        self.assertEqual((details["season_number"], details["progress_percent"]), (4, 10.0))

    async def search(self, rows, **arguments):
        response = Mock()
        response.json.return_value = {"MediaContainer": {"SearchResult": [{"Metadata": row} for row in rows] + [{}]}}
        with patch.dict("os.environ", {"PLEX_URL": "http://plex.test/", "PLEX_TOKEN": "SECRET"}), \
                patch("requests.get", return_value=response) as get:
            result = await self.call("media_search", query="a&b", **arguments)
        self.assertNotIn("SECRET", get.call_args[0][0])
        return result, parse_qs(urlsplit(get.call_args[0][0]).query)

    async def test_search(self):
        kinds = ("movie", "show", "season", "episode", "track", "album", "artist", "clip")
        rows = [{"type": k, "title": k, "ratingKey": i, "Media": [{"videoResolution": "4k", "audioCodec": "flac"}]}
                for i, k in enumerate(kinds)]
        result, query = await self.search(rows)
        self.assertEqual((result["total_count"], set(result["results_by_type"])), (8, set(kinds)))
        self.assertEqual(query["query"], ["a&b"])
        self.assertEqual(result["results_by_type"]["movie"][0]["resolution"], "4k")
        result, query = await self.search(rows, content_type="episode")
        self.assertEqual((set(result["results_by_type"]), query["searchTypes"]), ({"episode"}, ["tv"]))
        result, _ = await self.search(rows, content_type="clip")
        self.assertEqual(result["total_count"], 1)
        result, query = await self.search(rows, content_type="movies,tv")
        self.assertEqual((result["total_count"], query["searchTypes"]), (8, ["movies,tv"]))

    async def test_artwork(self):
        self.item("movie", thumbUrl="http://plex.test/t?X-Plex-Token=SECRET", artUrl=None, posters=lambda: [1, 2])
        text = await self.text("media_get_artwork", media_id=1, image_types=["poster", "art", "logo", "x"], output_format="url")
        self.assertNotIn("SECRET", text)
        result = json.loads(text)
        self.assertEqual((result["poster"]["url"], result["poster"]["versions_available"]), ("http://plex.test/t", 2))
        self.assertTrue(all("error" in result[k] for k in ("art", "logo", "x")))

        self.plex._session.get.return_value = Mock(status_code=200, content=b"image", is_redirect=False)
        result = await self.call("media_get_artwork", media_id=1)
        self.assertEqual(base64.b64decode(result["poster"]["base64"]), b"image")
        with tempfile.TemporaryDirectory() as directory, patch.object(safety, "remote", False):
            result = await self.call("media_get_artwork", media_id=1, output_format="file_path", output_dir=directory)
            self.assertEqual(Path(result["poster"]["path"]).read_bytes(), b"image")
        self.plex._session.get.return_value = Mock(status_code=302, is_redirect=True, headers={"Location": "https://cdn.test/i"})
        with patch("requests.get", return_value=Mock(status_code=404)) as follow:
            result = await self.call("media_get_artwork", media_id=1)
        follow.assert_called_once_with("https://cdn.test/i", timeout=30)
        self.assertIn("404", result["poster"]["error"])

    async def test_available_artwork(self):
        self.item("movie", posters=lambda: [Item(provider="tmdb", key="k", selected=True, ratingKey="r")], arts=lambda: [])
        result = await self.call("media_list_available_artwork", media_id=1)
        self.assertEqual((result["count"], result["artwork"][0]["provider"]), (1, "tmdb"))
        for kind in ("art", "logo", "banner"):  # None, unsupported, invalid
            self.assertEqual((await self.call("media_list_available_artwork", media_id=1, art_type=kind))["status"], "error")


class UserTests(Base):
    def setUp(self):
        super().setUp()
        self.friend = Item(id=42, username="friend", title="Friend", email="f@example.test", home=False)
        self.child = Item(id=43, username="", title="Kid", email=None, home=True, restricted=True)
        self.adult = Item(id=44, username="adult", title="Adult", email="", home=True)
        self.account = Mock(id=1000, username="owner", title="Owner", email="o@example.test", uuid="u",
                            subscriptionActive=True, subscriptionFeatures=["f"], joinedAt="2010", home=True, homeAdmin=True)
        self.account.users.side_effect = lambda: [self.friend, self.child, self.adult]
        self.plex.myPlexAccount.return_value = self.account

    async def test_lists(self):
        result = await self.call("user_list_all_users")
        self.assertEqual([u["type"] for u in result["users"]], ["Shared User", "Home User (Managed)", "Home User"])
        self.assertEqual(result["owner"]["id"], 1000)
        result = await self.call("user_search_users")
        self.assertEqual((result["totalUsers"], len(result["sharedUsers"])), (4, 3))
        self.assertIn("No users", (await self.call("user_search_users", search_term="zzz"))["message"])

    async def test_info(self):
        for arguments in ({}, {"username": "OWNER"}):
            self.assertEqual((await self.call("user_get_info", **arguments))["subscription"], {"active": True, "features": ["f"]})
        self.assertEqual((await self.call("user_get_info", username="nobody"))["status"], "error")

    async def test_history_selects_the_right_account(self):
        self.plex.history.return_value = [Item(type="episode", title="E", ratingKey=1, viewedAt=datetime(2024, 1, 2, 3, 4),
                                               grandparentTitle="Show", parentTitle="S1", index=1, parentIndex=1)]
        # Plex records its owner as account 1.
        for arguments, account, name in (({}, 1, "owner"), ({"username": "Owner"}, 1, "owner"), ({"user_id": 1000}, 1, "owner"),
                                         ({"username": "kid"}, 43, "kid"), ({"user_id": 42}, 42, "Friend")):
            with self.subTest(arguments=arguments):
                result = await self.call("user_get_watch_history", limit=1, **arguments)
                self.assertEqual(self.plex.history.call_args.kwargs["accountID"], account)
                self.assertEqual((result["username"], result["items"][0]["viewedAt"]), (name, "2024-01-02 03:04"))
        self.assertIn("not found", (await self.call("user_get_watch_history", username="nobody"))["message"])

    async def test_history_searches_further_for_a_type(self):
        rows = [Item(type="episode", title="e", ratingKey=i) for i in range(5)] + [Item(type="movie", title="m", ratingKey=9, year=1)]
        self.plex.history.side_effect = lambda maxresults, accountID: rows[:maxresults]
        result = await self.call("user_get_watch_history", limit=1, content_type="movie")
        self.assertEqual([i["title"] for i in result["items"]], ["m"])
        self.assertEqual([c.kwargs["maxresults"] for c in self.plex.history.call_args_list], [2, 4, 8])
        self.assertIn("No watch history", (await self.call("user_get_watch_history", content_type="track"))["message"])

    async def test_statistics(self):
        data = {"Account": [{"id": 1, "name": "owner"}, {"id": 42, "name": "friend"}, {"id": 43, "name": None}],
                "Device": [{"id": 5, "name": "TV", "platform": "tvOS"}],
                "StatisticsMedia": [
                    {"accountID": 1, "deviceID": 5, "duration": 3661, "count": 1, "metadataType": 1},
                    {"accountID": 42, "deviceID": 6, "duration": 9000, "count": 2, "metadataType": 4},
                    {"accountID": 42, "deviceID": 6, "duration": 1000, "count": 1, "metadataType": 99}]}
        response = Mock(status_code=200)
        response.json.return_value = {"MediaContainer": data}
        with patch.object(user.requests, "get", return_value=response) as get:
            result = await self.call("user_get_statistics")
            self.assertEqual([(u["user"], u["total_plays"]) for u in result["users"]], [("friend", 3), ("owner", 1)])
            self.assertEqual(result["users"][1]["formatted_duration"], "1h 1m 1s")
            self.assertEqual(set(result["users"][0]["media_types"]), {"episode", "unknown-99"})
            for name in ("owner", "Friend"):
                result = await self.call("user_get_statistics", username=name, time_period="all_time")
                self.assertEqual([u["user"] for u in result["users"]], [name.lower()])
            self.assertIn("not found", (await self.call("user_get_statistics", username="nobody"))["message"])
            self.assertNotIn("SECRET", get.call_args[0][0])
            response.status_code = 500
            self.assertIn("500", (await self.call("user_get_statistics"))["message"])
        self.assertIn("Invalid time", (await self.call("user_get_statistics", time_period="x"))["message"])


class SessionAndClientTests(Base):
    def setUp(self):
        super().setUp()
        self.player = Item(title="TV", machineIdentifier="tv", address="10.0.0.2", state="playing", platform="tvOS",
                           product="Plex", device="Apple TV", version="1")
        transcode = Item(sourceVideoCodec="hevc", videoCodec="h264", sourceAudioCodec="dts", audioCodec="aac",
                         sourceResolution="4k", width=1920, height=1080)
        self.plex.sessions.return_value = [Item(
            type="episode", title="E", grandparentTitle="Show", parentIndex=1, index=2, usernames=["a"], player=self.player,
            viewOffset=1, duration=4, media=[Item(bitrate=8000, videoResolution="1080")], transcodeSessions=[transcode])]
        self.plex.myPlexAccount.return_value.resources.return_value = [
            Item(provides="player", name="TV", clientIdentifier="tv", owned=True, presence=True, platform="tvOS", product="Plex",
                 connections=[Item(local=False, uri="r"), Item(local=True, uri="http://10.0.0.2:1")]),
            Item(provides="player", name="Phone", clientIdentifier="ph", owned=True, presence=False, connections=[]),
            Item(provides="server", name="NAS", clientIdentifier="nas")]

    async def test_active_session(self):
        result = await self.call("sessions_get_active")
        row = result["sessions"][0]
        self.assertEqual((result["transcode_count"], result["total_bitrate_kbps"]), (1, 8000))
        self.assertEqual((row["transcoding"]["video"], row["transcoding"]["resolution"]), ("hevc → h264", "4k → 1920x1080"))
        self.assertEqual(row["content_description"], "Show - S1E2 - E (TV Episode)")
        self.assertEqual(row["player"]["ip"], "10.0.0.2")

    async def test_client_list(self):
        rows = (await self.call("client_list"))["clients"]
        self.assertEqual([(r["name"], r["state"], r["controllable"]) for r in rows],
                         [("TV", "playing", True), ("Phone", "offline", False)])
        self.assertEqual((await self.call("client_list", active_only=True, include_details=False))["count"], 1)
        self.plex.myPlexAccount.return_value.resources.return_value = []
        self.assertEqual((await self.call("client_list"))["count"], 0)

    async def test_playback_asks_for_a_client(self):
        self.plex.fetchItem.return_value = Item(type="movie", title="F", ratingKey=1, year=2000)
        result = await self.call("client_start_playback", rating_key=1)
        self.assertEqual([c["name"] for c in result["available_clients"]], ["TV"])
        self.assertIn("cannot be reached", (await self.call("client_start_playback", rating_key=1, client_name="phone"))["message"])
        self.assertIn("No client found", (await self.call("client_navigate", client_name="radio", action="select"))["message"])

    async def test_controls(self):
        device = Mock(machineIdentifier="tv", protocolCapabilities=[], title="TV", spec_set=None)
        device.timeline = Item(state="playing", time=60_000, duration=120_000, volume=50, muted=False)
        with patch.object(client, "PlexClient", return_value=device), patch.object(client.time, "sleep"):
            for action in ("play", "pause", "stop", "skipNext", "skipPrevious", "stepForward", "stepBack"):
                self.assertEqual((await self.call("client_control_playback", client_name="tv", action=action))["status"], "success")
                getattr(device, action).assert_called_once_with(mtype="video")
            for action, parameter, position in (("seekTo", 5, 5), ("seekForward", None, 90_000), ("seekBack", 100, 0)):
                await self.call("client_control_playback", client_name="tv", action=action,
                                **({} if parameter is None else {"parameter": parameter}))
                device.seekTo.assert_called_with(position, mtype="video")
            await self.call("client_control_playback", client_name="tv", action="setVolume", parameter=30)
            device.setVolume.assert_called_with(30, mtype="video")
            timeline = await self.call("client_get_timelines", client_name="tv")
            self.assertEqual((timeline["source"], timeline["timeline"]["progress"]), ("timeline", 50.0))
            for arguments in ({"action": "dance"}, {"action": "seekTo"}, {"action": "play", "media_type": "x"}):
                self.assertEqual((await self.call("client_control_playback", client_name="tv", **arguments))["status"], "error")


class ServerTests(Base):
    def logs(self, files):
        def download(savepath):
            path = Path(savepath) / "logs.zip"
            with zipfile.ZipFile(path, "w") as archive:
                for name, content in files.items():
                    archive.writestr(name, content)
            return str(path)
        self.plex.downloadLogs.side_effect = download

    async def test_logs(self):
        lines = "\n".join(f"line {i}" for i in range(10)) + "\ntoken SECRET X-Plex-Token=abc123"
        self.logs({"Plex Media Server.log": lines, "Plex Media Server.1.log": "older", "other.log": "x"})
        self.assertIn("- other.log", await self.text("server_get_plex_logs", list_files=True))
        tail = await self.text("server_get_plex_logs", num_lines=2)
        self.assertTrue("line 9" in tail and "line 8" not in tail)
        self.assertNotIn("SECRET", tail)
        self.assertNotIn("abc123", tail)
        self.assertIn("lines 3-4 of 11", await self.text("server_get_plex_logs", start_line=2, num_lines=2))
        self.assertIn("Line 6: line 5", await self.text("server_get_plex_logs", search_term="LINE 5"))
        self.assertIn("No matches", await self.text("server_get_plex_logs", search_term="zzz"))
        self.assertIn("older", await self.text("server_get_plex_logs", log_type=".1.log"))
        self.assertIn("x", await self.text("server_get_plex_logs", log_type="OTHER.LOG"))
        self.assertIn("Could not find", await self.text("server_get_plex_logs", log_type="absent"))

    async def test_resources_and_butler_errors(self):
        self.plex.resources.return_value = [Item(at="now", hostCpuUtilization=1.0, hostMemoryUtilization=2.0,
                                                 processCpuUtilization=3.0, processMemoryUtilization=4.0, timespan=6)]
        self.assertEqual((await self.call("server_get_current_resources"))["data"][0]["host_cpu_utilization"], 1.0)
        self.plex._session.get.return_value = Mock(status_code=200, text="not xml")
        self.assertIn("parse", (await self.call("server_get_butler_tasks"))["message"])
        self.plex._session.get.return_value = Mock(status_code=403, text="no")
        self.assertIn("403", (await self.call("server_get_butler_tasks"))["message"])
        task = Mock()
        task.name = "BackupDatabase"
        self.plex.butlerTasks.return_value = [task]
        for body, expected in (("<html><title>404 Not Found</title></html>", "404 Not Found"), ("", "Status code: 500")):
            self.plex._session.post.return_value = Mock(status_code=500, text=body)
            self.assertIn(expected, (await self.call("server_run_butler_task", task_name="BackupDatabase"))["message"])


if __name__ == "__main__":
    unittest.main()
