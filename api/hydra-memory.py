"""Hydra durable shared-memory service (phase 2, Dec 28, 2026).

One shared memory for the Federation, stored durably in a private Vercel
Blob store (Hobby free tier: 1 GB storage, 10k simple + 2k advanced ops/mo).
Hydra controls access; the live-feed switch is per unit. Identity is
authenticated: each unit enrolls once and receives a bearer token; only the
token's SHA-256 hash is stored. Public/customer/education units may
self-enroll; federation/roger units are bootstrap-only (env
HYDRA_BOOTSTRAP_UNITS_JSON with token hashes) so nobody can mint authority.
Private entries are readable only by their owning authenticated unit.

execution_allowed is always false: Hydra proposes, humans/systems with
authority decide. That limit is about acting in the world, not about
whether Hydra is operational. She is operational front and back end.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

ROLES = ("public", "customer", "education", "federation", "roger")
ENROLLABLE = ("public", "customer", "education")
VISIBILITIES = ("public", "education", "federation", "customer", "private")
_READ = {
    "public": {"public"},
    "customer": {"public", "customer", "private"},
    "education": {"public", "education", "federation", "private"},
    "federation": {"public", "education", "federation", "private"},
    "roger": {"public", "education", "federation", "customer", "private"},
}
_WRITE = {
    "public": {"public", "private"},
    "customer": {"customer", "public", "private"},
    "education": {"education", "public", "private"},
    "federation": {"federation", "education", "public", "private"},
    "roger": {"federation", "education", "public", "customer", "private"},
}
_DEFAULT_WRITE = {
    "public": "public", "customer": "customer", "education": "education",
    "federation": "federation", "roger": "federation",
}
PREFIX = "hydra-memory"
INDEX_PATH = f"{PREFIX}/index.json"
MAX_BODY = 64 * 1024
MAX_INDEX_ENTRIES = 5000
DAILY_WRITE_CAP = 100
_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,79}$")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BlobBackend:
    """Private Vercel Blob storage via the official Python SDK."""

    def _run(self, coro):
        return asyncio.run(coro)

    def get_json(self, path):
        from vercel import blob

        async def _get():
            try:
                # Consistent read: memory must reflect the latest write,
                # not a CDN-cached index (measured Dec 28: feed lagged).
                try:
                    result = await blob.get_blob(path, access="private",
                                                 use_cache=False)
                except TypeError:
                    result = await blob.get_blob(path, access="private")
            except Exception as e:  # BlobNotFoundError and friends
                if "not" in type(e).__name__.lower() or "404" in str(e):
                    return None
                raise
            return json.loads(result.body.decode("utf-8"))

        return self._run(_get())

    def put_json(self, path, obj, *, overwrite=True):
        from vercel import blob

        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")

        async def _put():
            return await blob.put_blob(
                path, body, access="private", allow_overwrite=overwrite,
                content_type="application/json", cache_control_max_age=60,
            )

        return self._run(_put())

    def create_json(self, path, obj) -> bool:
        """Create only if absent. Returns False when the path already exists."""
        try:
            self.put_json(path, obj, overwrite=False)
            return True
        except Exception as e:
            name = type(e).__name__.lower()
            if "exist" in name or "precondition" in name or "already" in str(e).lower():
                return False
            raise

    def delete(self, path) -> None:
        from vercel import blob

        self._run(blob.delete_blob(path))


LOCK_PATH = f"{PREFIX}/index.lock"
LOCK_STALE_SECONDS = 30
LOCK_WAIT_SECONDS = 10
_PROCESS_LOCK = threading.Lock()


class MemoryService:
    def __init__(self, backend=None):
        self.backend = backend or BlobBackend()

    # -- identity ---------------------------------------------------------
    def _bootstrap_units(self):
        raw = os.environ.get("HYDRA_BOOTSTRAP_UNITS_JSON") or "[]"
        try:
            units = json.loads(raw)
        except ValueError:
            return []
        return units if isinstance(units, list) else []

    def enroll(self, role, unit_id):
        role = str(role or "").strip().lower()
        unit_id = str(unit_id or "").strip()
        if role not in ROLES:
            raise ValueError("unknown role")
        if role not in ENROLLABLE:
            raise ValueError(
                f"{role} units are bootstrap-only; self-enrollment cannot mint authority")
        if not _UNIT_RE.match(unit_id):
            raise ValueError("unit_id must be 1-80 chars: letters, digits, _ . : @ / -")
        name_path = f"{PREFIX}/units/by-name/{_sha(role + ':' + unit_id)}.json"
        if self.backend.get_json(name_path) is not None:
            raise ValueError("unit already enrolled; use its token or choose another unit name")
        token = "hydra_" + secrets.token_urlsafe(32)
        record = {"role": role, "unit_id": unit_id, "created_at": _now(),
                  "token_sha256": _sha(token), "disabled": False}
        self.backend.put_json(name_path, record, overwrite=False)
        self.backend.put_json(
            f"{PREFIX}/units/by-token/{record['token_sha256']}.json", record)
        return {"ok": True, "role": role, "unit_id": unit_id, "token": token,
                "authenticated": True, "durable": True,
                "note": "store this token securely; it is shown once and only "
                        "its hash is kept. It proves this unit's identity."}

    def authenticate(self, token):
        """Return unit record or None. No token = anonymous public."""
        if not token:
            return {"role": "public", "unit_id": "anonymous", "authenticated": False}
        digest = _sha(token)
        for unit in self._bootstrap_units():
            if hmac.compare_digest(str(unit.get("token_sha256") or ""), digest):
                return {"role": unit["role"], "unit_id": unit["unit_id"],
                        "authenticated": True}
        record = self.backend.get_json(f"{PREFIX}/units/by-token/{digest}.json")
        if not record or record.get("disabled"):
            return None
        return {"role": record["role"], "unit_id": record["unit_id"],
                "authenticated": True}

    # -- entries ----------------------------------------------------------
    def _index(self):
        index = self.backend.get_json(INDEX_PATH)
        if not isinstance(index, dict) or not isinstance(index.get("entries"), list):
            return {"entries": [], "updated_at": None}
        return index

    # -- index write lock ---------------------------------------------------
    # The index is one JSON blob rewritten read-modify-write. Without a lock,
    # two overlapping writes both read the same index and the later put drops
    # the earlier write's index row (synthetic test, Dec 30). A lock blob
    # created with overwrite disabled serializes index updates across
    # serverless instances; a process lock covers threads in one instance.
    def _acquire_index_lock(self) -> str:
        token = secrets.token_hex(8)
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            if self.backend.create_json(LOCK_PATH, {"token": token, "at": time.time()}):
                return token
            held = self.backend.get_json(LOCK_PATH)
            if isinstance(held, dict) and time.time() - float(held.get("at") or 0) > LOCK_STALE_SECONDS:
                try:
                    self.backend.delete(LOCK_PATH)
                except Exception:
                    pass
                continue
            if time.monotonic() > deadline:
                raise RuntimeError("shared memory is busy; retry the write")
            time.sleep(0.15)

    def _release_index_lock(self, token) -> None:
        held = self.backend.get_json(LOCK_PATH)
        if isinstance(held, dict) and held.get("token") == token:
            self.backend.delete(LOCK_PATH)

    @staticmethod
    def can_read(entry, unit):
        visibility = entry.get("visibility") or "federation"
        if visibility == "private":
            # Private entries are readable only by their owning authenticated
            # unit, whatever its role (public-role owners included).
            return bool(unit.get("authenticated")) \
                and entry.get("unit_id") == unit["unit_id"] \
                and entry.get("role") == unit["role"]
        if visibility not in _READ.get(unit["role"], {"public"}):
            return False
        if visibility in ("customer", "private"):
            if unit["role"] == "roger" and visibility == "customer":
                return True
            return (entry.get("unit_id") == unit["unit_id"]
                    and entry.get("role") == unit["role"]
                    and unit.get("authenticated"))
        return True

    def write_entry(self, unit, raw):
        if not unit.get("authenticated"):
            raise PermissionError("durable writes require an enrolled unit token")
        with _PROCESS_LOCK:
            token = self._acquire_index_lock()
            try:
                return self._write_entry_locked(unit, raw)
            finally:
                self._release_index_lock(token)

    def _write_entry_locked(self, unit, raw):
        index = self._index()
        today = _now()[:10]
        mine_today = sum(
            1 for e in index["entries"]
            if e.get("unit_id") == unit["unit_id"] and e.get("role") == unit["role"]
            and str(e.get("recorded_at") or "")[:10] == today)
        if mine_today >= DAILY_WRITE_CAP:
            raise PermissionError("daily write cap reached for this unit")
        wanted = str(raw.get("visibility") or "").strip().lower()
        visibility = wanted if wanted in _WRITE[unit["role"]] else _DEFAULT_WRITE[unit["role"]]
        entry_id = re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("entry_id") or ""))[:64]
        if not entry_id:
            entry_id = "ent-" + secrets.token_hex(6)
        entry = {
            "entry_id": entry_id,
            "mind_id": str(raw.get("mind_id") or "hydra-source")[:80],
            "recorded_at": str(raw.get("recorded_at") or _now())[:40],
            "visibility": visibility,
            "unit_id": unit["unit_id"],
            "role": unit["role"],
            "question": str(raw.get("question") or "")[:500],
            "proposal": str(raw.get("proposal") or "")[:4000],
            "provider": str(raw.get("provider") or "")[:80],
            "content_hash": str(raw.get("content_hash") or "")[:128],
        }
        if not entry["question"] and not entry["proposal"]:
            raise ValueError("empty entry")
        entry_path = f"{PREFIX}/entries/{entry_id}.json"
        existing = self.backend.get_json(entry_path)
        if isinstance(existing, dict) and (
                existing.get("unit_id") != unit["unit_id"]
                or existing.get("role") != unit["role"]):
            raise PermissionError("entry_id already belongs to another unit")
        self.backend.put_json(entry_path, entry)
        index["entries"] = [e for e in index["entries"]
                            if e.get("entry_id") != entry_id]
        index["entries"].append({**entry, "proposal": entry["proposal"][:1000]})
        index["entries"].sort(key=lambda e: (str(e.get("recorded_at") or ""),
                                             str(e.get("entry_id") or "")))
        index["entries"] = index["entries"][-MAX_INDEX_ENTRIES:]
        index["updated_at"] = _now()
        self.backend.put_json(INDEX_PATH, index)
        return {"ok": True, "entry_id": entry_id, "visibility": visibility,
                "durable": True, "authenticated": True,
                "index_entries": len(index["entries"])}

    def feed(self, unit, *, live_feed=True, since=None, limit=20):
        try:
            limit = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            limit = 20
        base = {"ok": True, "execution_allowed": False, "shared_memory": True,
                "live_feed": bool(live_feed), "role": unit["role"],
                "unit_id": unit["unit_id"],
                "authenticated": bool(unit.get("authenticated")),
                "transport": "polling+durable-blob", "durable": True,
                "cost_usd": 0}
        if not live_feed:
            return {**base, "switch": "off", "entries": [], "count": 0,
                    "next_cursor": since,
                    "note": "live feed switch is off; Hydra feeds nothing"}
        readable = [e for e in self._index()["entries"] if self.can_read(e, unit)]
        if since:
            key = tuple(str(since).split("|", 1) + [""])[:2]
            readable = [e for e in readable
                        if (str(e.get("recorded_at") or ""),
                            str(e.get("entry_id") or "")) > key]
        if since:
            # Incremental poll: oldest unseen first, so a backlog larger than
            # the limit is not skipped when the cursor advances.
            page = readable[:limit]
        else:
            page = readable[-limit:]
        cursor = (f"{page[-1].get('recorded_at')}|{page[-1].get('entry_id')}"
                  if page else since)
        return {**base, "switch": "on", "entries": page, "count": len(page),
                "readable_total": len(readable), "next_cursor": cursor}

    def recall(self, unit, question, *, live_feed=True, max_entries=5):
        if not live_feed:
            return {"ok": True, "entries": [], "durable": True,
                    "authenticated": bool(unit.get("authenticated"))}
        stop = {"the", "and", "for", "with", "what", "how", "why", "are",
                "you", "your", "this", "that", "from", "into", "have",
                "has", "can", "does", "did", "hydra", "federation"}
        qwords = {w for w in re.findall(r"[a-z0-9]{3,}", str(question or "").lower())
                  if w not in stop}
        readable = [e for e in self._index()["entries"] if self.can_read(e, unit)]
        scored = []
        for idx, entry in enumerate(readable):
            words = set(re.findall(
                r"[a-z0-9]{3,}",
                f"{entry.get('question','')} {entry.get('proposal','')}".lower()))
            scored.append((len(qwords & words), idx, entry))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        chosen = [e for _, _, e in scored[:max(1, min(10, int(max_entries)))]]
        chosen.sort(key=lambda e: (str(e.get("recorded_at") or ""),
                                   str(e.get("entry_id") or "")))
        return {"ok": True, "entries": chosen, "durable": True,
                "authenticated": bool(unit.get("authenticated")),
                "role": unit["role"], "unit_id": unit["unit_id"]}

    def health(self):
        return {"ok": True, "service": "nhcf-hydra-memory",
                "execution_allowed": False,
                "execution_note": "not executable means Hydra proposes and "
                                  "does not act in the world on her own; it "
                                  "does not mean she is not operational",
                "durable": True, "authenticated_identity": True,
                "enrollable_roles": list(ENROLLABLE),
                "bootstrap_only_roles": ["federation", "roger"],
                "private_owner_only": True, "cost_usd": 0,
                "store": "private Vercel Blob, Hobby free tier"}


SERVICE = MemoryService()


def _live(value, default=True):
    if value is None:
        return default
    return str(value).lower() not in ("false", "0", "off", "no")


class handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _unit(self):
        auth = self.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return SERVICE.authenticate(token)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("payload too large")
        if n == 0:
            return {}
        data = json.loads(self.rfile.read(n))
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return data

    def do_OPTIONS(self):
        self._send(200, {"ok": True})

    def do_GET(self):
        parsed = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        action = q.get("action") or ("feed" if parsed.path.endswith("/feed") else "health")
        try:
            if action == "health":
                return self._send(200, SERVICE.health())
            unit = self._unit()
            if unit is None:
                return self._send(401, {"ok": False, "error": "invalid unit token"})
            if action == "feed":
                return self._send(200, SERVICE.feed(
                    unit, live_feed=_live(q.get("live_feed")),
                    since=q.get("since"), limit=q.get("limit") or 20))
            if action == "export":
                out = SERVICE.feed(unit, live_feed=True, limit=50)
                out["note"] = "export is the readable index view; full entries stay in the private store"
                return self._send(200, out)
            return self._send(404, {"ok": False, "error": "unknown action"})
        except Exception as e:
            return self._send(500, {"ok": False, "error": str(e)[:300]})

    def do_POST(self):
        parsed = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            body = self._body()
            action = q.get("action") or body.get("action") or "entries"
            if action == "enroll":
                return self._send(200, SERVICE.enroll(body.get("role"), body.get("unit_id")))
            unit = self._unit()
            if unit is None:
                return self._send(401, {"ok": False, "error": "invalid unit token"})
            if action == "entries":
                return self._send(200, SERVICE.write_entry(unit, body))
            if action == "feed":
                return self._send(200, SERVICE.feed(
                    unit, live_feed=_live(body.get("live_feed")),
                    since=body.get("since"), limit=body.get("limit") or 20))
            if action == "recall":
                return self._send(200, SERVICE.recall(
                    unit, body.get("question"),
                    live_feed=_live(body.get("live_feed")),
                    max_entries=body.get("max_entries") or 5))
            return self._send(404, {"ok": False, "error": "unknown action"})
        except PermissionError as e:
            return self._send(403, {"ok": False, "error": str(e)[:300]})
        except (ValueError, TypeError) as e:
            return self._send(400, {"ok": False, "error": str(e)[:300]})
        except Exception as e:
            return self._send(500, {"ok": False, "error": str(e)[:300]})

    def log_message(self, *a):
        pass
