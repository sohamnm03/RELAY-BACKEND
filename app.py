"""Relay project API backed by Azure Database for MySQL."""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

import mysql.connector
from dotenv import load_dotenv
from google.auth.exceptions import GoogleAuthError, TransportError
from flask import Flask, jsonify, request

import users as user_lib

load_dotenv()

DATABASE_ROUTE_ID_RE = re.compile(r"^db([0-9]{1,14})$")
# Keys stored in relay_projects.project_type. Add a new type here and in the web page's dropdown.
PROJECT_TYPES = ("B", "C")
DEFAULT_PROJECT_TYPE = "B"
# Values stored under the former names.
LEGACY_PROJECT_TYPES = {"SAP+WEB": "B", "SAP": "B", "WEB": "C"}
HOST_RE = re.compile(r"^[A-Za-z0-9.*\-:\[\]]+$")


class ValidationError(ValueError):
    """A request field is missing or invalid."""


class ProjectNotFound(LookupError):
    """The requested project does not exist."""


def get_connection():
    return mysql.connector.connect(
        host=os.environ["DB_HOST"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
        port=int(os.environ.get("DB_PORT", "3306")),
        connection_timeout=10,
    )


def normalize_application_url(value: object) -> str:
    application_url = str(value or "").strip().lower()
    if not application_url or application_url == "*":
        return "*"
    if "://" not in application_url:
        prefix = "http://" if application_url.startswith(("localhost", "127.", "[::1]")) else "https://"
        application_url = prefix + application_url
    parsed = urlsplit(application_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise ValidationError("applicationUrl must be an HTTP(S) application origin or '*'.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValidationError("applicationUrl must contain only the application origin.")
    host = parsed.netloc
    if not HOST_RE.fullmatch(host):
        raise ValidationError("applicationUrl contains invalid characters.")
    if parsed.scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    if parsed.scheme == "http" and host.endswith(":80"):
        host = host[:-3]
    normalized = f"{parsed.scheme}://{host}"
    if len(normalized) > 255:
        raise ValidationError("applicationUrl is too long.")
    return normalized


def normalize_sap_system(value: object) -> str:
    sap_system = str(value or "").strip().rstrip("/")
    if not sap_system:
        raise ValidationError("sapSystem is required.")
    if "://" not in sap_system:
        sap_system = "https://" + sap_system
    parsed = urlsplit(sap_system)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValidationError("sapSystem must be a valid HTTP(S) SAP origin.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValidationError("sapSystem must contain only the SAP origin.")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if len(origin) > 2048:
        raise ValidationError("sapSystem is too long.")
    return origin


def database_id_from_payload(payload: dict) -> int | None:
    raw_id = payload.get("id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
        return raw_id
    match = DATABASE_ROUTE_ID_RE.fullmatch(str(raw_id or ""))
    return int(match.group(1)) if match else None


def read_project_type(stored: object) -> str:
    value = LEGACY_PROJECT_TYPES.get(stored, stored)
    return value if value in PROJECT_TYPES else DEFAULT_PROJECT_TYPE


def normalize_project_type(value: object) -> str | None:
    """Return the stored key, or None when the field was not sent."""
    if value is None:
        return None
    project_type = str(value).strip().upper()
    if project_type not in PROJECT_TYPES:
        raise ValidationError(f"projectType must be one of: {', '.join(PROJECT_TYPES)}.")
    return project_type


def normalize_project(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValidationError("A JSON object is required.")
    project_name = str(payload.get("projectName") or payload.get("name") or "").strip()
    if not project_name:
        raise ValidationError("projectName is required.")
    if len(project_name) > 80:
        raise ValidationError("projectName must not exceed 80 characters.")
    is_active = payload.get("isActive", payload.get("enabled", True))
    if not isinstance(is_active, bool):
        raise ValidationError("isActive must be a boolean.")
    project_type = normalize_project_type(payload.get("projectType"))
    sap_system = payload.get("sapSystem", payload.get("target"))
    # C projects have no SAP system; one that is sent is still validated and kept.
    if project_type == "C" and not str(sap_system or "").strip():
        sap_system = ""
    else:
        sap_system = normalize_sap_system(sap_system)
    return {
        "databaseId": database_id_from_payload(payload),
        "projectName": project_name,
        "applicationUrl": normalize_application_url(payload.get("applicationUrl", payload.get("source"))),
        "sapSystem": sap_system,
        "isActive": is_active,
        "projectType": project_type,
    }


def row_to_project(row: dict) -> dict:
    return {
        "id": int(row["id"]),
        "projectName": row["project_name"],
        "applicationUrl": row["application_url"],
        "sapSystem": row["sap_system"] or "",
        "isActive": bool(row["isActive"]),
        # Former names read as their replacement; empty or unknown values read as the default.
        "projectType": read_project_type(row.get("project_type")),
    }


def upsert_project(project: dict) -> tuple[dict, bool]:
    connection = get_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        try:
            database_id = project["databaseId"]
            if database_id is None:
                cursor.execute(
                    "INSERT INTO relay_projects (project_name, application_url, sap_system, isActive, project_type) VALUES (%s, %s, %s, %s, %s)",
                    (project["projectName"], project["applicationUrl"], project["sapSystem"], int(project["isActive"]),
                     project["projectType"] or DEFAULT_PROJECT_TYPE),
                )
                database_id = cursor.lastrowid
                created = True
            else:
                cursor.execute(
                    "UPDATE relay_projects SET project_name=%s, application_url=%s, sap_system=%s, isActive=%s, project_type=COALESCE(%s, project_type) WHERE id=%s",
                    (project["projectName"], project["applicationUrl"], project["sapSystem"], int(project["isActive"]), project["projectType"], database_id),
                )
                created = False
            cursor.execute(
                "SELECT id, project_name, application_url, sap_system, isActive, project_type FROM relay_projects WHERE id=%s",
                (database_id,),
            )
            saved = cursor.fetchone()
            if not saved:
                if created:
                    raise mysql.connector.Error("Saved project could not be read back.")
                raise ProjectNotFound(f"Project {database_id} was not found.")
            connection.commit()
            return row_to_project(saved), created
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
    finally:
        connection.close()


def fetch_projects() -> list[dict]:
    connection = get_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT id, project_name, application_url, sap_system, isActive, project_type FROM relay_projects ORDER BY project_name, id"
            )
            return [row_to_project(row) for row in cursor.fetchall()]
        finally:
            cursor.close()
    finally:
        connection.close()


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        PROJECT_UPSERTER=upsert_project,
        PROJECT_FETCHER=fetch_projects,
        USER_STORE=None,  # created lazily so importing the app never touches the database
        AUTH_SECRET=None,  # defaults to the AUTH_SECRET environment variable
        GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_SSO_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID") or user_lib.DEFAULT_GOOGLE_CLIENT_ID,
        GOOGLE_CLOCK_SKEW_SECONDS=int(os.environ.get("GOOGLE_CLOCK_SKEW_SECONDS", str(user_lib.DEFAULT_GOOGLE_CLOCK_SKEW_SECONDS))),
        GOOGLE_TOKEN_VERIFIER=user_lib.verify_google_credential,
        TOKEN_TTL_SECONDS=int(os.environ.get("TOKEN_TTL_HOURS", "12")) * 3600,
    )
    if test_config:
        app.config.update(test_config)

    def store():
        if app.config["USER_STORE"] is None:
            app.config["USER_STORE"] = user_lib.MySQLUserStore(get_connection)
        return app.config["USER_STORE"]

    def secret() -> str:
        return app.config["AUTH_SECRET"] or user_lib.auth_secret()

    def fail(message: str, status: int):
        return jsonify({"success": False, "message": message}), status

    def unavailable(what: str):
        app.logger.exception("Could not %s", what)
        return fail("Service is unavailable.", 503)

    def authenticate(admin_only: bool = False):
        """Return (user_row, None) for a valid sign-in, else (None, error response).

        The user is re-read from relay_users on every request, so deactivating a user or clearing
        isAdmin takes effect immediately.
        """
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            return None, fail("Sign-in is required.", 401)
        try:
            email = user_lib.read_token(secret(), token, app.config["TOKEN_TTL_SECONDS"])
            if not email:
                return None, fail("Your session has expired. Please sign in again.", 401)
            row = store().get_by_email(email)
        except (mysql.connector.Error, KeyError, ValueError):
            return None, unavailable("verify access token")
        if not row or not row["isActive"]:
            return None, fail("Your account is no longer active.", 401)
        if admin_only and not row.get("isAdmin"):
            return None, fail("Administrator access is required.", 403)
        return row, None

    def require_admin():
        return authenticate(admin_only=True)[1]

    @app.get("/api/health")
    def health():
        return jsonify({"success": True, "service": "relay-backend"})

    # ------------------------------------------------------------------ auth
    @app.get("/api/auth/config")
    def auth_config():
        """Public sign-in settings the web page needs (the Google client ID is not a secret)."""
        return jsonify({"success": True, "googleClientId": app.config["GOOGLE_CLIENT_ID"] or None})

    @app.post("/api/auth/google")
    def google_login():
        body = request.get_json(silent=True)
        credential = body.get("credential") if isinstance(body, dict) else None
        if not isinstance(credential, str) or not credential:
            return fail("Google credential is required.", 400)
        client_id = app.config["GOOGLE_CLIENT_ID"]
        if not client_id:
            app.logger.error("GOOGLE_CLIENT_ID is not configured")
            return fail("Google sign-in is not configured on the server.", 503)
        try:
            claims = app.config["GOOGLE_TOKEN_VERIFIER"](credential, client_id, app.config["GOOGLE_CLOCK_SKEW_SECONDS"])
        except TransportError:
            app.logger.exception("Google signing keys could not be reached")
            return fail("Google verification service is unavailable. Please try again.", 503)
        except (GoogleAuthError, ValueError):
            app.logger.warning("Google credential verification failed", exc_info=True)
            return fail(user_lib.diagnose_google_credential(credential, client_id), 401)

        email = user_lib.verified_google_email(claims)
        if not email:
            return fail("Google email could not be verified.", 401)
        try:
            row = store().get_by_email(email)
            if not row:
                return fail("No account is registered for this Google email. Ask an administrator to add you.", 403)
            if not row["isActive"]:
                return fail("This account is inactive. Please contact an administrator.", 403)
            token = user_lib.issue_token(secret(), email)
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("sign in with Google")
        return jsonify({"success": True, "token": token, "user": user_lib.public_user(row)})

    @app.get("/api/auth/me")
    def me():
        row, error = authenticate()
        return error or jsonify({"success": True, "user": user_lib.public_user(row)})

    # -------------------------------------------------------------- projects
    @app.get("/api/projects")
    def list_projects():
        user, error = authenticate()
        if error:
            return error
        try:
            projects = app.config["PROJECT_FETCHER"]()
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("fetch relay projects")
        if not user.get("isAdmin"):
            # Users only receive active projects they have been given access to.
            allowed = None if user.get("all_projects", True) else set(user.get("project_ids") or [])
            projects = [p for p in projects if p["isActive"] and (allowed is None or p["id"] in allowed)]
        return jsonify({"success": True, "projects": projects})

    @app.post("/api/projects")
    def save_project():
        error = require_admin()
        if error:
            return error
        try:
            project = normalize_project(request.get_json(silent=True))
        except ValidationError as exc:
            return fail(str(exc), 400)
        try:
            saved, created = app.config["PROJECT_UPSERTER"](project)
        except ProjectNotFound as exc:
            return fail(str(exc), 404)
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("save relay project")
        return jsonify({"success": True, "created": created, "project": saved}), 201 if created else 200

    # ----------------------------------------------------------------- users
    @app.get("/api/users")
    def list_users():
        error = require_admin()
        if error:
            return error
        try:
            rows = store().list_users()
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("list users")
        return jsonify({"success": True, "users": [user_lib.public_user(r) for r in rows]})

    @app.post("/api/users")
    def create_user():
        error = require_admin()
        if error:
            return error
        try:
            row = store().create(user_lib.normalize_user(request.get_json(silent=True), creating=True))
        except user_lib.UserValidationError as exc:
            return fail(str(exc), 400)
        except user_lib.DuplicateUser as exc:
            return fail(str(exc), 409)
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("create user")
        return jsonify({"success": True, "user": user_lib.public_user(row)}), 201

    @app.put("/api/users/<int:user_id>")
    def update_user(user_id: int):
        error = require_admin()
        if error:
            return error
        try:
            row = store().update(user_id, user_lib.normalize_user(request.get_json(silent=True), creating=False))
        except user_lib.UserValidationError as exc:
            return fail(str(exc), 400)
        except user_lib.UserNotFound as exc:
            return fail(str(exc), 404)
        except user_lib.DuplicateUser as exc:
            return fail(str(exc), 409)
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("update user")
        return jsonify({"success": True, "user": user_lib.public_user(row)})

    @app.delete("/api/users/<int:user_id>")
    def delete_user(user_id: int):
        error = require_admin()
        if error:
            return error
        try:
            store().delete(user_id)
        except user_lib.UserNotFound as exc:
            return fail(str(exc), 404)
        except (mysql.connector.Error, KeyError, ValueError):
            return unavailable("delete user")
        return jsonify({"success": True})

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True, use_reloader=False)
