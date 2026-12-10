"""
app.py — Online license validation server for Bank Audit SaaS.

Deploy this on Render as a Flask/Gunicorn web service.

Endpoints:
    POST /validate          — client app calls this once per day
    POST /admin/register    — register / sync a license from admin panel
    POST /admin/extend      — extend a license's expiry remotely
    POST /admin/revoke      — revoke a license immediately
    POST /admin/restore     — re-activate a revoked license
    GET  /admin/list        — list all licenses (for your own dashboard)
    GET  /release/latest    — newest app update (signed; see tools/release.py)
    GET  /release/<v>/chunk/<n>   — download one 4 MB part of it
    POST /admin/release/start, PUT .../chunk/<n>, POST .../finish — publish one

Admin endpoints require the X-Admin-Key header matching ADMIN_KEY below.
"""

import os, datetime, hashlib, hmac
from flask import Flask, Response, request, jsonify
from pymongo.errors import PyMongoError
from db import (
    init_db, get_license, upsert_license, set_active, set_machine_id,
    extend_license, touch_last_seen, touch_session_open, touch_session_close,
    list_licenses, database_status, release_start, release_put_chunk, release_get_chunk,
    release_get, release_go_live, release_live, today_ist,
)

app = Flask(__name__)

# ── Change this to a long random secret before deploying ──────────
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
# Old builds shipped this placeholder, so it must never unlock the admin API.
_PLACEHOLDER_KEY = "change-this-secret-key-before-deploy"
# A second admin key that needs no Render access, stored only as its SHA-256
# (safe in a public repo: the key is 256 random bits). Written by
# tools/new_admin_key.py on the admin PC, which keeps the key itself.
ADMIN_KEY_SHA256 = "034bfc057267a71c59a4e2bf14e82a64d080506db2147bc5e95a974bea6dc02b"
_DB_READY = False
_DB_MESSAGE = "not checked"


def _admin_auth():
    """Return True if the request carries the correct admin key."""
    got = request.headers.get("X-Admin-Key", "")
    if ADMIN_KEY and ADMIN_KEY != _PLACEHOLDER_KEY and hmac.compare_digest(got.encode(), ADMIN_KEY.encode()):
        return True
    return (len(ADMIN_KEY_SHA256) == 64 and len(got) >= 32
            and hmac.compare_digest(hashlib.sha256(got.encode()).hexdigest(), ADMIN_KEY_SHA256))


def _initialize_db() -> bool:
    """Initialize indexes without letting database config crash web startup."""
    global _DB_READY, _DB_MESSAGE

    ok, message = database_status()
    if not ok:
        _DB_READY = False
        _DB_MESSAGE = message
        return False

    try:
        init_db()
    except Exception as exc:
        _DB_READY = False
        _DB_MESSAGE = str(exc)
        return False

    _DB_READY = True
    _DB_MESSAGE = "ok"
    return True


def _require_db():
    """Return a Flask response if MongoDB is not ready, otherwise None."""
    if _DB_READY or _initialize_db():
        return None
    return jsonify({
        "error": "database_unavailable",
        "message": _DB_MESSAGE,
    }), 503


def _mark_db_unavailable(exc):
    global _DB_READY, _DB_MESSAGE
    _DB_READY = False
    _DB_MESSAGE = str(exc)


@app.errorhandler(PyMongoError)
def _handle_mongo_error(exc):
    _mark_db_unavailable(exc)
    return jsonify({
        "error": "database_unavailable",
        "message": _DB_MESSAGE,
    }), 503


@app.route("/", methods=["GET"])
def health_check():
    """Lightweight Render health check route."""
    return jsonify({
        "ok": True,
        "service": "bank-audit-license-server",
        "database": "ok" if _DB_READY else "unavailable",
    }), 200


@app.route("/health", methods=["GET"])
def health_detail():
    """Detailed health route for manual checks."""
    return jsonify({
        "ok": True,
        "service": "bank-audit-license-server",
        "database": "ok" if _DB_READY else "unavailable",
        "database_message": _DB_MESSAGE,
    }), 200


# ─────────────────────────────────────────────────────────────────
# Client endpoint — called by the desktop app once per day
# ─────────────────────────────────────────────────────────────────

