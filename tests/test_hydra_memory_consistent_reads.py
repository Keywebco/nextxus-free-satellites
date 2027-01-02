"""Regression tests for stale CDN-cached blob reads (Jan 2, 2027).

Python SDK 0.13.8 get_blob() has no use_cache option, so the previous
use_cache=False call fell back to cached reads. These tests simulate a CDN
that keeps serving the previous version of an overwritten or deleted blob,
and check that BlobBackend reads the current version.

Run: python3 -m unittest tests/test_hydra_memory_consistent_reads.py
No network and no production data.
"""
import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hydra_memory", Path(__file__).resolve().parent.parent / "api" / "hydra-memory.py")
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

HOST = "https://store123.private.blob.vercel-storage.com/"


class NotFound(Exception):
    pass
NotFound.__name__ = "BlobNotFoundError"


class FakeBlob:
    """Origin store plus a CDN cache that keeps the first version it saw."""

    def __init__(self):
        self.origin = {}
        self.cdn = {}
        self.calls = []

    def put(self, path, obj):
        self.origin[path] = json.dumps(obj).encode()

    def delete(self, path):
        self.origin.pop(path, None)

    async def get_blob(self, target, *, access):
        # Same signature as SDK 0.13.8: no use_cache keyword.
        self.calls.append(target)
        bypass = False
        if target.startswith("https://"):
            url, _, query = target.partition("?")
            path = url[len(HOST):]
            bypass = "cache=0" in query.split("&")
        else:
            path = target
        if bypass:
            if path not in self.origin:
                raise NotFound("404")
            body = self.origin[path]
        else:
            if path not in self.cdn:
                if path not in self.origin:
                    self.cdn[path] = None
                    raise NotFound("404")
                self.cdn[path] = self.origin[path]
            body = self.cdn[path]
            if body is None:
                raise NotFound("404")
        return types.SimpleNamespace(body=body, metadata=types.SimpleNamespace(etag=None))

    async def put_blob(self, path, body, *, access, allow_overwrite=True, content_type=None, cache_control_max_age=None):
        if not allow_overwrite and path in self.origin:
            raise Exception("blob already exists")
        self.origin[path] = body

    async def delete_blob(self, path, if_match=None):
        self.origin.pop(path, None)

    async def head_blob(self, path):
        if path not in self.origin:
            raise NotFound("404")
        return types.SimpleNamespace(url=HOST + path, etag="etag-" + str(hash(self.origin[path])))


class ConsistentReadTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeBlob()
        self.saved = {k: sys.modules.get(k) for k in ("vercel", "vercel.blob")}
        pkg = types.ModuleType("vercel")
        pkg.blob = self.fake
        sys.modules["vercel"] = pkg
        sys.modules["vercel.blob"] = self.fake
        self.backend = m.BlobBackend()

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def test_read_after_overwrite_sees_new_lock(self):
        p = m.LOCK_PATH
        self.fake.put(p, {"token": "old", "at": 1})
        self.assertEqual(self.backend.get_json(p)["token"], "old")  # caches old
        self.fake.put(p, {"token": "new", "at": 2})
        self.assertEqual(self.backend.get_json(p)["token"], "new")

    def test_read_after_delete_and_recreate_sees_new_lock(self):
        p = m.LOCK_PATH
        self.fake.put(p, {"token": "stale", "at": 1})
        self.backend.get_json(p)
        self.fake.delete(p)
        self.fake.put(p, {"token": "mine", "at": 2})
        held, etag = self.backend.get_json(p, with_etag=True)
        self.assertEqual(held["token"], "mine")
        self.assertTrue(etag)

    def test_deleted_blob_reads_as_missing_even_if_cached(self):
        p = m.LOCK_PATH
        self.fake.put(p, {"token": "x", "at": 1})
        self.backend.get_json(p)
        self.fake.delete(p)
        self.assertIsNone(self.backend.get_json(p))
        self.assertEqual(self.backend.get_json(p, with_etag=True), (None, None))

    def test_missing_blob_is_none(self):
        self.assertIsNone(self.backend.get_json("hydra-memory/nope.json"))

    def test_writer_keeps_its_lock_after_breaking_a_stale_one(self):
        # End to end through MemoryService with the real BlobBackend.
        svc = m.MemoryService(self.backend)
        p = m.LOCK_PATH
        self.fake.put(p, {"token": "dead", "at": 1})
        self.backend.get_json(p)
        token = svc._acquire_index_lock()
        self.assertTrue(svc._lock_is_mine(token))
        svc._release_index_lock(token)
        self.assertIsNone(self.backend.get_json(p))


if __name__ == "__main__":
    unittest.main()
