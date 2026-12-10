"""Azure Functions entry point wrapping the Flask application."""
import json
import logging

import azure.functions as func

try:
    from app import app as flask_app

    app = func.WsgiFunctionApp(app=flask_app.wsgi_app, http_auth_level=func.AuthLevel.ANONYMOUS)
except Exception as exc:  # noqa: BLE001 - keep the host serving so the failure is visible
    # If the application cannot be imported (missing package, wrong Python version, ...), the host
    # would otherwise register no functions and answer every request with an empty 404.
    logging.exception("Relay backend failed to start")
    _detail = f"{type(exc).__name__}: {exc}"
    app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

    @app.route(route="{*route}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
    def startup_error(req: func.HttpRequest) -> func.HttpResponse:
        body = {"success": False, "message": "Relay backend failed to start.", "error": _detail}
        return func.HttpResponse(json.dumps(body), status_code=500, mimetype="application/json")
