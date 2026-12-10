# Relay Backend

Small Flask API hosted by Azure Functions for storing SAP Relay projects in Azure Database for
MySQL.

## Project layout

```text
app.py                 Flask API and MySQL access
users.py               Managed users (relay_users) and admin tokens
function_app.py        Azure Functions WSGI entry point
host.json              Azure Functions host configuration
requirements.txt       Production dependencies
deploy.ps1             Deployment command
```

Generated caches, local virtual environments, `.env`, local tooling, and documentation are
excluded from the Azure deployment by `.funcignore`.

## API

| Method | Path | Access | Purpose |
| --- | --- | --- | --- |
| GET | `/api/health` | public | Service check |
| GET | `/api/auth/config` | public | `{googleClientId}` for the web page |
| POST | `/api/auth/google` | public | `{credential}` (Google ID token) → `{token, user}` |
| GET | `/api/auth/me` | signed in | Current user (role is read live from the database) |
| GET | `/api/projects` | signed in | List projects |
| POST | `/api/projects` | admin | Create (no `id`) or update (with `id`) a project |
| GET | `/api/users` | admin | List users |
| POST | `/api/users` | admin | Create a user |
| PUT | `/api/users/<id>` | admin | Update a user (any subset of fields) |
| DELETE | `/api/users/<id>` | admin | Delete a user |

Calls other than health/config/google send `Authorization: Bearer <token>` from `/api/auth/google`.

Project body:

```json
{ "projectName": "ALM demo", "applicationUrl": "https://alm-demo.example.com",
  "sapSystem": "https://sap-host.example.com:44300", "isActive": true, "projectType": "B" }
```

`projectType` is stored in `relay_projects.project_type`: `B` (default) or `C`. `sapSystem` is required for `B` and optional for `C`. Database schema
changes are managed outside this repository.

User body (stored in `relay_users`; no password or role is stored there):

```json
{ "fullName": "Asha Rao", "email": "asha.rao@example.com", "username": "asha.rao", "isActive": true,
  "allProjects": false, "projectIds": [4, 5] }
```

Project access: with `allProjects` true (default) the user sees every active project; otherwise only
those in `projectIds`, stored in `relay_user_projects`. Administrators always see all projects.
`GET /api/projects` applies this on the server. Required schema:

```sql
ALTER TABLE relay_users ADD COLUMN all_projects TINYINT(1) NOT NULL DEFAULT 1;
CREATE TABLE relay_user_projects (
  user_id BIGINT NOT NULL,
  project_id BIGINT NOT NULL,
  PRIMARY KEY (user_id, project_id)
);
```

### Sign-in

Google SSO only (`POST /api/auth/google`). The web page sends the Google Identity Services ID token as
`credential`; the backend verifies it against the Google client ID (signature, expiry, audience, verified
email) and looks the email up in `relay_users`:

- active row → signed in; **administrator** when `relay_users.isAdmin = 1`, otherwise a regular user;
- no row, or `isActive = 0` → 403.

`isAdmin` is set directly in the database, never through the API:

```sql
UPDATE relay_users SET isAdmin = 1 WHERE email = 'you@company.com';
```

Role and active status are read from the database on every request, so deactivating a user or clearing
`isAdmin` takes effect immediately. Database schema changes are managed outside this repository.

No extra app settings are required: the Google client ID (public) has a built-in default, and the token
signing key is derived from `DB_PASSWORD` unless you set `AUTH_SECRET` (16+ random characters;
rotating either signs everyone out). `GOOGLE_CLIENT_ID` and `TOKEN_TTL_HOURS` (default 12) are optional
overrides. In Google Cloud Console, add every site origin that hosts the web page (for example
`http://localhost:5173` and your Static Web App URL) to the OAuth client's **Authorized JavaScript origins**.

## Local development

```powershell
cd C:\Repo\RELAY-BACKEND
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python app.py
```

Set `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, and `DB_PORT` in `.env`.
Never commit `.env`.

## Azure Functions deployment

Prerequisites:

- Azure CLI
- Azure Functions Core Tools v4
- Python 3.11 virtual environment
- An existing Linux Function App using Python 3.11

Sign in and configure secrets as Function App settings:

```powershell
az login

az functionapp config appsettings set `
  --resource-group <RESOURCE_GROUP> `
  --name <FUNCTION_APP_NAME> `
  --settings `
    DB_HOST=<MYSQL_HOST> `
    DB_USER=<MYSQL_USER> `
    DB_PASSWORD=<MYSQL_PASSWORD> `
    DB_NAME=fsnxt_testing `
    DB_PORT=3306
```

Ensure the required `relay_projects` and `relay_users` tables already exist in the configured database.

Activate the virtual environment and deploy from the project root:

```powershell
.venv\Scripts\Activate.ps1
.\deploy.ps1
```

### Deploying without the Azure CLI (zip upload)

```powershell
py -3.11 build_zip.py        # writes relay-backend-deploy.zip (Linux / Python 3.11 packages included)
```

Upload `relay-backend-deploy.zip` the same way as before. The Function App must run **Python 3.11**.
If the app cannot start (missing package, wrong Python version), every route answers `500` with
`{"message": "Relay backend failed to start.", "error": "..."}` instead of an empty 404, so the cause is
visible at `/api/health`.

Verify the deployment:

```powershell
Invoke-RestMethod https://relay-backend.azurewebsites.net/api/health
```

The Azure Function must also have network access through the Azure MySQL firewall or private
network configuration. Do not put database credentials in source control or in the relay client.
