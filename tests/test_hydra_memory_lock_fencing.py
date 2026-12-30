"""Regression tests for the stale-lock follow-up and backdated cursor (Dec 30, 2026).

Run: python3 -m unittest tests/test_hydra_memory_lock_fencing.py
Local disk backend shared by separate MemoryService objects (simulated
serverless instances); the module process lock is disabled for those cases.
No network and no production data.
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

_ROOT_LOCKS = {}


class Disk:
    def __init__(self, root=None):
        self.tmp = None
        if root is None:
            self.tmp = tempfile.TemporaryDirectory()
            root = self.tmp.name
        self.root = Path(root)
        self.lock = _ROOT_LOCKS.setdefault(str(self.root), threading.Lock())
        self.versions = {}
        self.before_index_put = None
        self.before_lock_delete = None

    def path(self, p):
        return self.root / hashlib.sha256(p.encode()).hexdigest()

    def _etag(self, p):
        # Content-derived, like a real ETag, so separate Disk objects agree.
        f = self.path(p)
        return hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else "none"

    def get_json(self, p, *, with_etag=False):
        with self.lock:
            f = self.path(p)
            value = json.loads(f.read_text()) if f.exists() else None
            if with_etag:
                return value, (self._etag(p) if value is not None else None)
            return value

    def put_json(self, p, obj, *, overwrite=True):
        if p == m.INDEX_PATH and self.before_index_put:
            hook, self.before_index_put = self.before_index_put, None
            hook()
        with self.lock:
            f = self.path(p)
            if not overwrite and f.exists():
                raise FileExistsError(p)
            f.write_text(json.dumps(obj))
            self.versions[p] = self.versions.get(p, 0) + 1

    def create_json(self, p, obj):
        try:
            self.put_json(p, obj, overwrite=False)
            return True
        except FileExistsError:
            return False

    def delete(self, p, *, if_match=None):
        if p == m.LOCK_PATH and self.before_lock_delete:
            hook, self.before_lock_delete = self.before_lock_delete, None
            hook()
        with self.lock:
            if if_match is not None and self._etag(p) != if_match:
                return False
            f = self.path(p)
            if f.exists():
                f.unlink()
            self.versions[p] = self.versions.get(p, 0) + 1
            return True


A = {"role": "customer", "unit_id": "synthetic-a", "authenticated": True}
B = {"role": "customer", "unit_id": "synthetic-b", "authenticated": True}


class NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def index_ids(d):
    return [e["entry_id"] for e in (d.get_json(m.INDEX_PATH) or {"entries": []})["entries"]]


class LockFencingTests(unittest.TestCase):
    def setUp(self):
        self.real_lock = m._PROCESS_LOCK
        self.real_stale = m.LOCK_STALE_SECONDS
        m._PROCESS_LOCK = NoLock()

    def tearDown(self):
        m._PROCESS_LOCK = self.real_lock
        m.LOCK_STALE_SECONDS = self.real_stale

    def test_lock_tokens_are_unique_per_acquisition(self):
        d = Disk()
        s = m.MemoryService(d)
        tokens = set()
        for _ in range(20):
            tok = s._acquire_index_lock()
            tokens.add(tok)
            s._release_index_lock(tok)
        self.assertEqual(len(tokens), 20)
        self.assertTrue(all(len(t) >= 32 for t in tokens))

    def test_slow_holder_that_loses_lock_aborts_instead_of_overwriting(self):
        root = tempfile.mkdtemp()
        m.LOCK_STALE_SECONDS = 1
        d1, d2 = Disk(root), Disk(root)
        s1, s2 = m.MemoryService(d1), m.MemoryService(d2)
        out = {}

        def slow_pause():
            # While the slow holder is paused just before its index write,
            # its lock goes stale and a second writer takes over and writes.
            time.sleep(1.2)
            try:
                s2.write_entry(B, {"entry_id": "fast-2", "proposal": "fast"})
                out["w2"] = "ok"
            except Exception as e:
                out["w2"] = repr(e)

        real_check = s1._lock_is_mine

        def paused_check(token):
            slow_pause()
            return real_check(token)

        s1._lock_is_mine = paused_check
        try:
            s1.write_entry(A, {"entry_id": "slow-1", "proposal": "slow"})
            out["w1"] = "ok"
        except RuntimeError as e:
            out["w1"] = "aborted: " + str(e)
        self.assertEqual(out["w2"], "ok")
        self.assertTrue(out["w1"].startswith("aborted"), out)
        self.assertIn("fast-2", index_ids(Disk(root)))
        self.assertIsNone(Disk(root).get_json(m.LOCK_PATH), "second writer's lock released, slow holder did not delete it")

    def test_stale_lock_replaced_after_read_is_not_deleted(self):
        root = tempfile.mkdtemp()
        d = Disk(root)
        s = m.MemoryService(d)
        d.put_json(m.LOCK_PATH, {"token": "dead", "at": time.time() - m.LOCK_STALE_SECONDS - 5})
        replacement = {"token": "fresh-owner", "at": time.time()}

        def replace_lock():
            # Between reading the stale lock and deleting it, another writer
            # breaks it and creates its own fresh lock.
            other = Disk(root)
            other.delete(m.LOCK_PATH)
            other.put_json(m.LOCK_PATH, replacement)

        d.before_lock_delete = replace_lock
        old_wait = m.LOCK_WAIT_SECONDS
        m.LOCK_WAIT_SECONDS = 1
        try:
            with self.assertRaises(RuntimeError):
                s.write_entry(A, {"entry_id": "third", "proposal": "third"})
        finally:
            m.LOCK_WAIT_SECONDS = old_wait
        self.assertEqual(Disk(root).get_json(m.LOCK_PATH), replacement)
        self.assertNotIn("third", index_ids(Disk(root)))

    def test_unchanged_stale_lock_is_still_broken(self):
        d = Disk()
        s = m.MemoryService(d)
        d.put_json(m.LOCK_PATH, {"token": "dead", "at": time.time() - m.LOCK_STALE_SECONDS - 5})
        s.write_entry(A, {"entry_id": "after-stale", "proposal": "ok"})
        self.assertIn("after-stale", index_ids(d))
        self.assertIsNone(d.get_json(m.LOCK_PATH))

    def test_release_does_not_delete_another_owners_lock(self):
        d = Disk()
        s = m.MemoryService(d)
        tok = s._acquire_index_lock()
        other = {"token": "someone-else", "at": time.time()}
        d.delete(m.LOCK_PATH)
        d.put_json(m.LOCK_PATH, other)
        s._release_index_lock(tok)
        self.assertEqual(d.get_json(m.LOCK_PATH), other)


class BackdatedCursorTests(unittest.TestCase):
    def test_backdated_recorded_at_is_returned_by_cursor_polling(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"proposal": "initial"})
        cur = s.feed(A)["next_cursor"]
        s.write_entry(A, {"entry_id": "late-arrival", "proposal": "backdated", "recorded_at": "2020-01-01T00:00:00+00:00"})
        page = s.feed(A, since=cur, limit=20)
        self.assertEqual([e["entry_id"] for e in page["entries"]], ["late-arrival"])
        self.assertTrue(all("seq" not in e for e in page["entries"]))
        self.assertEqual(s.feed(A, since=page["next_cursor"], limit=20)["entries"], [])

    def test_legacy_index_without_seq_and_old_cursor(self):
        d = Disk()
        s = m.MemoryService(d)
        legacy = {"entries": [
            {"entry_id": "old-1", "recorded_at": "2026-12-28T10:00:00+00:00", "proposal": "one", "visibility": "customer", "unit_id": A["unit_id"], "role": "customer"},
            {"entry_id": "old-2", "recorded_at": "2026-12-28T11:00:00+00:00", "proposal": "two", "visibility": "customer", "unit_id": A["unit_id"], "role": "customer"},
        ], "updated_at": None}
        d.put_json(m.INDEX_PATH, legacy)
        cur = "2026-12-28T11:00:00+00:00|old-2"
        s.write_entry(A, {"entry_id": "new-normal", "proposal": "three"})
        s.write_entry(A, {"entry_id": "new-backdated", "proposal": "four", "recorded_at": "2026-12-27T00:00:00+00:00"})
        seen, cursor = [], cur
        for _ in range(5):
            page = s.feed(A, since=cursor, limit=1)
            if not page["entries"]:
                break
            seen += [e["entry_id"] for e in page["entries"]]
            cursor = page["next_cursor"]
        self.assertEqual(seen, ["new-normal", "new-backdated"])
        self.assertEqual([e["entry_id"] for e in s.feed(A, limit=50)["entries"]][0], "new-backdated")


if __name__ == "__main__":
    unittest.main()