@app.route("/validate", methods=["POST"])
def validate():
    data = request.get_json(force=True, silent=True) or {}
    username = str(data.get("username", "")).lower().strip()
    code = str(data.get("code", "")).strip()
    machine_id = str(data.get("machine_id", "")).upper().strip()

    if not username or not code:
        return jsonify({"valid": False, "reason": "missing_fields"}), 400

    db_error = _require_db()
    if db_error:
        return db_error

    record = get_license(code)

    if record is None:
        return jsonify({"valid": False, "reason": "not_registered"}), 200

    if record["username"] != username:
        return jsonify({"valid": False, "reason": "username_mismatch"}), 200

    if not record["is_active"]:
        return jsonify({"valid": False, "reason": "revoked"}), 200

    record_machine_id = str(record.get("machine_id", "")).upper().strip()
    if record_machine_id and machine_id and record_machine_id != machine_id:
        return jsonify({"valid": False, "reason": "machine_mismatch"}), 200
    if record_machine_id and not machine_id:
        return jsonify({"valid": False, "reason": "missing_machine_id"}), 200
    if not record_machine_id and machine_id:
        set_machine_id(code, machine_id)
        record["machine_id"] = machine_id

    expiry = datetime.date.fromisoformat(record["expiry"])
    today = today_ist()

    if today > expiry:
        days_ago = (today - expiry).days
        return jsonify({
            "valid": False,
            "reason": "expired",
            "days_ago": days_ago,
            "expiry": record["expiry"],
        }), 200

    days_left = (expiry - today).days
    touch_last_seen(code)

    return jsonify({
        "valid": True,
        "expiry": record["expiry"],
        "days_left": days_left,
        "machine_id": record.get("machine_id", ""),
    }), 200


# ─────────────────────────────────────────────────────────────────
# Admin endpoints — only you use these
# ─────────────────────────────────────────────────────────────────

@app.route("/admin/register", methods=["POST"])
def admin_register():
    """Sync a newly generated license to the server database."""
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    username = str(data.get("username", "")).lower().strip()
    code = str(data.get("code", "")).strip()
    expiry = str(data.get("expiry", "")).strip()     # YYYY-MM-DD
    machine_id = str(data.get("machine_id", "")).strip()

    if not username or not code or not expiry:
        return jsonify({"error": "missing fields: username, code, expiry required"}), 400

    try:
        datetime.date.fromisoformat(expiry)
    except ValueError:
        return jsonify({"error": "expiry must be YYYY-MM-DD"}), 400

    db_error = _require_db()
    if db_error:
        return db_error

    upsert_license(username, code, expiry, machine_id)
    return jsonify({"ok": True, "message": f"License registered for {username}, expires {expiry}"}), 200


@app.route("/admin/extend", methods=["POST"])
def admin_extend():
    """Extend (or renew) a license to a new expiry date."""
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code", "")).strip()
    new_expiry = str(data.get("new_expiry", "")).strip()   # YYYY-MM-DD

    if not code or not new_expiry:
        return jsonify({"error": "missing fields: code, new_expiry required"}), 400

    try:
        datetime.date.fromisoformat(new_expiry)
    except ValueError:
        return jsonify({"error": "new_expiry must be YYYY-MM-DD"}), 400

    db_error = _require_db()
    if db_error:
        return db_error

    record = get_license(code)
    if record is None:
        return jsonify({"error": "license not found"}), 404

    extend_license(code, new_expiry)
    return jsonify({"ok": True, "message": f"License extended to {new_expiry}"}), 200


@app.route("/admin/revoke", methods=["POST"])
def admin_revoke():
    """Revoke a license — client will be blocked on next daily check."""
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code", "")).strip()

    if not code:
        return jsonify({"error": "missing field: code"}), 400

    db_error = _require_db()
    if db_error:
        return db_error

    record = get_license(code)
    if record is None:
        return jsonify({"error": "license not found"}), 404

    set_active(code, False)
    return jsonify({"ok": True, "message": "License revoked"}), 200


@app.route("/admin/restore", methods=["POST"])
def admin_restore():
    """Re-activate a previously revoked license."""
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code", "")).strip()

    if not code:
        return jsonify({"error": "missing field: code"}), 400

    db_error = _require_db()
    if db_error:
        return db_error

    record = get_license(code)
    if record is None:
        return jsonify({"error": "license not found"}), 404

    set_active(code, True)
    return jsonify({"ok": True, "message": "License restored"}), 200


