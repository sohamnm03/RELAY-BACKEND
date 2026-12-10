"""Managed users (relay_users table), Google SSO helpers and access tokens for Relay Backend.

relay_users is a directory of people with no password. Sign-in is Google SSO only: an email must
exist in the table and be active. A user is an administrator when relay_users.isAdmin is set
(directly in the database).
"""
from __future__ import annotations

import hmac
import os
import re
from typing import Callable

import mysql.connector
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token as google_id_token
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

# The Google OAuth web client ID is public (it is sent to every browser), so it has a built-in default.
DEFAULT_GOOGLE_CLIENT_ID = "156619701710-i9ek85egg7efv4n2sc15fnfef5iup277.apps.googleusercontent.com"
GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
DEFAULT_GOOGLE_CLOCK_SKEW_SECONDS = 10
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,99}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UserValidationError(ValueError):
    """A user field is missing or invalid."""


class UserNotFound(LookupError):
    """The requested user does not exist."""


class DuplicateUser(ValueError):
    """That username or email is already used."""


# ---------------------------------------------------------------- validation

def normalize_user(payload: object, *, creating: bool) -> dict:
    """Validate a create/update body. On update every field is optional."""
    if not isinstance(payload, dict):
        raise UserValidationError("A JSON object is required.")
    user: dict = {}
    if creating or "fullName" in payload:
        full_name = " ".join(str(payload.get("fullName") or "").split())
        if not full_name:
            raise UserValidationError("fullName is required.")
        if len(full_name) > 255:
            raise UserValidationError("fullName must not exceed 255 characters.")
        user["full_name"] = full_name
    if creating or "email" in payload:
        email = str(payload.get("email") or "").strip().lower()
        if not EMAIL_RE.fullmatch(email) or len(email) > 255:
            raise UserValidationError("email must be a valid email address.")
        user["email"] = email
    if creating or "username" in payload:
        username = str(payload.get("username") or "").strip().lower()
        if not USERNAME_RE.fullmatch(username):
            raise UserValidationError(
                "username must be 3-100 characters: letters, numbers, dot, dash or underscore."
            )
        user["username"] = username
    if creating or "isActive" in payload:
        is_active = payload.get("isActive", True)
        if not isinstance(is_active, bool):
            raise UserValidationError("isActive must be a boolean.")
        user["isActive"] = is_active
    if creating or "allProjects" in payload:
        all_projects = payload.get("allProjects", True)
        if not isinstance(all_projects, bool):
            raise UserValidationError("allProjects must be a boolean.")
        user["all_projects"] = all_projects
    if creating or "projectIds" in payload:
        ids = payload.get("projectIds", [])
        if not isinstance(ids, list) or any(type(i) is not int or i < 1 for i in ids):
            raise UserValidationError("projectIds must be a list of project ids.")
        user["project_ids"] = sorted(set(ids))
    return user


def public_user(user: dict) -> dict:
    created = user.get("created_at")
    return {
        "id": int(user["id"]),
        "fullName": user["full_name"],
        "email": user["email"],
        "username": user["username"],
        "isActive": bool(user["isActive"]),
        "isAdmin": bool(user.get("isAdmin")),
        "role": "admin" if user.get("isAdmin") else "user",
        "allProjects": bool(user.get("all_projects", True)),
        "projectIds": list(user.get("project_ids") or []),
        "createdAt": created.isoformat() if hasattr(created, "isoformat") else created,
    }


# ------------------------------------------------------------------- tokens

def auth_secret() -> str:
    """Token signing key: AUTH_SECRET when set, otherwise derived from DB_PASSWORD.

    Setting AUTH_SECRET explicitly is preferred (it can be rotated independently of the database).
    """
    secret = os.environ.get("AUTH_SECRET", "")
    if len(secret) >= 16:
        return secret
    db_password = os.environ.get("DB_PASSWORD", "")
    if db_password:
        return hmac.new(db_password.encode(), b"relay-auth-signing-key-v1", "sha256").hexdigest()
    raise KeyError("AUTH_SECRET")


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt="relay-access-token")


