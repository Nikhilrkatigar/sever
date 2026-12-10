"""
MongoDB helpers for the online license server.

Environment variables:
    MONGODB_URI   MongoDB Atlas connection string
    MONGODB_DB    Database name, defaults to bank_audit_licensing

Collection: licenses
    username     lowercase username
    code         full AUDIT-XXXXX license code, unique
    expiry       ISO date YYYY-MM-DD
    machine_id   16-char machine id, empty until bound
    is_active    true/false
    last_seen    UTC ISO datetime of last /validate call
    created      ISO date of record creation
"""

import datetime
import os

from pymongo import ASCENDING, MongoClient


IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))   # licences expire on India dates


def today_ist() -> datetime.date:
    return datetime.datetime.now(IST).date()


def _utc_stamp() -> str:
    """Same text as the old utcnow().isoformat(timespec="seconds"), no deprecation."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


_MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
_MONGODB_DB = os.environ.get("MONGODB_DB", "bank_audit_licensing").strip()

_CLIENT = None
_DB = None
_LICENSES = None


def _get_licenses():
    """Return the licenses collection, creating the Mongo client lazily."""
    global _CLIENT, _DB, _LICENSES

    if not _MONGODB_URI:
        raise RuntimeError("MONGODB_URI environment variable is required for the license server.")

    if _LICENSES is None:
        _CLIENT = MongoClient(_MONGODB_URI, serverSelectionTimeoutMS=8000)
        _DB = _CLIENT[_MONGODB_DB]
        _LICENSES = _DB["licenses"]

    return _LICENSES


def database_status() -> tuple[bool, str]:
    """Check whether MongoDB is configured and reachable."""
    try:
        licenses = _get_licenses()
        licenses.database.client.admin.command("ping")
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def init_db():
    licenses = _get_licenses()
    licenses.create_index([("code", ASCENDING)], unique=True)
    licenses.create_index([("username", ASCENDING)])


def upsert_license(username: str, code: str, expiry: str, machine_id: str = ""):
    username = username.lower().strip()
    code = code.strip()
    machine_id = machine_id.upper().strip()
    today = today_ist().isoformat()
    _get_licenses().update_one(
        {"code": code},
        {
            "$set": {
                "username": username,
                "expiry": expiry,
                "machine_id": machine_id,
                "is_active": True,
            },
            "$setOnInsert": {"created": today},
        },
        upsert=True,
    )


def get_license(code: str) -> dict | None:
    record = _get_licenses().find_one({"code": code.strip()}, {"_id": False})
    if record is None:
        return None
    record["is_active"] = bool(record.get("is_active", True))
    record.setdefault("machine_id", "")
    record.setdefault("last_seen", "")
    record.setdefault("created", "")
    return record


def set_active(code: str, active: bool):
    _get_licenses().update_one({"code": code.strip()}, {"$set": {"is_active": bool(active)}})


def set_machine_id(code: str, machine_id: str):
    _get_licenses().update_one(
        {"code": code.strip()},
        {"$set": {"machine_id": machine_id.upper().strip()}},
    )


def extend_license(code: str, new_expiry: str):
    _get_licenses().update_one(
        {"code": code.strip()},
        {"$set": {"expiry": new_expiry, "is_active": True}},
    )


def touch_last_seen(code: str):
    _get_licenses().update_one(
        {"code": code.strip()},
        {"$set": {"last_seen": _utc_stamp()}},
    )


def touch_session_open(code: str):
    """Record the time the app was opened (app_opened_at). Clears app_closed_at."""
    _get_licenses().update_one(
        {"code": code.strip()},
        {"$set": {
            "app_opened_at": _utc_stamp(),
            "app_closed_at": "",
        }},
    )


def touch_session_close(code: str, duration_seconds: int):
    """Record the time the app was closed and the session duration."""
    _get_licenses().update_one(
        {"code": code.strip()},
        {"$set": {
            "app_closed_at": _utc_stamp(),
            "last_session_duration": max(0, int(duration_seconds)),
        }},
    )


# ── App releases (Profile -> Software update) ─────────────────────
# releases:        {version, notes, size, sha256, signature, chunks, full, state, published_at}
# release_chunks:  {version, n, data}   4 MB parts; only the live release is kept,
#                  so a 15 MB app update fits easily in the free Atlas tier.

def _releases_db():
    return _get_licenses().database


def release_start(meta: dict):
    db = _releases_db()
    db.release_chunks.delete_many({"version": meta["version"]})
    db.releases.delete_many({"version": meta["version"]})
    db.releases.insert_one({**meta, "state": "uploading"})


def release_put_chunk(version: str, n: int, data: bytes):
    _releases_db().release_chunks.update_one(
        {"version": version, "n": n}, {"$set": {"data": data}}, upsert=True)


def release_get_chunk(version: str, n: int) -> bytes | None:
    doc = _releases_db().release_chunks.find_one({"version": version, "n": n})
    return bytes(doc["data"]) if doc else None


def release_get(version: str) -> dict | None:
    return _releases_db().releases.find_one({"version": version}, {"_id": False})


def release_go_live(version: str):
    """Make `version` the live release and drop every other one (and its parts)."""
    db = _releases_db()
    db.releases.update_one({"version": version}, {"$set": {
        "state": "live", "published_at": _utc_stamp()}})
    db.release_chunks.delete_many({"version": {"$ne": version}})
    db.releases.delete_many({"version": {"$ne": version}})


def release_live() -> dict | None:
    return _releases_db().releases.find_one({"state": "live"}, {"_id": False})


def list_licenses() -> list[dict]:
    cursor = _get_licenses().find({}, {"_id": False}).sort("username", ASCENDING)
    records = list(cursor)
    for record in records:
        record["is_active"] = bool(record.get("is_active", True))
        record.setdefault("machine_id", "")
        record.setdefault("last_seen", "")
        record.setdefault("created", "")
        record.setdefault("app_opened_at", "")
        record.setdefault("app_closed_at", "")
        record.setdefault("last_session_duration", 0)
    return records

