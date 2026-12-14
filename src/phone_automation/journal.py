"""Persistent, device-scoped receipts for opt-in mutation deduplication."""
from __future__ import annotations

import hmac
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from .errors import PhoneError


def _encoded(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


class OperationJournal:
    """Reserve an operation durably before any device effect, including a focus tap.

    A pending row has no expiry. After a crash it is impossible to tell whether a
    command reached Android, so only a fresh observation can resolve the outcome.
    Transactions never stay open while the caller operates the phone.
    """

    def __init__(self, artifacts: Path, serial: str):
        self.path = Path(artifacts) / "operations.sqlite3"
        self.serial = serial

    def _key(self, operation_id):
        return sha256(_encoded([self.serial, operation_id])).digest()

    @contextmanager
    def _connection(self, mode):
        try:
            if mode == "begin":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            elif mode == "get" and not self.path.exists():
                raise PhoneError("OPERATION_NOT_FOUND", "No receipt for this device and operation.")
            # Lookup and finalization must never silently create a replacement database.
            uri = self.path.resolve().as_uri() + {"begin": "?mode=rwc", "finish": "?mode=rw", "get": "?mode=ro"}[mode]
            with closing(sqlite3.connect(uri, uri=True)) as db, db:
                db.row_factory = sqlite3.Row
                if mode != "get":
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                if mode == "begin":
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS operations (
                            id BLOB PRIMARY KEY, request_hash BLOB NOT NULL,
                            action TEXT NOT NULL, trace_id TEXT NOT NULL,
                            status TEXT, success INTEGER, executed INTEGER,
                            error_code TEXT, step_count INTEGER
                        ) WITHOUT ROWID
                    """)
                yield db
        except (OSError, sqlite3.Error) as exc:
            if mode == "finish":
                raise PhoneError("OPERATION_COMMIT_FAILED",
                                 "Could not persist the final receipt. Check the effect before any new action.") from exc
            raise PhoneError("OPERATION_JOURNAL_ERROR", "Cannot access the operation journal.") from exc

    @staticmethod
    def _receipt(operation_id, row):
        pending = row["status"] is None
        error = None
        if pending:
            error = PhoneError("OPERATION_IN_DOUBT",
                               "This operation was reserved but has no final receipt. Observe its effect before proceeding.")
        elif row["error_code"]:
            error = PhoneError(row["error_code"], "Saved operation error. Original details are not retained.")
        return {
            "operation_id": operation_id, "replayed": True, "operation_state": "in_doubt" if pending else "finished",
            "action": row["action"], "trace_id": row["trace_id"], "status": row["status"] or "unverified",
            "success": None if row["success"] is None else bool(row["success"]),
            "executed": None if row["executed"] is None else bool(row["executed"]),
            "error": error.as_dict() if error else None, "step_count": row["step_count"],
            "before": None, "after": None, "target": None, "evidence": None,
            "postcondition": None, "text_verification": None, "steps": [], "screenshots": {},
        }

    def _fingerprint(self, operation_id, action, params):
        arguments = {k: v for k, v in params.items() if k != "operation_id"}
        try:
            # Bind the digest to this operation so repeated text across tasks does
            # not produce the same request hash. No raw arguments go to SQLite.
            return hmac.digest(_encoded([self.serial, operation_id]), _encoded([action, arguments]), "sha256")
        except (TypeError, ValueError) as exc:
            raise PhoneError("INVALID_ARGUMENT", "Journaled parameters must be valid JSON.") from exc

    def _existing(self, db, operation_id, fingerprint=None):
        row = db.execute("SELECT * FROM operations WHERE id = ?", (self._key(operation_id),)).fetchone()
        if row is None:
            return None
        if fingerprint is not None and row["request_hash"] != fingerprint:
            raise PhoneError("OPERATION_CONFLICT", "This operation ID already belongs to a different request.")
        return self._receipt(operation_id, row)

    def lookup_request(self, operation_id, action, params):
        """A contended device can have an in-flight receipt. This never reserves a key."""
        if not self.path.exists():
            return None
        with self._connection("get") as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():
                return None
            return self._existing(db, operation_id, self._fingerprint(operation_id, action, params))

    def begin(self, operation_id: str, action: str, params: dict, trace_id: str) -> dict | None:
        """Return None only to the first caller, after the reservation has committed."""
        fingerprint = self._fingerprint(operation_id, action, params)
        with self._connection("begin") as db:
            existing = self._existing(db, operation_id, fingerprint)
            if existing is not None:
                return existing
            db.execute("INSERT INTO operations (id, request_hash, action, trace_id) VALUES (?, ?, ?, ?)",
                       (self._key(operation_id), fingerprint, action, trace_id))
        return None

    def finish(self, operation_id: str, result: dict) -> None:
        """Only the original trace can finalize its reservation, at most once."""
        code = (result.get("error") or {}).get("code")
        if code is not None and (not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", code)):
            code = "INTERNAL_ERROR"
        with self._connection("finish") as db:
            updated = db.execute("""
                UPDATE operations SET status = ?, success = ?, executed = ?, error_code = ?, step_count = ?
                WHERE id = ? AND trace_id = ? AND action = ? AND status IS NULL
            """, (result["status"], result["success"], result["executed"], code, len(result.get("steps", [])),
                  self._key(operation_id), result["trace_id"], result["action"]))
            if updated.rowcount != 1:
                raise PhoneError("OPERATION_COMMIT_FAILED", "No matching open reservation for this trace.")

    def get(self, operation_id: str) -> dict:
        with self._connection("get") as db:
            saved = self._existing(db, operation_id)
            if saved is None:
                raise PhoneError("OPERATION_NOT_FOUND", "No receipt for this device and operation.")
            return saved
