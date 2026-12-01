import io
import json
from pathlib import Path
import ssl
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, Request

import backend


class LikedSongsTests(unittest.TestCase):
    def test_subsonic_favorites_are_sorted_and_marked(self):
        response = {"starred2": {"song": [
            {"id": "z", "title": "Zebra"},
            {"id": "a", "title": "apple"},
            {"title": "Missing ID"},
        ]}}
        with patch.object(backend, "read_session", return_value={"kind": "subsonic"}), \
                patch.object(backend, "api", return_value=response) as api:
            result = backend.catalog("liked")

        api.assert_called_once_with("getStarred2")
        self.assertEqual(result["kind"], "liked")
        self.assertEqual([track["id"] for track in result["songs"]], ["a", "z"])
        self.assertTrue(all(track["favorite"] for track in result["songs"]))

    def test_media_servers_filter_for_audio_favorites(self):
        response = {"TotalRecordCount": 1, "Items": [
            {"Id": "1", "Name": "Song", "UserData": {"IsFavorite": True}},
        ]}
        for kind in ("jellyfin", "emby"):
            with self.subTest(kind=kind), \
                    patch.object(backend, "read_session", return_value={"kind": kind, "userId": "user"}), \
                    patch.object(backend, "media_api", return_value=response) as api:
                result = backend.catalog("liked")
                path, params = api.call_args.args
                self.assertEqual(path, "Users/user/Items")
                self.assertEqual(params["IncludeItemTypes"], "Audio")
                self.assertEqual(params["Filters"], "IsFavorite")
                self.assertEqual(result["kind"], "liked")
                self.assertEqual(result["songs"], [backend.song({
                    "id": "1", "title": "Song", "favorite": True,
                })])

    def test_cli_plays_a_track_past_the_old_queue_limit(self):
        songs = [{"id": str(index), "title": "x" * 400} for index in range(501)]
        body = json.dumps({"songs": songs, "index": 500}).encode() + b"\n"
        self.assertGreater(len(body), 128 * 1024)

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary, io.TextIOWrapper(io.BytesIO(body)) as stdin:
            directory = Path(temporary)
            with patch.object(backend.sys, "argv", ["backend.py", "play"]), \
                    patch.object(backend.sys, "stdin", stdin), \
                    patch.object(backend, "RUNTIME_DIR", directory), \
                    patch.object(backend, "LOCK", directory / "lock"), \
                    patch.object(backend, "read_state", return_value={}), \
                    patch.object(backend, "save_queue") as save_queue, \
                    patch.object(backend, "start_current") as start_current, \
                    patch.object(backend, "status", return_value={"ok": True}), \
                    redirect_stdout(output):
                backend.main()

        self.assertTrue(json.loads(output.getvalue())["ok"])
        self.assertEqual(len(save_queue.call_args.args[0]), 501)
        self.assertEqual(start_current.call_args.args[0]["index"], 500)


class StreamRelayTests(unittest.TestCase):
    def test_player_only_receives_the_loopback_url(self):
        with patch.object(backend, "read_queue", return_value=[{"id": "test/track"}]), \
                patch.object(backend, "read_session"), patch.object(backend, "ensure_mpv"), \
                patch.object(backend, "ensure_stream_proxy", return_value={"port": 34567, "nonce": "relay-code"}), \
                patch.object(backend, "mpv_command", return_value="success") as mpv, \
                patch.object(backend, "save_state"):
            backend.start_current({"index": 0})

        mpv.assert_any_call(["loadfile", "http://127.0.0.1:34567/relay-code/audio/test%2Ftrack", "replace"])

    def test_subsonic_stream_request_contains_auth_and_range(self):
        session = {"kind": "subsonic", "serverUrl": "https://music.example.com",
                   "username": "test", "salt": "test-salt", "token": "test-token"}
        request = backend.stream_request(session, "test/track", "bytes=10-")
        url = urlsplit(request.full_url)
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "music.example.com", "/rest/stream.view"))
        query = parse_qs(url.query)
        self.assertEqual(query["id"], ["test/track"])
        self.assertEqual(query["t"], ["test-token"])
        self.assertEqual(request.get_header("Range"), "bytes=10-")

    def test_relay_uses_verified_tls(self):
        with backend.StreamProxyServer() as relay:
            self.assertEqual(relay.server_address[0], "127.0.0.1")
            tls = next(handler for handler in relay.upstream.handlers if isinstance(handler, HTTPSHandler))
            self.assertEqual(tls._context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(tls._context.check_hostname)

    def test_relay_rejects_redirects_outside_the_configured_origin(self):
        request = Request("https://music.example.com/track")
        with backend.StreamProxyServer() as relay:
            redirect = next(handler for handler in relay.upstream.handlers
                            if isinstance(handler, backend.SameOriginRedirect))
            for location in ("https://other.example.com/track", "http://music.example.com/track"):
                with self.subTest(location=location), self.assertRaises(ValueError):
                    redirect.redirect_request(request, None, 302, "Found", {}, location)

    def test_relay_limits_connections_and_reuses_slots(self):
        address = ("127.0.0.1", 60321)
        with patch.object(backend, "MAX_RELAY_CLIENTS", 1), backend.StreamProxyServer() as relay, \
                patch.object(backend.ThreadingHTTPServer, "process_request") as dispatch, \
                patch.object(backend.ThreadingHTTPServer, "process_request_thread"), \
                patch.object(relay, "shutdown_request") as close:
            connection, extra = object(), object()
            relay.process_request(connection, address)
            relay.process_request(extra, address)
            dispatch.assert_called_once_with(connection, address)
            close.assert_called_once_with(extra)

            relay.process_request_thread(connection, address)
            relay.process_request(extra, address)
            self.assertEqual(dispatch.call_count, 2)

    def test_failed_relay_does_not_fall_back_to_direct_playback(self):
        with patch.object(backend, "read_queue", return_value=[{"id": "test-track"}]), \
                patch.object(backend, "read_session"), patch.object(backend, "ensure_mpv"), \
                patch.object(backend, "ensure_stream_proxy", side_effect=RuntimeError("relay unavailable")), \
                patch.object(backend, "mpv_command") as mpv:
            with self.assertRaisesRegex(RuntimeError, "relay unavailable"):
                backend.start_current({"index": 0})

        mpv.assert_not_called()
