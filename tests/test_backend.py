import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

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