def issue_token(secret: str, email: str) -> str:
    """Signed access token for a Google-verified email. Role and status are read live from the database."""
    return _serializer(secret).dumps({"email": email})


def read_token(secret: str, token: str, max_age: int) -> str | None:
    """Return the email inside a valid, unexpired token, else None."""
    try:
        data = _serializer(secret).loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    email = data.get("email") if isinstance(data, dict) else None
    return email if isinstance(email, str) and email else None


# ------------------------------------------------------------- Google SSO

def verify_google_credential(credential: str, audience: str, clock_skew: int = DEFAULT_GOOGLE_CLOCK_SKEW_SECONDS) -> dict:
    """Verify a Google Identity Services ID token (signature, expiry, audience)."""
    return google_id_token.verify_oauth2_token(credential, GoogleRequest(), audience, clock_skew_in_seconds=clock_skew)


def verified_google_email(claims: dict) -> str | None:
    email = claims.get("email")
    if claims.get("iss") not in GOOGLE_ISSUERS or claims.get("email_verified") is not True or not isinstance(email, str) or not email:
        return None
    return email.strip().lower()


def diagnose_google_credential(credential: str, expected_audience: str) -> str:
    """A safe reason for a failed verification; never echoes the token."""
    import base64, json, time
    try:
        part = credential.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8"))
    except (IndexError, ValueError):
        return "Google returned a malformed ID token."
    if claims.get("aud") != expected_audience:
        return "This Google sign-in was issued for a different application (client ID mismatch)."
    if claims.get("iss") not in GOOGLE_ISSUERS:
        return "Google token issuer is invalid."
    try:
        if float(claims.get("exp", 0)) <= time.time():
            return "Google ID token has expired. Please sign in again."
    except (TypeError, ValueError):
        return "Google ID token has an invalid expiry time."
    return "Google ID token could not be verified."


# -------------------------------------------------------------------- stores

COLUMNS = "id, email, username, created_at, isActive, isAdmin, full_name, all_projects"


