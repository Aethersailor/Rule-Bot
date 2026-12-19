"""Rule-Bot Client Community token issuance and verification."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

TOKEN_VERSION = 1
TOKEN_SCOPE = "rule-bot-client:submit"
PRIVACY_NOTICE_VERSION = 1


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


class RuleBotClientTokenService:
    """Issue self-contained HMAC tokens with server-side revocation state."""

    def __init__(self, database_path: Path, signing_key: str, ttl_days: int):
        self.database_path = Path(database_path)
        self.signing_key = signing_key.encode("utf-8")
        self.ttl_seconds = ttl_days * 86400
        self._lock = asyncio.Lock()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS rule_bot_client_tokens (
                    user_id INTEGER PRIMARY KEY,
                    subject TEXT NOT NULL UNIQUE,
                    version INTEGER NOT NULL,
                    enabled INTEGER NOT NULL,
                    issued_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    extended_expires_at INTEGER,
                    last_used_at INTEGER
                )
                """
            )
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(rule_bot_client_tokens)"
                )
            }
            if "extended_expires_at" not in columns:
                connection.execute(
                    "ALTER TABLE rule_bot_client_tokens ADD COLUMN extended_expires_at INTEGER"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS rule_bot_client_privacy_consents (
                    user_id INTEGER PRIMARY KEY,
                    notice_version INTEGER NOT NULL,
                    consented_at INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                UPDATE rule_bot_client_tokens
                SET last_used_at = NULL
                WHERE last_used_at IS NOT NULL
                """
            )
        self.database_path.chmod(0o600)

    async def has_current_consent(self, user_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._has_current_consent, user_id)

    def _has_current_consent(self, user_id: int) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT notice_version FROM rule_bot_client_privacy_consents
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            return bool(row and int(row["notice_version"]) >= PRIVACY_NOTICE_VERSION)

    async def consent(self, user_id: int) -> int:
        now = int(time.time())
        async with self._lock:
            await asyncio.to_thread(self._consent, user_id, now)
        return now

    def _consent(self, user_id: int, now: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO rule_bot_client_privacy_consents
                    (user_id, notice_version, consented_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    notice_version = excluded.notice_version,
                    consented_at = excluded.consented_at
                """,
                (user_id, PRIVACY_NOTICE_VERSION, now),
            )
            connection.execute(
                "UPDATE rule_bot_client_tokens SET last_used_at = NULL WHERE user_id = ?",
                (user_id,),
            )

    async def withdraw_consent(self, user_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._withdraw_consent, user_id)

    def _withdraw_consent(self, user_id: int) -> bool:
        with closing(self._connect()) as connection, connection:
            token_cursor = connection.execute(
                """
                UPDATE rule_bot_client_tokens
                SET enabled = 0, last_used_at = NULL
                WHERE user_id = ?
                """,
                (user_id,),
            )
            consent_cursor = connection.execute(
                "DELETE FROM rule_bot_client_privacy_consents WHERE user_id = ?",
                (user_id,),
            )
            return token_cursor.rowcount > 0 or consent_cursor.rowcount > 0

    async def issue(self, user_id: int) -> dict:
        now = int(time.time())
        expires_at = now + self.ttl_seconds
        subject = secrets.token_urlsafe(12)
        async with self._lock:
            version = await asyncio.to_thread(
                self._upsert_issue, user_id, subject, now, expires_at
            )

        payload = {
            "exp": expires_at,
            "iat": now,
            "scope": TOKEN_SCOPE,
            "sub": subject,
            "v": TOKEN_VERSION,
            "ver": version,
        }
        encoded_payload = _b64encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signature = _b64encode(
            hmac.new(
                self.signing_key,
                f"rbt1.{encoded_payload}".encode("ascii"),
                hashlib.sha256,
            ).digest()
        )
        return {
            "token": f"rbt1.{encoded_payload}.{signature}",
            "issued_at": now,
            "expires_at": expires_at,
            "version": version,
        }

    def _upsert_issue(
        self, user_id: int, subject: str, now: int, expires_at: int
    ) -> int:
        with closing(self._connect()) as connection, connection:
            # Consent and the rotation must belong to the same transaction.
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT t.version FROM rule_bot_client_privacy_consents AS c
                   LEFT JOIN rule_bot_client_tokens AS t USING (user_id)
                   WHERE c.user_id = ? AND c.notice_version >= ?""",
                (user_id, PRIVACY_NOTICE_VERSION),
            ).fetchone()
            if row is None:
                raise PermissionError(
                    "current Rule-Bot Client Community privacy notice is not accepted"
                )
            version = (row["version"] or 0) + 1
            connection.execute(
                """
                INSERT INTO rule_bot_client_tokens
                    (user_id, subject, version, enabled, issued_at, expires_at, last_used_at)
                VALUES (?, ?, ?, 1, ?, ?, NULL)
                ON CONFLICT(user_id) DO UPDATE SET
                    subject = excluded.subject,
                    version = excluded.version,
                    enabled = 1,
                    issued_at = excluded.issued_at,
                    expires_at = excluded.expires_at,
                    extended_expires_at = NULL,
                    last_used_at = NULL
                """,
                (user_id, subject, version, now, expires_at),
            )
            return version

    async def revoke(self, user_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._revoke, user_id)

    def _revoke(self, user_id: int) -> bool:
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "UPDATE rule_bot_client_tokens SET enabled = 0 WHERE user_id = ?",
                (user_id,),
            )
            return cursor.rowcount > 0

    async def verify(self, token: str) -> str | None:
        payload = self._verify_signature_and_payload(token)
        if payload is None:
            return None

        async with self._lock:
            subject = await asyncio.to_thread(
                self._verify_state,
                payload["sub"],
                int(payload["ver"]),
                int(payload["iat"]),
                int(payload["exp"]),
            )
        return subject

    def _verify_signature_and_payload(self, token: str) -> dict | None:
        try:
            prefix, encoded_payload, signature = token.split(".", 2)
            if prefix != "rbt1" or len(token) > 512:
                return None
            expected = _b64encode(
                hmac.new(
                    self.signing_key,
                    f"rbt1.{encoded_payload}".encode("ascii"),
                    hashlib.sha256,
                ).digest()
            )
            if not hmac.compare_digest(signature, expected):
                return None
            payload = json.loads(_b64decode(encoded_payload))
            if (
                not isinstance(payload, dict)
                or payload.get("v") != TOKEN_VERSION
                or payload.get("scope") != TOKEN_SCOPE
                or not isinstance(payload.get("sub"), str)
                or not 8 <= len(payload["sub"]) <= 64
                or not isinstance(payload.get("ver"), int)
                or not isinstance(payload.get("iat"), int)
                or not isinstance(payload.get("exp"), int)
                or payload["exp"] <= payload["iat"]
                or payload["iat"] > int(time.time()) + 60
            ):
                return None
            return payload
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def _verify_state(
        self, subject: str, version: int, issued_at: int, expires_at: int
    ) -> str | None:
        now = int(time.time())
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                """
                SELECT t.version, t.enabled, t.issued_at, t.expires_at,
                    MAX(t.expires_at, COALESCE(t.extended_expires_at, 0)) AS valid_until,
                    c.notice_version
                FROM rule_bot_client_tokens AS t
                LEFT JOIN rule_bot_client_privacy_consents AS c
                    ON c.user_id = t.user_id
                WHERE t.subject = ?
                """,
                (subject,),
            ).fetchone()
            if (
                row is None
                or not row["enabled"]
                or int(row["version"]) != version
                or int(row["issued_at"]) != issued_at
                or int(row["expires_at"]) != expires_at
                # Keep the signed timestamps unchanged; only trusted server
                # state may extend this exact token beyond its signed expiry.
                or int(row["valid_until"]) <= now
                or row["notice_version"] is None
                or int(row["notice_version"]) < PRIVACY_NOTICE_VERSION
            ):
                return None
            return subject

    async def status(self, user_id: int) -> dict | None:
        status, _ = await self.account(user_id)
        return status

    async def account(self, user_id: int) -> tuple[dict | None, bool]:
        """Read effective expiry and consent from a single consistent snapshot."""
        async with self._lock:
            return await asyncio.to_thread(self._account, user_id)

    def _account(self, user_id: int) -> tuple[dict | None, bool]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT t.version, t.enabled, t.issued_at,
                    MAX(t.expires_at, COALESCE(t.extended_expires_at, 0)) AS expires_at,
                    c.notice_version
                FROM (SELECT ? AS user_id) AS account
                LEFT JOIN rule_bot_client_tokens AS t USING (user_id)
                LEFT JOIN rule_bot_client_privacy_consents AS c USING (user_id)
                """,
                (user_id,),
            ).fetchone()
            status = dict(row)
            consented = (status.pop("notice_version") or 0) >= PRIVACY_NOTICE_VERSION
            return (status if status["version"] is not None else None), consented
