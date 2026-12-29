"""The owner's token must only reach the owner's own players."""

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from modules import client, mcp


class FakePlayer(BaseHTTPRequestHandler):
    tokens = []

    def do_GET(self):
        self.tokens.append(self.headers.get("X-Plex-Token"))
        body = b'<MediaContainer><Player title="TV" machineIdentifier="tv"/></MediaContainer>'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def session(machine_id, title="TV"):
    return SimpleNamespace(title="Film", type="movie", player=SimpleNamespace(
        title=title, machineIdentifier=machine_id, address="127.0.0.1", state="playing"))


class ClientTokenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakePlayer.tokens.clear()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), FakePlayer)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.plex = Mock(_token="OWNER", _session=requests.Session())
        self.plex.sessions.return_value = []
        self.addCleanup(self.plex._session.close)

    def resource(self, machine_id="tv", name="TV", owned=True, local=True):
        uri = f"http://127.0.0.1:{self.http.server_port}"
        return SimpleNamespace(provides="client,player", name=name, clientIdentifier=machine_id, owned=owned,
                               connections=[SimpleNamespace(local=local, uri=uri)])

    def find(self, name="tv", resources=()):
        self.plex.myPlexAccount.return_value.resources.return_value = list(resources)
        return client._find_client(self.plex, name)

    def test_other_peoples_players_never_get_the_token(self):
        playing = session("friend")
        self.plex.sessions.return_value = [playing]
        with patch.object(client, "PlexClient") as connect:
            # Not registered, owned by someone else, or another device.
            for resources in ([], [self.resource("friend", owned=False)], [self.resource("friend", owned=None)],
                              [self.resource("mine", "Kitchen")]):
                with self.subTest(resources=resources):
                    self.assertEqual(self.find(resources=resources), (None, playing, "TV"))
            self.plex.sessions.return_value = []
            self.assertEqual(self.find(resources=[self.resource(owned=False)]), (None, None, None))
            connect.assert_not_called()

    def test_own_players_stay_controllable(self):
        for sessions in ([], [session("tv")]):
            with self.subTest(playing=bool(sessions)):
                FakePlayer.tokens.clear()
                self.plex.sessions.return_value = sessions
                found, current, name = self.find(resources=[self.resource("other", "Radio"), self.resource()])
                self.assertEqual((found.machineIdentifier, name), ("tv", "TV"))
                self.assertIs(current, sessions[0] if sessions else None)
                self.assertEqual(FakePlayer.tokens, ["OWNER"])

    def test_ambiguous_names_are_refused(self):
        rooms = [self.resource("1", "TV Bedroom"), self.resource("2", "TV Lounge")]
        self.plex.sessions.return_value = [session("friend", "TV Lounge")]
        with patch.object(client, "PlexClient") as connect:
            for name, ids in (("tv", ("1", "2", "friend")), ("tv lounge", ("2", "friend"))):
                with self.subTest(name=name), self.assertRaises(ValueError) as caught:
                    self.find(name, rooms)
                for machine_id in ids:
                    self.assertIn(f"{machine_id} (TV", str(caught.exception))
            for name in ("", " "):
                with self.assertRaisesRegex(ValueError, "required"):
                    self.find(name, rooms)
            connect.assert_not_called()
            for name in ("2", "tv bedroom"):  # An ID, or an exact name, settles it
                self.assertIsNotNone(self.find(name, rooms)[0])

    async def test_ambiguity_is_reported_and_nothing_is_controlled(self):
        self.plex.myPlexAccount.return_value.resources.return_value = [
            self.resource("1", "TV Bedroom"), self.resource("2", "TV Lounge")]
        with patch.object(client, "connect_to_plex", return_value=self.plex):
            content, _ = await mcp.call_tool("client_control_playback", {"client_name": "tv", "action": "stop"})
        self.assertIn("nothing was done", content[0].text)
        self.assertEqual(FakePlayer.tokens, [])

    async def test_a_friends_session_can_still_be_stopped(self):
        playing = session("friend")
        playing.stop = Mock()
        self.plex.sessions.return_value = [playing]
        self.plex.myPlexAccount.side_effect = RuntimeError("plex.tv is down")
        with patch.object(client, "connect_to_plex", return_value=self.plex):
            await mcp.call_tool("client_control_playback", {"client_name": "friend", "action": "stop"})
        playing.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