@app.route("/admin/list", methods=["GET"])
def admin_list():
    """Return all license records."""
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    db_error = _require_db()
    if db_error:
        return db_error
    return jsonify(list_licenses()), 200


# ─────────────────────────────────────────────────────────────────
# Session tracking endpoints — called by the desktop app on open/close
# ─────────────────────────────────────────────────────────────────

@app.route("/session/open", methods=["POST"])
def session_open():
    """Desktop app calls this when the user opens the app."""
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code", "")).strip()
    if not code:
        return jsonify({"ok": False, "reason": "missing_code"}), 400
    db_error = _require_db()
    if db_error:
        return db_error
    record = get_license(code)
    if record is None:
        return jsonify({"ok": False, "reason": "not_registered"}), 200
    touch_session_open(code)
    return jsonify({"ok": True}), 200


@app.route("/session/close", methods=["POST"])
def session_close():
    """Desktop app calls this when the user closes the app."""
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code", "")).strip()
    duration_seconds = int(data.get("duration_seconds", 0) or 0)
    if not code:
        return jsonify({"ok": False, "reason": "missing_code"}), 400
    db_error = _require_db()
    if db_error:
        return db_error
    record = get_license(code)
    if record is None:
        return jsonify({"ok": False, "reason": "not_registered"}), 200
    touch_session_close(code, duration_seconds)
    return jsonify({"ok": True}), 200


# ─────────────────────────────────────────────────────────────────
# App updates — published by tools/release.py, installed from Profile
# ─────────────────────────────────────────────────────────────────
# The server only stores and serves the package. Clients check the Ed25519
# signature (key held by the publisher, never by this server) and the SHA-256
# before installing, so a leaked ADMIN_KEY cannot push code to anyone.

_MAX_CHUNK = 8 * 1024 * 1024


@app.route("/release/latest", methods=["GET"])
def release_latest():
    db_error = _require_db()
    if db_error:
        return db_error
    return jsonify(release_live() or {}), 200


@app.route("/release/<version>/chunk/<int:n>", methods=["GET"])
def release_chunk(version, n):
    db_error = _require_db()
    if db_error:
        return db_error
    data = release_get_chunk(version, n)
    if data is None:
        return jsonify({"error": "not found"}), 404
    return Response(data, mimetype="application/octet-stream")


@app.route("/admin/release/start", methods=["POST"])
def admin_release_start():
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    fields = ("version", "notes", "size", "sha256", "signature", "chunks")
    if any(k not in data for k in fields):
        return jsonify({"error": f"missing fields: {', '.join(fields)} required"}), 400
    db_error = _require_db()
    if db_error:
        return db_error
    release_start({k: data[k] for k in (*fields, "full") if k in data})
    return jsonify({"ok": True}), 200


@app.route("/admin/release/<version>/chunk/<int:n>", methods=["PUT"])
def admin_release_chunk(version, n):
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_data()
    if not body or len(body) > _MAX_CHUNK:
        return jsonify({"error": "chunk must be 1 byte to 8 MB"}), 400
    db_error = _require_db()
    if db_error:
        return db_error
    if not release_get(version):
        return jsonify({"error": "start the release first"}), 404
    release_put_chunk(version, n, body)
    return jsonify({"ok": True}), 200


@app.route("/admin/release/<version>/finish", methods=["POST"])
def admin_release_finish(version):
    """Check every part arrived intact, then make this the version clients see."""
    if not _admin_auth():
        return jsonify({"error": "unauthorized"}), 401
    db_error = _require_db()
    if db_error:
        return db_error
    meta = release_get(version)
    if not meta:
        return jsonify({"error": "unknown release"}), 404
    digest, size = hashlib.sha256(), 0
    for n in range(int(meta["chunks"])):
        part = release_get_chunk(version, n)
        if part is None:
            return jsonify({"error": f"part {n} missing"}), 400
        digest.update(part)
        size += len(part)
    if size != int(meta["size"]) or digest.hexdigest() != meta["sha256"]:
        return jsonify({"error": "upload corrupted - publish again"}), 400
    release_go_live(version)
    return jsonify({"ok": True, "message": f"v{version} is live"}), 200


# ─────────────────────────────────────────────────────────────────
# Startup
# ─────────────────────────────────────────────────────────────────

_initialize_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(debug=False, host="0.0.0.0", port=port)
