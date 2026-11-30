"""Tests for lookout.jsonfile."""

import json
import stat
import tempfile
import unittest
from pathlib import Path

from lookout import jsonfile


class SaveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "state.json"

    def mode(self):
        return stat.S_IMODE(self.path.stat().st_mode)

    def test_a_private_file_stays_private_when_rewritten(self):
        jsonfile.save(self.path, {"cookie": "a"}, mode=0o600)
        self.assertEqual(self.mode(), 0o600)
        jsonfile.save(self.path, {"cookie": "b"})
        self.assertEqual(self.mode(), 0o600)
        self.assertEqual(jsonfile.load(self.path), {"cookie": "b"})

    def test_a_new_file_is_readable_by_others_like_any_other_file(self):
        jsonfile.save(self.dir / "new" / "out.json", [1, 2])
        self.assertEqual(stat.S_IMODE((self.dir / "new" / "out.json").stat().st_mode), 0o644)

    def test_a_failed_write_keeps_the_old_file_and_leaves_no_temp_file(self):
        jsonfile.save(self.path, {"ok": True})
        with self.assertRaises(TypeError):
            jsonfile.save(self.path, {"bad": object()})
        self.assertEqual(json.loads(self.path.read_text()), {"ok": True})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["state.json"])

    def test_formats_match_what_each_caller_wrote_before(self):
        jsonfile.save(self.path, {"b": 1, "a": [1, 2]}, indent=None)
        self.assertEqual(self.path.read_text(), '{"a": [1, 2], "b": 1}\n')
        jsonfile.save(self.path, {"b": "é"}, sort_keys=False, ensure_ascii=False)
        self.assertEqual(self.path.read_text(), '{\n  "b": "é"\n}\n')


if __name__ == "__main__":
    unittest.main()
