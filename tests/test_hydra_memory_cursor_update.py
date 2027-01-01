"""Regression tests for the #113 cursor-update regression and the no-ETag lock fallback (Dec 31, 2026).

Run: python3 -m unittest tests/test_hydra_memory_cursor_update.py
Local disk backend, synthetic data, no network.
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
    """etag=True mimics Vercel Blob with ETags; etag=False exposes no ETag at all."""

    def __init__(self, etag=True):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lock = threading.Lock()
        self.etag = etag
        self.before_lock_delete = None
        self.unconditional_lock_deletes = 0

    def path(self, p):
        return self.root / hashlib.sha256(p.encode()).hexdigest()

    def _hash(self, p):
        f = self.path(p)
        return hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None

    def get_json(self, p, *, with_etag=False):
        with self.lock:
            f = self.path(p)
            value = json.loads(f.read_text()) if f.exists() else None
            if with_etag:
                return value, (self._hash(p) if self.etag else None)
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
        if p == m.LOCK_PATH and self.before_lock_delete:
            hook, self.before_lock_delete = self.before_lock_delete, None
            hook()
        with self.lock:
            f = self.path(p)
            if if_match is not None:
                if not self.etag or self._hash(p) != if_match:
                    return False
            elif p == m.LOCK_PATH:
                self.unconditional_lock_deletes += 1
            if f.exists():
                f.unlink()
            return True


A = {"role": "customer", "unit_id": "synthetic-a", "authenticated": True}
B = {"role": "customer", "unit_id": "synthetic-b", "authenticated": True}
TS = "2026-12-30T10:00:00+00:00"


def poll_all(s, unit, cursor, limit=10):
    seen = []
    for _ in range(10):
        page = s.feed(unit, since=cursor, limit=limit)
        if not page["entries"]:
            break
        seen += [e["entry_id"] for e in page["entries"]]
        if page["next_cursor"] == cursor:
            break
        cursor = page["next_cursor"]
    return seen


def poll_cursor(s, unit, cursor, limit=10):
    for _ in range(10):
        page = s.feed(unit, since=cursor, limit=limit)
        if not page["entries"] or page["next_cursor"] == cursor:
            break
        cursor = page["next_cursor"]
    return cursor


def seqs(d):
    return {e["entry_id"]: e.get("seq") for e in d.get_json(m.INDEX_PATH)["entries"]}


class CursorUpdateTests(unittest.TestCase):
    def scenario(self, update_recorded_at):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"entry_id": "x", "proposal": "x v1", "visibility": "public", "recorded_at": TS})
        cur = s.feed(A)["next_cursor"]
        self.assertEqual(cur, TS + "|x|c1")  # cursor carries the change position
        s.write_entry(B, {"entry_id": "y", "proposal": "y", "visibility": "public", "recorded_at": "2026-12-30T10:01:00+00:00"})
        upd = {"entry_id": "x", "proposal": "x v2", "visibility": "public"}
        if update_recorded_at:
            upd["recorded_at"] = update_recorded_at
        s.write_entry(A, upd)
        s.write_entry(B, {"entry_id": "z", "proposal": "z", "visibility": "public", "recorded_at": "2026-12-30T10:02:00+00:00"})
        return d, s, cur

    def check(self, update_recorded_at):
        d, s, cur = self.scenario(update_recorded_at)
        seen = poll_all(s, A, cur)
        self.assertEqual(seqs(d)["x"], 1, "owner update keeps the original seq")
        self.assertIn("y", seen, "y must not be skipped")
        self.assertIn("z", seen)
        self.assertEqual(len(seen), len(set(seen)), f"duplicates: {seen}")
        # Jan 1, 2027 fix: the edit of x, which this reader already received,
        # is now delivered incrementally too, exactly once.
        self.assertEqual(sorted(seen), ["x", "y", "z"])
        rows = [e for e in d.get_json(m.INDEX_PATH)["entries"] if e["entry_id"] == "x"]
        self.assertEqual(len(rows), 1)
        end = poll_cursor(s, A, cur)
        self.assertEqual(s.feed(A, since=end, limit=10)["entries"], [], "edit delivered once")
        self.assertEqual(rows[0]["proposal"], "x v2")

    def test_update_cursor_entry_same_recorded_at(self):
        self.check(TS)

    def test_update_cursor_entry_new_recorded_at(self):
        self.check(None)  # default: current time

    def test_update_cursor_entry_older_recorded_at(self):
        self.check("2026-12-29T00:00:00+00:00")

    def test_update_cursor_entry_paged_limit_1(self):
        d, s, cur = self.scenario(None)
        seen = poll_all(s, A, cur, limit=1)
        # Jan 1, 2027 fix: the edit of x, which this reader already received,
        # is now delivered incrementally too, exactly once.
        self.assertEqual(sorted(seen), ["x", "y", "z"])
        self.assertEqual(len(seen), len(set(seen)))

    def test_backdated_new_entry_still_delivered(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"proposal": "initial"})
        cur = s.feed(A)["next_cursor"]
        s.write_entry(A, {"entry_id": "late-arrival", "proposal": "backdated", "recorded_at": "2020-01-01T00:00:00+00:00"})
        self.assertEqual(poll_all(s, A, cur), ["late-arrival"])


class NoEtagFallbackTests(unittest.TestCase):
    def setUp(self):
        self.old_wait = m.LOCK_WAIT_SECONDS
        m.LOCK_WAIT_SECONDS = 1

    def tearDown(self):
        m.LOCK_WAIT_SECONDS = self.old_wait

    def test_no_etag_stale_lock_replaced_before_reread_is_kept(self):
        d = Disk(etag=False)
        s = m.MemoryService(d)
        d.put_json(m.LOCK_PATH, {"token": "dead", "at": time.time() - m.LOCK_STALE_SECONDS - 5})
        replacement = {"token": "fresh-owner", "at": time.time()}
        real_get = d.get_json
        state = {"reads": 0}

        def get_json(pth, *, with_etag=False):
            if pth == m.LOCK_PATH:
                state["reads"] += 1
                if state["reads"] == 2:
                    # Another writer replaces the stale lock before the fallback re-read.
                    d.put_json(m.LOCK_PATH, replacement)
            return real_get(pth, with_etag=with_etag)

        d.get_json = get_json
        with self.assertRaises(RuntimeError):
            s.write_entry(A, {"entry_id": "third", "proposal": "third"})
        self.assertEqual(real_get(m.LOCK_PATH), replacement)
        self.assertEqual(d.unconditional_lock_deletes, 0)

    def test_no_etag_release_keeps_another_owners_lock(self):
        d = Disk(etag=False)
        s = m.MemoryService(d)
        tok = s._acquire_index_lock()
        other = {"token": "someone-else", "at": time.time()}
        d.delete(m.LOCK_PATH)
        d.put_json(m.LOCK_PATH, other)
        d.unconditional_lock_deletes = 0
        s._release_index_lock(tok)
        self.assertEqual(d.get_json(m.LOCK_PATH), other)
        self.assertEqual(d.unconditional_lock_deletes, 0)

    def test_no_etag_unchanged_stale_lock_is_broken(self):
        d = Disk(etag=False)
        s = m.MemoryService(d)
        d.put_json(m.LOCK_PATH, {"token": "dead", "at": time.time() - m.LOCK_STALE_SECONDS - 5})
        s.write_entry(A, {"entry_id": "after-stale", "proposal": "ok"})
        ids = [e["entry_id"] for e in d.get_json(m.INDEX_PATH)["entries"]]
        self.assertIn("after-stale", ids)
        self.assertIsNone(d.get_json(m.LOCK_PATH))

    def test_compare_delete_backend_matches_token(self):
        class CompareDisk(Disk):
            def compare_delete(self, p, token):
                with self.lock:
                    f = self.path(p)
                    current = json.loads(f.read_text()) if f.exists() else None
                    if not isinstance(current, dict) or current.get("token") != token:
                        return False
                    f.unlink()
                    return True

        d = CompareDisk(etag=False)
        s = m.MemoryService(d)
        d.put_json(m.LOCK_PATH, {"token": "dead", "at": time.time() - m.LOCK_STALE_SECONDS - 5})
        s.write_entry(A, {"entry_id": "after-stale", "proposal": "ok"})
        ids = [e["entry_id"] for e in d.get_json(m.INDEX_PATH)["entries"]]
        self.assertIn("after-stale", ids)
        self.assertIsNone(d.get_json(m.LOCK_PATH))
        self.assertEqual(d.unconditional_lock_deletes, 0)


if __name__ == "__main__":
    unittest.main()
