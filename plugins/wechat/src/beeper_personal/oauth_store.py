"""Single-owner OAuth state. Only high-entropy, server-generated secrets are hashed here."""

import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from mcp.server.auth.provider import AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
MAX_CLIENTS = 512
LIMITS = {"request": 128, "code": 128, "access": 256, "refresh": 256, "used": 32768}
SCOPES = {"read", "write", "offline_access"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(
 id TEXT PRIMARY KEY, resource TEXT NOT NULL, metadata TEXT NOT NULL, secret BLOB, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS credentials(
 digest BLOB PRIMARY KEY, resource TEXT NOT NULL, kind TEXT NOT NULL, expires INTEGER NOT NULL,
 client TEXT REFERENCES clients(id), data TEXT, family TEXT);
CREATE INDEX IF NOT EXISTS credential_expiry ON credentials(expires);
CREATE INDEX IF NOT EXISTS credential_kind ON credentials(kind);
CREATE INDEX IF NOT EXISTS credential_family ON credentials(family);
CREATE INDEX IF NOT EXISTS credential_client ON credentials(client);
"""


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _validate_scopes(scopes, allowed):
    if (
        not scopes
        or "read" not in scopes
        or not set(scopes) <= set(allowed)
        or len(set(scopes)) != len(scopes)
    ):
        raise ValueError("Invalid scope")


class Store:
    def __init__(self, path: Path, resource: str, clock=time.time):
        self.path, self.resource, self.clock = Path(path), resource, clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self, write=False):
        # The CLI and server may race. Acquire the writer lock *before* validating any one-use item.
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _prune(self, db, idle_ttl=REFRESH_TTL):
        now = int(self.clock())
        db.execute("DELETE FROM credentials WHERE expires<=?", (now,))
        db.execute(
            "DELETE FROM clients WHERE created<=? AND NOT EXISTS "
            "(SELECT 1 FROM credentials WHERE client=clients.id)",
            (now - idle_ttl,),
        )

    def cleanup(self):
        with self._db(write=True) as db:
            self._prune(db)

    def register(self, client: OAuthClientInformationFull):
        method = client.token_endpoint_auth_method
        if method not in ("none", "client_secret_post", "client_secret_basic"):
            raise ValueError("Unsupported authentication method")
        if (
            not client.client_id
            or not client.redirect_uris
            or (method == "none") != (not client.client_secret)
        ):
            raise ValueError("Invalid client")
        _validate_scopes((client.scope or "").split(), SCOPES)
        metadata = client.model_dump_json(exclude={"client_secret", "jwks"})
        if len(metadata.encode()) > 8192:
            raise ValueError("Client metadata too large")
        secret = _digest(client.client_secret) if client.client_secret else None
        with self._db(write=True) as db:
            # At capacity, reclaim unlinked registrations early. Never evict an active grant.
            at_capacity = db.execute("SELECT count(*) FROM clients").fetchone()[0] >= MAX_CLIENTS
            self._prune(db, 1800 if at_capacity else REFRESH_TTL)
            if at_capacity and db.execute("SELECT count(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                raise ValueError("Too many clients")
            try:
                db.execute(
                    "INSERT INTO clients VALUES(?,?,?,?,?)",
                    (client.client_id, self.resource, metadata, secret, int(self.clock())),
                )
            except sqlite3.IntegrityError:
                raise ValueError("Client already registered") from None

    def _client(self, db, client_id, secret=None):
        row = db.execute(
            "SELECT metadata, secret FROM clients WHERE id=? AND resource=?", (client_id, self.resource)
        ).fetchone()
        if not row:
            return None
        client = OAuthClientInformationFull.model_validate_json(row["metadata"])
        if secret is not None:
            if not row["secret"] or not secrets.compare_digest(row["secret"], _digest(secret)):
                return None
            if client.client_secret_expires_at and client.client_secret_expires_at <= self.clock():
                return None
        return client

    def client(self, client_id: str, secret: str | None = None) -> OAuthClientInformationFull | None:
        """Omitting secret only reads public client metadata, never authenticates a client."""
        with self._db() as db:
            return self._client(db, client_id, secret)

    def _put(self, db, kind, ttl, client=None, data=None, family=None):
        if kind in LIMITS:
            count = db.execute("SELECT count(*) FROM credentials WHERE kind=?", (kind,)).fetchone()[0]
            if count >= LIMITS[kind]:
                raise ValueError("Too many active credentials")
        value = secrets.token_urlsafe(16 if kind == "pair" else 32)
        db.execute(
            "INSERT INTO credentials VALUES(?,?,?,?,?,?,?)",
            (_digest(value), self.resource, kind, int(self.clock()) + ttl, client, data, family),
        )
        return value

    def _get(self, db, value, kind, client=None):
        row = db.execute(
            "SELECT * FROM credentials WHERE digest=? AND resource=? AND expires>?",
            (_digest(value), self.resource, int(self.clock())),
        ).fetchone()
        if not row or (kind in ("code", "refresh") and row["client"] != client):
            return None
        if kind == "refresh" and row["kind"] == "used":
            # Commit revocation even on failure. The caller must reject the replay *after* commit.
            db.execute("DELETE FROM credentials WHERE family=?", (row["family"],))
        return row if row["kind"] == kind else None

    def pair(self) -> str:
        with self._db(write=True) as db:
            self._prune(db)
            db.execute("DELETE FROM credentials WHERE kind='pair' AND resource=?", (self.resource,))
            return self._put(db, "pair", 600)

    def pending(self, client_id: str, params: AuthorizationParams) -> str:
        data = params.model_dump_json()
        if params.resource != self.resource or len(data.encode()) > 8192:
            raise ValueError("Invalid authorization request")
        with self._db(write=True) as db:
            self._prune(db)
            client = self._client(db, client_id)
            if not client or params.redirect_uri not in client.redirect_uris:
                raise ValueError("Unregistered client or redirect URI")
            _validate_scopes(params.scopes, client.scope.split())
            return self._put(db, "request", 300, client_id, data)

    def request(self, rid: str) -> tuple[str, AuthorizationParams] | None:
        with self._db() as db:
            row = self._get(db, rid, "request")
            if row:
                return row["client"], AuthorizationParams.model_validate_json(row["data"])
        return None

    @staticmethod
    def _as_code(row, code):
        params = AuthorizationParams.model_validate_json(row["data"])
        return AuthorizationCode(
            code=code,
            client_id=row["client"],
            expires_at=row["expires"],
            subject="owner",
            **params.model_dump(exclude={"state"}),
        )

    def approve(self, rid: str, pair_code: str, scopes: list[str]) -> AuthorizationCode:
        with self._db(write=True) as db:
            self._prune(db)
            row = self._get(db, rid, "request")
            pair = self._get(db, pair_code.strip(), "pair")
            if not row or not pair:
                raise ValueError("Invalid or expired pairing")
            params = AuthorizationParams.model_validate_json(row["data"])
            _validate_scopes(scopes, params.scopes)
            params.state, params.scopes = None, scopes
            db.execute("DELETE FROM credentials WHERE digest IN (?,?)", (row["digest"], pair["digest"]))
            code = self._put(db, "code", 60, row["client"], params.model_dump_json())
            return self._as_code(self._get(db, code, "code", row["client"]), code)

    def code(self, client_id: str, code: str) -> AuthorizationCode | None:
        with self._db() as db:
            row = self._get(db, code, "code", client_id)
            return self._as_code(row, code) if row else None

    def _issue(self, db, client_id, scopes, family):
        scope = " ".join(scopes)
        access = self._put(db, "access", ACCESS_TTL, client_id, scope, family)
        refresh = None
        if "offline_access" in scopes:
            refresh = self._put(db, "refresh", REFRESH_TTL, client_id, scope, family)
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=ACCESS_TTL, scope=scope)

    def exchange(self, client_id: str, code: str) -> OAuthToken:
        with self._db(write=True) as db:
            self._prune(db)
            row = self._get(db, code, "code", client_id)
            if not row:
                raise ValueError("Invalid authorization code")
            db.execute("DELETE FROM credentials WHERE digest=?", (row["digest"],))
            return self._issue(db, client_id, self._as_code(row, code).scopes, secrets.token_hex(16))

    def _token(self, row, token, model):
        return (
            model(
                token=token,
                client_id=row["client"],
                scopes=row["data"].split(),
                expires_at=row["expires"],
                subject="owner",
                resource=self.resource,
            )
            if row
            else None
        )

    def access(self, token: str) -> AccessToken | None:
        with self._db() as db:
            return self._token(self._get(db, token, "access"), token, AccessToken)

    def refresh(self, client_id: str, token: str) -> RefreshToken | None:
        with self._db(write=True) as db:
            return self._token(self._get(db, token, "refresh", client_id), token, RefreshToken)

    def rotate(self, client_id: str, token: str, scopes: list[str]) -> OAuthToken:
        with self._db(write=True) as db:
            self._prune(db)
            row = self._get(db, token, "refresh", client_id)
            if row:
                _validate_scopes(scopes, row["data"].split())
                if (
                    db.execute("SELECT count(*) FROM credentials WHERE kind='used'").fetchone()[0]
                    >= LIMITS["used"]
                ):
                    raise ValueError("Too many refreshes")
                db.execute("UPDATE credentials SET kind='used' WHERE digest=?", (row["digest"],))
                db.execute("DELETE FROM credentials WHERE family=? AND kind='access'", (row["family"],))
                return self._issue(db, client_id, scopes, row["family"])
        raise ValueError("Invalid refresh token")

    def revoke(self, token: str, client_id: str | None = None):
        with self._db(write=True) as db:
            db.execute(
                "DELETE FROM credentials WHERE family IN (SELECT family FROM credentials "
                "WHERE digest=? AND resource=? AND (? IS NULL OR client=?))",
                (_digest(token), self.resource, client_id, client_id),
            )

    def revoke_all(self):
        with self._db(write=True) as db:
            db.execute("DELETE FROM credentials WHERE resource=?", (self.resource,))
