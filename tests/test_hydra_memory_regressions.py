"""Regression tests for Hydra shared-memory findings (synthetic test, Dec 30, 2026).

Run: python3 -m unittest tests/test_hydra_memory_regressions.py
Uses an in-memory disk backend; no network and no production data.
"""
import hashlib
import importlib.util
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hydra_memory", Path(__file__).resolve().parent.parent / "api" / "hydra-memory.py")
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class Disk:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lock = threading.Lock()

    def path(self, p):
        return self.root / hashlib.sha256(p.encode()).hexdigest()

    def get_json(self, p, *, with_etag=False):
        with self.lock:
            f = self.path(p)
            value = json.loads(f.read_text()) if f.exists() else None
            if with_etag:
                etag = hashlib.sha256(f.read_bytes()).hexdigest() if value is not None else None
                return value, etag
            return value

    def put_json(self, p, obj, *, overwrite=True):
        with self.lock:
            f = self.path(p)
            if not overwrite and f.exists():
                raise FileExistsError(p)
            f.write_text(json.dumps(obj))

    def create_json(self, p, obj):
        try:
            self.put_json(p, obj, overwrite=False)
            return True
        except FileExistsError:
            return False

    def delete(self, p, *, if_match=None):
        with self.lock:
            f = self.path(p)
            if if_match is not None:
                current = hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None
                if current != if_match:
                    return False
            if f.exists():
                f.unlink()
            return True


A = {"role": "customer", "unit_id": "synthetic-a", "authenticated": True}
B = {"role": "customer", "unit_id": "synthetic-b", "authenticated": True}
P = {"role": "public", "unit_id": "synthetic-public", "authenticated": True}
P2 = {"role": "public", "unit_id": "synthetic-public-2", "authenticated": True}
ANON = {"role": "public", "unit_id": "anonymous", "authenticated": False}


class SharedMemoryRegressions(unittest.TestCase):
    def setUp(self):
        self.d = Disk()
        self.s = m.MemoryService(self.d)

    def index_ids(self):
        return [e["entry_id"] for e in (self.d.get_json(m.INDEX_PATH) or {"entries": []})["entries"]]

    def test_concurrent_writes_keep_every_acknowledged_entry(self):
        errors = []

        def write(i):
            unit = A if i % 2 == 0 else B
            try:
                self.s.write_entry(unit, {"entry_id": f"parallel-{i:02d}", "proposal": f"parallel {i}"})
            except Exception as e:  # pragma: no cover
                errors.append(repr(e))

        threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(self.index_ids()), [f"parallel-{i:02d}" for i in range(8)])
        self.assertIsNone(self.d.get_json(m.LOCK_PATH), "lock released after writes")

    def test_other_unit_cannot_replace_entry_with_same_id(self):
        self.s.write_entry(A, {"entry_id": "shared-name", "proposal": "original a", "visibility": "private"})
        with self.assertRaises(PermissionError):
            self.s.write_entry(B, {"entry_id": "shared-name", "proposal": "replacement b", "visibility": "private"})
        stored = self.d.get_json(f"{m.PREFIX}/entries/shared-name.json")
        self.assertEqual(stored["proposal"], "original a")
        self.assertEqual([e["proposal"] for e in self.s.feed(A)["entries"]], ["original a"])
        # Same owner may still update its own entry.
        self.s.write_entry(A, {"entry_id": "shared-name", "proposal": "updated a", "visibility": "private"})
        self.assertEqual(self.d.get_json(f"{m.PREFIX}/entries/shared-name.json")["proposal"], "updated a")

    def test_public_role_owner_reads_own_private_entry_others_do_not(self):
        r = self.s.write_entry(P, {"question": "note", "proposal": "public private note", "visibility": "private"})
        self.assertEqual(r["visibility"], "private")
        self.assertEqual(len(self.s.feed(P)["entries"]), 1)
        self.assertEqual(len(self.s.recall(P, "note")["entries"]), 1)
        self.assertEqual(self.s.feed(P2)["entries"], [])
        self.assertEqual(self.s.feed(ANON)["entries"], [])
        self.assertEqual(self.s.feed(A)["entries"], [])

    def test_incremental_feed_pages_oldest_first_without_skipping(self):
        self.s.write_entry(A, {"proposal": "initial"})
        cursor = self.s.feed(A)["next_cursor"]
        for i in range(25):
            self.s.write_entry(A, {"entry_id": f"seq-{i:02d}", "proposal": f"sequential {i}"})
        seen = []
        for _ in range(10):
            page = self.s.feed(A, since=cursor, limit=20)
            if not page["entries"]:
                break
            seen.extend(e["entry_id"] for e in page["entries"])
            if page["next_cursor"] == cursor:
                break
            cursor = page["next_cursor"]
        self.assertEqual(seen, [f"seq-{i:02d}" for i in range(25)])
        # Without a cursor the feed still shows the newest entries.
        self.assertEqual(self.s.feed(A, limit=3)["entries"][-1]["entry_id"], "seq-24")

    def test_stale_lock_is_broken(self):
        self.d.put_json(m.LOCK_PATH, {"token": "dead", "at": time.time() - m.LOCK_STALE_SECONDS - 5})
        self.s.write_entry(A, {"entry_id": "after-stale", "proposal": "ok"})
        self.assertIn("after-stale", self.index_ids())

    def test_unauthenticated_write_still_rejected(self):
        with self.assertRaises(PermissionError):
            self.s.write_entry(ANON, {"proposal": "anonymous"})


if __name__ == "__main__":
    unittest.main()
