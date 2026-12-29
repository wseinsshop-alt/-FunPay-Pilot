import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pilot import release, updater
from pilot.release import Release, ReleaseError

HEAD = "a" * 40
NEW = Release(HEAD, "9.0.0")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"PILOT_DATA": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        status = patch.object(updater, "STATUS", self.root / "result")
        status.start()
        self.addCleanup(status.stop)

    def test_version_belongs_to_fetched_commit(self):
        answer = (HEAD + "\trefs/heads/main\n").encode()
        with patch.object(
            release,
            "git",
            side_effect=[answer, b"", b"", HEAD.encode(), b'VERSION = __version__ = "9.0.0"\n'],
        ) as calls:
            self.assertEqual(release.latest_release(), NEW)
            self.assertIn(release.REPOSITORY, calls.call_args_list[0].args)
            self.assertEqual(calls.call_args_list[-1].args[-1], HEAD + ":pilot/__init__.py")

    def test_changed_main_and_offline(self):
        for bad in (b"{}", b"fake\trefs/heads/main\n", (HEAD + "\trefs/heads/other\n").encode()):
            with patch.object(release, "git", return_value=bad), self.assertRaises(ReleaseError):
                release.latest_release()
        with patch.object(release, "main_ref", return_value="b" * 40), self.assertRaises(ReleaseError):
            release.fetch_release(self.root, expected=NEW)
        with (
            patch.object(release, "main_ref", return_value=HEAD),
            patch.object(release, "git", side_effect=[b"", b"", b"b" * 40]),
            self.assertRaises(ReleaseError),
        ):
            release.latest_release()
        with patch("subprocess.run", side_effect=OSError("internal")), self.assertRaises(ReleaseError):
            release.latest_release()

    def test_only_stable_versions(self):
        for v in ("1.2b3", "v1.2.3", "1.2.3rc1", "01.2.3", None, True):
            with self.assertRaises(ValueError):
                release.version_tuple(v)
        with self.assertRaises(ValueError):
            updater.verify_target(Release(HEAD, updater.__version__))
        with self.assertRaises(ValueError):
            Release("https://example.invalid", "1.2.3")
        with self.assertRaises(ReleaseError):
            release.parse_version(b"__version__ = '4.3.2'\n")

    @patch.object(updater, "COMMIT", "b" * 40)
    def test_request_pins_commit_and_service_result(self):
        ident = updater.request_update(NEW)
        self.assertTrue(ident)
        self.assertFalse(updater.request_update(NEW))
        request = json.loads((self.root / "update.request").read_text())
        self.assertEqual(request["id"], ident)
        self.assertEqual(request["commit"], HEAD)
        self.assertEqual(request["version"], "9.0.0")
        self.assertNotIn("url", request)
        updater.STATUS.write_text(json.dumps({**request, "state": "ok", "message": "done"}))
        self.assertEqual(updater.result()["state"], "failed")
        with patch.object(updater, "COMMIT", HEAD), patch.object(updater, "__version__", "9.0.0"):
            self.assertEqual(updater.status(), "done")
