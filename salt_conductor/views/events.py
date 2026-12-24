import json
import re
import time

import requests
from flask import Blueprint, Response, g, jsonify, render_template, request, stream_with_context

from .. import db
from ..core import admin_required, api_errors, login_required, only_user, page_arg, salt_client
from ..saltapi import SaltAPIError

bp = Blueprint("events", __name__)


@bp.route("/events")
@login_required
def index():
    return render_template("events/index.html", page_title="Event bus")


def _own_events(events, user):
    """Keep the events of the user's own jobs: salt-api sends the whole bus, results of other
    users' commands included, to any valid token."""
    jids = {r["jid"] for r in db.query(
        "SELECT jid FROM conductor_jobs WHERE \"user\" = %s ORDER BY jid DESC LIMIT 200", (user,))}
    for event in events:
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        # only the event published by the master names the owner, returns just carry the job ID
        if re.fullmatch(r"salt/(job|run|wheel)/\d+/new", event.get("tag", "")) and data.get("user") == user:
            jids.add(data.get("jid"))
        if data.get("jid") in jids:
            yield event


@bp.route("/api/events/stream")
@login_required
def stream():
    """Proxy the salt-api /events SSE stream using the user's token (never exposed to the browser)."""
    token = g.user["salt_token"]
    client = salt_client()
    user = only_user()

    def generate():
        yield "retry: 3000\n\n"
        while True:
            try:
                events = client.events(token)
                for event in _own_events(events, user) if user else events:
                    yield f"data: {json.dumps(event, default=str)}\n\n"
                yield ": keepalive\n\n"
                time.sleep(1)  # don't spin if salt-api closes the stream at once
            except SaltAPIError as exc:
                yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
                return
            except (requests.RequestException, GeneratorExit):
                return

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return Response(stream_with_context(generate()), mimetype="text/event-stream", headers=headers)


@bp.route("/api/events/history")
@admin_required
@api_errors
def history():
    tag = request.args.get("tag", "").strip()
    q = request.args.get("q", "").strip()
    page = page_arg()
    where, params = ["TRUE"], []
    if tag:
        where.append("tag LIKE %s")
        params.append(tag.replace("*", "%") + ("%" if "*" not in tag else ""))
    if q:
        where.append("data::text ILIKE %s")
        params.append(f"%{q}%")
    rows = db.query(
        f"SELECT id, tag, data, alter_time, master_id, count(*) OVER() AS total FROM salt_events "
        f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT 50 OFFSET %s",
        params + [(page - 1) * 50],
    )
    total = rows[0]["total"] if rows else 0
    for r in rows:
        r["alter_time"] = r["alter_time"].isoformat()
        r.pop("total", None)
    return jsonify(rows=rows, total=total, page=page)
