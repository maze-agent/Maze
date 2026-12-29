import json
import mmap
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from maze.core.scheduler import prefetch_io as io


@unittest.skipUnless(hasattr(os, "preadv") and hasattr(os, "O_NOFOLLOW"), "requires POSIX file IO")
class PrefetchIOTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "models"
        self.model = self.root / "org" / "m"
        self.model.mkdir(parents=True)
        self.path = self.model / "model.safetensors"
        self.path.write_bytes(b"a" * mmap.PAGESIZE)
        for name, value in [("model_dir", self.root), ("_available", 1 << 30)]:
            patcher = patch.object(io, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_warm(self, name="org/m", budget=1 << 25, cancel=lambda: False):
        info = io.warm_files(name, budget, cancel)
        self.assertNotIn(str(self.root), json.dumps(info))
        return info

    def test_cold_and_hot(self):
        with patch.object(io, "_resident", side_effect=[b"\0", b"\1", b"\1"]):
            cold = self.run_warm()
            hot = self.run_warm()
        self.assertEqual((cold["status"], cold["bytes_read"]), ("warmed", mmap.PAGESIZE))
        self.assertEqual((cold["resident_before"], cold["resident_after"]), (0.0, 1.0))
        self.assertEqual((hot["status"], hot["bytes_read"]), ("cached", 0))

    def test_shards_read_only_cold_files(self):
        self.path.rename(self.model / "model-00001-of-00002.safetensors")
        self.assertEqual(self.run_warm()["status"], "skipped")
        (self.model / "model-00002-of-00002.safetensors").write_bytes(b"weights")
        with patch.object(io, "_resident", side_effect=[b"\1", b"\0", b"\1", b"\1"]):
            info = self.run_warm()
        self.assertEqual(info["total_bytes"], mmap.PAGESIZE + 7)
        self.assertEqual(info["bytes_read"], 7)

    def test_cancel_between_reads(self):
        with self.path.open("wb") as handle:
            handle.truncate(2 * io._CHUNK)
        with patch.object(io, "_resident", return_value=None):
            flag = iter([False, False, True])
            result = self.run_warm(cancel=lambda: next(flag))
        self.assertEqual((result["status"], result["bytes_read"]), ("cancelled", io._CHUNK))

    def test_skip_under_pressure_or_budget(self):
        self.assertEqual(self.run_warm(budget=mmap.PAGESIZE - 1)["status"], "skipped")
        with patch.object(io, "_available", return_value=0), patch.object(io, "_resident", return_value=None):
            self.assertEqual(self.run_warm()["status"], "skipped")

    def test_traversal_and_nonregular_files(self):
        (self.root / "link").symlink_to(self.model, target_is_directory=True)
        for name in ("", ".", "link", "../models/org/m", str(self.model), "absent"):
            self.assertEqual(self.run_warm(name)["bytes_read"], 0)
        self.path.rename(self.model / "test")
        self.path.symlink_to(self.model / "test")
        self.assertEqual(self.run_warm()["status"], "skipped")
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertEqual(self.run_warm()["status"], "skipped")

    def test_uncached_mount_stops_after_probe(self):
        with self.path.open("wb") as handle:
            handle.truncate(2 * io._CHUNK)
        with patch.object(io, "_resident", return_value=bytes(2 * io._CHUNK // mmap.PAGESIZE)):
            result = self.run_warm()
        self.assertEqual((result["status"], result["bytes_read"]), ("uncached", io._CHUNK))

    def test_advisory_failure(self):
        with patch.object(io, "_resident", return_value=None), patch.object(os, "preadv", side_effect=OSError):
            self.assertEqual(self.run_warm()["status"], "error")
