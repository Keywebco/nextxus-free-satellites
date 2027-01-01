"""Regression tests for shared-memory feed edit delivery and duplicate-seq paging (Jan 1, 2027).

Commit Sentinel found after #115 that an owner edit of an entry a reader had
already received was not delivered by incremental cursor polling, and that two
rows sharing a sequence could be skipped when polling with limit 1.

Run: python3 -m unittest tests/test_hydra_memory_edit_delivery.py
Local disk backend, synthetic data, no network.
"""
import unittest

from test_hydra_memory_cursor_update import A, B, Disk, m

ANON = {"role": "public", "unit_id": "anonymous", "authenticated": False}
C = {"role": "customer", "unit_id": "synthetic-c", "authenticated": True}
TS_X = "2026-12-30T10:00:00+00:00"
TS_Y = "2026-12-30T11:00:00+00:00"
INTERNAL = ("seq", "change_seq", "revs")


def legacy(cursor):
    """Old-style cursor recorded_at|entry_id, as issued before this fix or rebuilt by a caller."""
    return "|".join(str(cursor).split("|")[:2])


def poll(s, unit, cursor, limit=20, rebuild_legacy=False, rounds=15):
    seen = []
    for _ in range(rounds):
        page = s.feed(unit, since=cursor, limit=limit)
        if not page["entries"]:
            break
        seen += [(e["entry_id"], e["proposal"]) for e in page["entries"]]
        nxt = legacy(page["next_cursor"]) if rebuild_legacy else page["next_cursor"]
        if nxt == cursor:
            break
        cursor = nxt
    return seen, cursor


def rows(d):
    return {e["entry_id"]: e for e in d.get_json(m.INDEX_PATH)["entries"]}


