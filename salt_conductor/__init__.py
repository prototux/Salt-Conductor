"""Salt Conductor - a Flask web console for SaltStack (salt-api, gitfs, git_pillar, DB pillar, OpenBao)."""

import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

import psycopg
from flask import Flask, g, jsonify, render_template, request
from markupsafe import Markup, escape
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from . import db
from .config import Config
from .core import cached, check_csrf, csrf_token, git_source, load_user, only_user, user_key, wants_json
from .gitcache import SOURCES
from .salt_utils import jid_to_datetime, keys
from .saltapi import SaltAPIError, SaltAuthError


def create_app(config_object=Config):
    app = Flask(__name__)
    app.config.from_object(config_object)
    app.permanent_session_lifetime = timedelta(hours=12)
    logging.basicConfig(level=app.config["LOG_LEVEL"], format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = _persistent_secret_key(app.config["DATA_DIR"])
    if app.config["PROXY_FIX"]:
        hops = app.config["PROXY_FIX"]
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)

    if app.config["GIT_SOURCE"] not in SOURCES:
        raise ValueError(f"CONDUCTOR_GIT_SOURCE must be one of: {', '.join(SOURCES)}")

    db.init_db(app)

    from .views import (  # pylint: disable=import-outside-toplevel
        audit, auth, compliance, dashboard, events, gitviews, grains, jobs, keys, minions,
        pillar_db, run, schedules, system, vault,
    )

    for bp in (auth.bp, dashboard.bp, minions.bp, keys.bp, run.bp, jobs.bp, gitviews.states_bp,
               gitviews.pillar_bp, pillar_db.bp, vault.bp, events.bp, schedules.bp, grains.bp,
               compliance.bp, audit.bp, system.bp):
        app.register_blueprint(bp)

    @app.route("/healthz")
    def healthz():
        """Unauthenticated liveness/readiness probe for containers and load balancers."""
        ok = db.available()
        return jsonify(status="ok" if ok else "degraded", database=ok), 200 if ok else 503

    @app.before_request
    def _before():
        if request.endpoint in ("static", "healthz"):
            return None
        load_user()
        return check_csrf()

    @app.after_request
    def _headers(resp):
        _security_headers(resp)
        return resp

    @app.context_processor
    def _ctx():
        return {
            "csrf_token": csrf_token,
            "csp_nonce": _csp_nonce,
            "site_name": app.config["SITE_NAME"],
            "short_name": app.config["SHORT_NAME"],
            "now": datetime.now(timezone.utc),
            "git_source": git_source,
            "nav": _nav_counters() if g.get("user") else {},
        }

    register_filters(app)

    _register_error_handlers(app)
    return app


def _error(code, title, message):
    if wants_json():
        return jsonify(error=message), code
    return render_template("error.html", code=code, title=title, message=message), code


def _register_error_handlers(app):
    messages = {404: "The page you are looking for does not exist.",
                500: "Unexpected error, see the Salt Conductor log."}

    @app.errorhandler(HTTPException)
    def _http_error(err):
        if err.code is None or err.code < 400:  # redirects are HTTP exceptions too
            return err
        return _error(err.code, err.name, messages.get(err.code, str(err.description)))

    @app.errorhandler(psycopg.OperationalError)
    def _database_error(err):
        app.logger.error("database unavailable: %s", err)
        return _error(503, "Database unavailable", "Salt Conductor cannot reach its PostgreSQL database.")

    @app.errorhandler(SaltAPIError)
    def _salt_error(err):
        if isinstance(err, SaltAuthError) or err.status == 403:
            return _error(403, "Not allowed",
                          "Salt external_auth denied an operation needed by this page for your account.")
        return _error(502, "Salt API error", str(err))


def _csp_nonce():
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


def _security_headers(resp):
    """The pages show data sent by minions: if some of it ever reaches the HTML unescaped, the
    Content-Security-Policy keeps it from running as a script with the user's rights."""
    resp.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src 'self' 'nonce-{_csp_nonce()}'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    if request.endpoint != "static":
        # job results and revealed secrets must not stay in browser or proxy caches
        resp.headers["Cache-Control"] = "no-store"


def _persistent_secret_key(data_dir):
    """Generate the session signing key once and share it between workers and restarts."""
    path = os.path.join(data_dir, "secret_key")
    os.makedirs(data_dir, exist_ok=True)
    if not os.path.exists(path):
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(secrets.token_hex(32))
        os.chmod(tmp, 0o600)
        try:
            os.link(tmp, path)  # atomic: the first worker wins, the others read its key
        except FileExistsError:
            pass
        finally:
            os.unlink(tmp)
    with open(path, encoding="ascii") as fh:
        return fh.read().strip()


def _nav_counters():
    """Counters shown in the topbar/side menu (cheap, cached)."""
    out = {"pending_keys": 0, "failed_jobs": 0, "failed_list": []}
    try:
        out["pending_keys"] = len(keys().get("minions_pre", []))
    except Exception:  # pylint: disable=broad-except
        pass

    def failed():
        return db.query(
            """
            SELECT r.jid, r.id, r.fun, r.alter_time FROM conductor_returns r
            WHERE NOT r.ok AND r.alter_time > now() - interval '24 hours'
              AND r.fun NOT LIKE 'runner.vault.%%'
              AND (%(user)s::text IS NULL
                   OR EXISTS (SELECT 1 FROM conductor_jobs j WHERE j.jid = r.jid AND j."user" = %(user)s))
            ORDER BY r.alter_time DESC LIMIT 50
            """,
            {"user": only_user()},
        )

    try:
        rows = cached(user_key("nav_failed"), 15, failed)
        out["failed_jobs"] = len(rows)
        out["failed_list"] = rows[:6]
    except Exception:  # pylint: disable=broad-except
        pass
    return out


def register_filters(app):
    @app.template_filter("tojson_pretty")
    def tojson_pretty(value):
        return json.dumps(value, indent=2, sort_keys=True, default=str)

    @app.template_filter("timeago")
    def timeago(value):
        if not value:
            return "never"
        if isinstance(value, (int, float)):
            value = datetime.fromtimestamp(value, tz=timezone.utc)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - value
        secs = int(delta.total_seconds())
        if secs < 0:
            return "in the future"
        for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
            if secs >= size:
                return f"{secs // size}{unit} ago"
        return f"{secs}s ago"

    @app.template_filter("dt")
    def dt(value, fmt="%Y-%m-%d %H:%M:%S"):
        if not value:
            return ""
        if isinstance(value, (int, float)):
            value = datetime.fromtimestamp(value, tz=timezone.utc)
        return value.strftime(fmt)

    @app.template_filter("filesize")
    def filesize(value):
        value = float(value or 0)
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024:
                return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
            value /= 1024
        return f"{value:.1f} TB"

    @app.template_filter("status_badge")
    def status_badge(status):
        cls = {"up": "success", "down": "danger", "unknown": "secondary", "accepted": "success",
               "pending": "warning", "rejected": "danger", "denied": "dark"}.get(status, "secondary")
        return Markup(f'<span class="badge badge-soft-{cls}">{escape(status)}</span>')

    @app.template_filter("jid_time")
    def jid_time(jid):
        value = jid_to_datetime(jid)
        return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""
