"""Regression tests for preserving unreadable or unsupported daily history."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats import store


class RecoveryGuardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "usage.json"

    def test_refuse_save_and_reset_without_touching_original(self):
        future = json.dumps({"version": store.FORMAT_VERSION + 1, "buckets": {},
                             "event_checkpoint": "untrusted"}).encode()
        for original, reason in [(b"", "invalid"), (b"{truncated", "invalid"),
                                 (b"\xff", "invalid"), (b"[]", "invalid"),
                                 (b'{}', "invalid"), (b'{"buckets":[]}', "invalid"),
                                 (b'{"buckets":{"plugin":false}}', "invalid"),
                                 (b'{"version":"2","buckets":{}}', "invalid"),
                                 (future, "future_version")]:
            with self.subTest(original=original):
                self.path.write_bytes(original)
                for replacement in ({"p": {}}, {}):
                    self.assertFalse(store.save(self.path, replacement))
                    self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(store.load_history(self.path).read_only_reason, reason)
                self.assertEqual(store.load(self.path), {})
                self.assertEqual(store.load_checkpoint(self.path), "")

    def test_missing_and_valid_empty_histories_remain_writable(self):
        for envelope in (None, {"buckets": {}}, {"version": 0, "buckets": {}},
                         {"version": store.FORMAT_VERSION, "buckets": {}, "event_checkpoint": "proof"}):
            with self.subTest(envelope=envelope):
                if envelope is not None:
                    self.path.write_text(json.dumps(envelope), encoding="utf-8")
                history = store.load_history(self.path)
                self.assertFalse(history.read_only_reason)
                self.assertEqual(history.buckets, {})
                self.assertEqual(history.checkpoint, (envelope or {}).get("event_checkpoint", ""))
                self.assertTrue(store.save(self.path, {"p": {}}, "next"))
                self.assertEqual(store.load(self.path), {"p": {}})
                self.assertEqual(store.load_checkpoint(self.path), "next")
                self.assertTrue(store.save(self.path, {}))

    def test_recheck_target_when_saving_after_valid_load(self):
        self.assertTrue(store.save(self.path, {"p": {}}))
        baseline = store.load_history(self.path)
        self.assertFalse(baseline.read_only_reason)
        original = b'{"version":10,"buckets":{},"event_checkpoint":"new-format"}'
        self.path.write_bytes(original)
        self.assertFalse(store.save(self.path, baseline.buckets, baseline.checkpoint))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_unreadable_is_not_missing(self):
        self.path.write_bytes(b"original")
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertFalse(store.save(self.path, {}))
            self.assertEqual(store.load_history(self.path).read_only_reason, "unreadable")
        self.assertEqual(self.path.read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