class EditDeliveryTests(unittest.TestCase):
    def setup_xy(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"entry_id": "x", "proposal": "original", "visibility": "public", "recorded_at": TS_X})
        s.write_entry(B, {"entry_id": "y", "proposal": "y", "visibility": "public", "recorded_at": TS_Y})
        return d, s, s.feed(A)["next_cursor"]

    def test_edit_with_new_recorded_at_reaches_incremental_reader_once(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public"})
        seen, end = poll(s, A, cur)
        self.assertEqual(seen, [("x", "edited")])
        self.assertEqual(poll(s, A, end)[0], [])
        self.assertEqual(rows(d)["x"]["seq"], 1, "owner update still keeps the original seq")

    def test_edit_with_same_recorded_at_reaches_incremental_reader_once(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public", "recorded_at": TS_X})
        seen, end = poll(s, A, cur)
        self.assertEqual(seen, [("x", "edited")])
        self.assertEqual(poll(s, A, end)[0], [])

    def test_edit_with_older_recorded_at_reaches_incremental_reader(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public",
                          "recorded_at": "2020-01-01T00:00:00+00:00"})
        self.assertEqual(poll(s, A, cur)[0], [("x", "edited")])

    def test_cursor_at_edited_entry_itself_gets_edit_and_later_write(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"entry_id": "x", "proposal": "original", "visibility": "public", "recorded_at": TS_X})
        cur = s.feed(A)["next_cursor"]
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public", "recorded_at": TS_X})
        s.write_entry(B, {"entry_id": "z", "proposal": "z", "visibility": "public"})
        seen, end = poll(s, A, cur, limit=1)
        self.assertEqual(seen, [("x", "edited"), ("z", "z")])
        self.assertEqual(poll(s, A, end)[0], [])

    def test_two_edits_each_delivered_once(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edit 1", "visibility": "public"})
        seen1, cur1 = poll(s, A, cur)
        s.write_entry(A, {"entry_id": "x", "proposal": "edit 2", "visibility": "public"})
        seen2, cur2 = poll(s, A, cur1)
        self.assertEqual(seen1, [("x", "edit 1")])
        self.assertEqual(seen2, [("x", "edit 2")])
        self.assertEqual(poll(s, A, cur2)[0], [])

    def test_edit_and_new_entries_paged_limit_1_no_skips_no_duplicates(self):
        d, s, cur = self.setup_xy()
        s.write_entry(B, {"entry_id": "z", "proposal": "z", "visibility": "public"})
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public"})
        s.write_entry(A, {"entry_id": "late", "proposal": "backdated", "visibility": "public",
                          "recorded_at": "2020-01-01T00:00:00+00:00"})
        seen, end = poll(s, A, cur, limit=1)
        self.assertEqual([e for e, _ in seen], ["z", "x", "late"])
        self.assertEqual(poll(s, A, end)[0], [])

    def test_old_style_cursor_gets_edit_when_recorded_at_changes(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public"})
        seen, _ = poll(s, A, legacy(cur), rebuild_legacy=True)
        self.assertEqual(seen, [("x", "edited")])

    def test_old_style_cursor_gets_same_recorded_at_edit_of_earlier_entry(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public", "recorded_at": TS_X})
        seen, _ = poll(s, A, legacy(cur), rebuild_legacy=True)
        self.assertEqual(seen, [("x", "edited")])

    def test_old_style_cursor_taken_after_edit_does_not_repeat_it(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"entry_id": "x", "proposal": "original", "visibility": "public", "recorded_at": TS_X})
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public"})
        cur = legacy(s.feed(A)["next_cursor"])
        self.assertEqual(poll(s, A, cur, rebuild_legacy=True)[0], [])

    def test_rows_written_before_change_tracking_still_deliver_edits(self):
        d = Disk()
        s = m.MemoryService(d)
        d.put_json(m.INDEX_PATH, {"entries": [
            {"entry_id": "x", "recorded_at": TS_X, "proposal": "original", "visibility": "public",
             "unit_id": A["unit_id"], "role": "customer", "seq": 1},
            {"entry_id": "y", "recorded_at": TS_Y, "proposal": "y", "visibility": "public",
             "unit_id": B["unit_id"], "role": "customer", "seq": 2}], "updated_at": None})
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public"})
        self.assertEqual(poll(s, A, TS_Y + "|y")[0], [("x", "edited")])

    def test_edit_respects_visibility(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"entry_id": "pub", "proposal": "pub", "visibility": "public", "recorded_at": TS_X})
        s.write_entry(B, {"entry_id": "b-private", "proposal": "secret v1", "visibility": "private"})
        anon_cur = s.feed(ANON)["next_cursor"]
        c_cur = s.feed(C)["next_cursor"]
        owner_cur = s.feed(B)["next_cursor"]
        s.write_entry(B, {"entry_id": "b-private", "proposal": "secret v2", "visibility": "private"})
        self.assertEqual(poll(s, ANON, anon_cur)[0], [])
        self.assertEqual(poll(s, C, c_cur)[0], [])
        self.assertEqual(poll(s, B, owner_cur)[0], [("b-private", "secret v2")])
        # An edit that makes an entry private removes it from other readers.
        s.write_entry(A, {"entry_id": "pub", "proposal": "now private", "visibility": "private"})
        self.assertEqual(poll(s, ANON, anon_cur)[0], [])

    def test_internal_fields_hidden_from_feed_and_recall(self):
        d, s, cur = self.setup_xy()
        s.write_entry(A, {"entry_id": "x", "proposal": "edited", "visibility": "public", "question": "edited?"})
        for page in (s.feed(A), s.feed(A, since=cur), s.recall(A, "edited")):
            for e in page["entries"]:
                for k in INTERNAL:
                    self.assertNotIn(k, e)
        stored = rows(d)["x"]
        self.assertIsInstance(stored["change_seq"], int)
        self.assertLessEqual(len(stored["revs"]), m.MAX_REVISIONS)


class DuplicateSequenceTests(unittest.TestCase):
    def setup_dup(self):
        d = Disk()
        s = m.MemoryService(d)
        s.write_entry(A, {"entry_id": "base", "proposal": "base", "visibility": "public"})
        cur = s.feed(A)["next_cursor"]
        idx = d.get_json(m.INDEX_PATH)
        for eid in ("slow-1", "fast-2"):
            idx["entries"].append({"entry_id": eid, "mind_id": "hydra-source",
                                   "recorded_at": "2026-12-31T00:00:00+00:00", "visibility": "public",
                                   "unit_id": B["unit_id"], "role": "customer", "question": "",
                                   "proposal": eid, "provider": "", "content_hash": "", "seq": 2})
        d.put_json(m.INDEX_PATH, idx)
        return d, s, cur

    def test_duplicate_seq_limit_1_delivers_both(self):
        d, s, cur = self.setup_dup()
        seen, end = poll(s, A, cur, limit=1)
        self.assertEqual(sorted(e for e, _ in seen), ["fast-2", "slow-1"])
        self.assertEqual(poll(s, A, end)[0], [])

    def test_duplicate_seq_limit_1_with_old_style_cursor(self):
        d, s, cur = self.setup_dup()
        seen, _ = poll(s, A, legacy(cur), limit=1)
        self.assertEqual(sorted(e for e, _ in seen), ["fast-2", "slow-1"])

    def test_duplicate_seq_limit_20_delivers_both(self):
        d, s, cur = self.setup_dup()
        seen, _ = poll(s, A, cur, limit=20)
        self.assertEqual(sorted(e for e, _ in seen), ["fast-2", "slow-1"])


if __name__ == "__main__":
    unittest.main()