class MySQLUserStore:
    """relay_users table access. `connect` returns a new MySQL connection."""

    def __init__(self, connect: Callable):
        self._connect = connect

    def _run(self, work):
        connection = self._connect()
        try:
            cursor = connection.cursor(dictionary=True)
            try:
                result = work(cursor)
                connection.commit()
                return result
            except Exception:
                connection.rollback()
                raise
            finally:
                cursor.close()
        finally:
            connection.close()

    @staticmethod
    def _duplicate(exc: mysql.connector.IntegrityError) -> DuplicateUser:
        text = str(exc).lower()
        what = "email" if "email" in text else "username"
        return DuplicateUser(f"That {what} is already in use.")

    # Which projects a user may see: every project when all_projects is set, otherwise the rows
    # in relay_user_projects.
    @staticmethod
    def _with_projects(c, row: dict | None) -> dict | None:
        if row:
            c.execute("SELECT project_id FROM relay_user_projects WHERE user_id=%s ORDER BY project_id", (row["id"],))
            row["project_ids"] = [int(r["project_id"]) for r in c.fetchall()]
        return row

    @staticmethod
    def _set_projects(c, user_id: int, project_ids: list[int]) -> None:
        c.execute("DELETE FROM relay_user_projects WHERE user_id=%s", (user_id,))
        for project_id in project_ids:
            # Selecting from relay_projects skips ids that do not exist.
            c.execute(
                "INSERT INTO relay_user_projects (user_id, project_id) SELECT %s, id FROM relay_projects WHERE id=%s",
                (user_id, project_id),
            )

    def get_by_email(self, email: str) -> dict | None:
        def work(c):
            c.execute(f"SELECT {COLUMNS} FROM relay_users WHERE email=%s", (email,))
            return self._with_projects(c, c.fetchone())
        return self._run(work)

    def list_users(self) -> list[dict]:
        def work(c):
            c.execute(f"SELECT {COLUMNS} FROM relay_users ORDER BY full_name, id")
            rows = c.fetchall()
            c.execute("SELECT user_id, project_id FROM relay_user_projects ORDER BY project_id")
            links: dict[int, list[int]] = {}
            for link in c.fetchall():
                links.setdefault(int(link["user_id"]), []).append(int(link["project_id"]))
            for row in rows:
                row["project_ids"] = links.get(int(row["id"]), [])
            return rows
        return self._run(work)

    def create(self, fields: dict) -> dict:
        def work(c):
            try:
                c.execute(
                    "INSERT INTO relay_users (full_name, email, username, isActive, all_projects) VALUES (%s,%s,%s,%s,%s)",
                    (fields["full_name"], fields["email"], fields["username"], int(fields["isActive"]),
                     int(fields.get("all_projects", True))),
                )
            except mysql.connector.IntegrityError as exc:
                if exc.errno == 1062:
                    raise self._duplicate(exc) from exc
                raise
            user_id = c.lastrowid
            self._set_projects(c, user_id, fields.get("project_ids", []))
            c.execute(f"SELECT {COLUMNS} FROM relay_users WHERE id=%s", (user_id,))
            return self._with_projects(c, c.fetchone())
        return self._run(work)

    def update(self, user_id: int, fields: dict) -> dict:
        allowed = ("full_name", "email", "username", "isActive", "all_projects")
        items = [(k, int(v) if isinstance(v, bool) else v) for k, v in fields.items() if k in allowed]

        def work(c):
            if items:
                try:
                    c.execute(
                        f"UPDATE relay_users SET {', '.join(k + '=%s' for k, _ in items)} WHERE id=%s",
                        (*[v for _, v in items], user_id),
                    )
                except mysql.connector.IntegrityError as exc:
                    if exc.errno == 1062:
                        raise self._duplicate(exc) from exc
                    raise
            c.execute(f"SELECT {COLUMNS} FROM relay_users WHERE id=%s", (user_id,))
            row = c.fetchone()
            if not row:
                raise UserNotFound(f"User {user_id} was not found.")
            if "project_ids" in fields:
                self._set_projects(c, user_id, fields["project_ids"])
            return self._with_projects(c, row)
        return self._run(work)

    def delete(self, user_id: int) -> None:
        def work(c):
            c.execute("DELETE FROM relay_users WHERE id=%s", (user_id,))
            if c.rowcount == 0:
                raise UserNotFound(f"User {user_id} was not found.")
            c.execute("DELETE FROM relay_user_projects WHERE user_id=%s", (user_id,))
        self._run(work)


class MemoryUserStore:
    """Same interface as MySQLUserStore, in memory. Used by tests."""

    def __init__(self):
        self._rows: dict[int, dict] = {}
        self._next = 1

    def _clash(self, fields, ignore=None):
        for row in self._rows.values():
            if row["id"] == ignore:
                continue
            for key in ("username", "email"):
                if key in fields and row[key] == fields[key]:
                    raise DuplicateUser(f"That {key} is already in use.")

    def get_by_email(self, email):
        row = next((r for r in self._rows.values() if r["email"] == email), None)
        return dict(row) if row else None

    def list_users(self):
        return [dict(r) for r in sorted(self._rows.values(), key=lambda r: (r["full_name"], r["id"]))]

    def create(self, fields):
        self._clash(fields)
        row = {"isAdmin": False, "all_projects": True, "project_ids": [], **fields, "id": self._next, "created_at": None}
        self._rows[self._next] = row
        self._next += 1
        return dict(row)

    def update(self, user_id, fields):
        row = self._rows.get(user_id)
        if not row:
            raise UserNotFound(f"User {user_id} was not found.")
        self._clash(fields, ignore=user_id)
        row.update(fields)
        return dict(row)

    def delete(self, user_id):
        if user_id not in self._rows:
            raise UserNotFound(f"User {user_id} was not found.")
        del self._rows[user_id]
