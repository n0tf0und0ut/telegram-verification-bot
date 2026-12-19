"""Short-lived identity records. Keys are supplied by the worker, never by SQL."""

import json
import os
import secrets
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "v1:"


def expired(stamp):
    try:
        return datetime.fromisoformat(stamp) <= datetime.now(timezone.utc) - timedelta(
            hours=24
        )
    except (TypeError, ValueError):
        return True


class Vault:
    def __init__(self, keys):
        if not keys or any(len(k) != 32 for k in keys):
            raise ValueError("Each evidence key must be 32 bytes")
        self.keys = [AESGCM(k) for k in keys]

    @classmethod
    def configured(cls):
        try:
            return cls(
                [
                    bytes.fromhex(k.strip())
                    for k in os.environ["EVIDENCE_KEYS"].split(",")
                ]
            )
        except (KeyError, ValueError):
            raise RuntimeError(
                "Set EVIDENCE_KEYS to comma-separated 64-character hex keys, newest first"
            ) from None

    def seal(self, label, value):
        nonce = os.urandom(12)
        return (
            PREFIX
            + (
                nonce + self.keys[0].encrypt(nonce, value.encode(), label.encode())
            ).hex()
        )

    def open(self, label, value):
        if not value.startswith(PREFIX):
            raise ValueError("Unsealed evidence")
        raw = bytes.fromhex(value[len(PREFIX) :])
        for key in self.keys:
            try:
                return key.decrypt(raw[:12], raw[12:], label.encode()).decode()
            except InvalidTag:
                continue
        raise ValueError("Evidence authentication failed")


def migrate(db, vault):
    """Run under the worker lock. Roll back the whole rotation on a missing key."""
    with db.transaction():
        for table, fields in [
            ("sessions", ("payload",)),
            ("review_evidence", ("dob", "assets")),
        ]:
            for row in db.execute("SELECT * FROM " + table).fetchall():
                uid = row["user_id"]
                for field in fields:
                    label = f"{field}:{uid}"
                    value = row[field]
                    if value.startswith(PREFIX):
                        value = vault.open(label, value)
                    if field == "assets":
                        data = json.loads(value)
                        if isinstance(data, list):
                            value = json.dumps(
                                dict(case=secrets.token_hex(10), files=data)
                            )
                    db.execute(
                        f"UPDATE {table} SET {field}=? WHERE user_id=?",
                        (vault.seal(label, value), uid),
                    )


def review(db, vault, uid):
    row = db.execute("SELECT * FROM review_evidence WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return None
    try:
        stored = json.loads(vault.open(f"assets:{uid}", row["assets"]))
        files = stored["files"]
        if (
            not isinstance(files, list)
            or len(files) != 2
            or not all(
                isinstance(x, dict)
                and x.get("kind") in ("photo", "document")
                and isinstance(x.get("file_id"), str)
                and x["file_id"]
                for x in files
            )
        ):
            return None
        return dict(
            case=stored["case"],
            assets=files,
            created=row["created_at"],
            dob=vault.open(f"dob:{uid}", row["dob"]),
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
