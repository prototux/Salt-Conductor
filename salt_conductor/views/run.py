from flask import Blueprint, g, jsonify, render_template, request

from .. import db
from ..core import api_errors, audit, audited, cached, json_body, login_required, salt
from ..salt_utils import TARGET_TYPES, keys, minion_status, parse_args

bp = Blueprint("run", __name__)

CLIENTS = [
    ("local", "Execution (sync)"),
    ("local_async", "Execution (async)"),
    ("local_batch", "Execution (batch)"),
    ("runner", "Runner"),
    ("runner_async", "Runner (async)"),
    ("wheel", "Wheel"),
]


@bp.route("/run")
@login_required
def index():
    saved = db.query(
        "SELECT * FROM conductor_saved_commands WHERE owner = %s OR shared ORDER BY name", (g.user["username"],)
    )
    return render_template("run/index.html", page_title="Run command", target_types=TARGET_TYPES,
                           clients=CLIENTS, saved=saved, minions=keys().get("minions", []))


def _pick_minion():
    up = minion_status().get("up", [])
    if up:
        return up[0]
    accepted = keys().get("minions", [])
    return accepted[0] if accepted else None


def _master_docs(kind):
    """{function: docstring} of every runner or wheel function."""

    def load():
        docs = salt().runner(f"doc.{kind}")
        return docs if isinstance(docs, dict) else {}

    return cached(f"doc:{kind}", 600, load, keep_empty=False)


def _functions(kind):
    """Sorted function names; kind is exec, state, runner or wheel."""
    if kind in ("runner", "wheel"):
        return sorted(_master_docs(kind))

    def load():
        mid = _pick_minion()
        if not mid:
            return []
        fun = "sys.list_state_functions" if kind == "state" else "sys.list_functions"
        ret = salt().local(mid, fun, tgt_type="list", timeout=15).get(mid)
        return sorted(ret) if isinstance(ret, list) else []

    # an empty list means that no minion answered: ask again next time
    return cached(f"funcs:{kind}", 600, load, keep_empty=False)


def _docs(kind, name):
    if kind in ("runner", "wheel"):
        return {k: v for k, v in _master_docs(kind).items() if k == name or k.startswith(name + ".")}
    mid = _pick_minion()
    if not mid or not name:
        return {}
    fun = "sys.state_doc" if kind == "state" else "sys.doc"
    return salt().local(mid, fun, arg=[name], tgt_type="list", timeout=15).get(mid) or {}


def _kind_arg():
    """?kind= (documentation page) or ?client= (run form) as a function kind."""
    kind = request.args.get("kind")
    if kind is None:
        client = request.args.get("client", "local")
        return next((k for k in ("runner", "wheel") if client.startswith(k)), "exec")
    if kind not in ("exec", "state", "runner", "wheel"):
        raise ValueError("Unknown kind of function")
    return kind


@bp.route("/api/functions")
@bp.route("/api/docs/modules")
@login_required
@api_errors
def api_functions():
    return jsonify(_functions(_kind_arg()))


@bp.route("/api/doc")
@bp.route("/api/docs/doc")
@login_required
@api_errors
def api_doc():
    name = request.args.get("fun") or request.args.get("name", "")
    return jsonify(_docs(_kind_arg(), name.strip()) if name.strip() else {})


@bp.route("/api/run", methods=["POST"])
@login_required
@api_errors
def api_run():
    body = json_body()
    client = body.get("client", "local")
    fun = (body.get("fun") or "").strip()
    if not fun:
        raise ValueError("Function is required")
    tgt = (body.get("tgt") or "").strip()
    tgt_type = body.get("tgt_type", "glob")
    arg, kwarg = parse_args(body.get("args", ""))
    if body.get("test"):
        kwarg["test"] = True
    timeout = int(body.get("timeout") or 0) or None
    details = {"client": client, "fun": fun, "tgt": tgt, "tgt_type": tgt_type, "arg": arg, "kwarg": kwarg}
    s = salt()
    with audited("run", tgt or fun, details) as details:
        if client == "local":
            if not tgt:
                raise ValueError("Target is required")
            result = s.local(tgt, fun, arg=arg, kwarg=kwarg, tgt_type=tgt_type, timeout=timeout, full_return=True)
            out = {"result": result, "full_return": True}
        elif client == "local_async":
            ret = s.local_async(tgt, fun, arg=arg, kwarg=kwarg, tgt_type=tgt_type)
            out = {"jid": ret.get("jid"), "minions": ret.get("minions", [])}
            details["jid"] = out["jid"]
        elif client == "local_batch":
            batch = details["batch"] = body.get("batch") or "25%"
            out = {"result": s.local_batch(tgt, fun, batch, arg=arg, kwarg=kwarg, tgt_type=tgt_type, timeout=timeout)}
        elif client == "runner":
            out = {"result": s.runner(fun, arg=arg, kwarg=kwarg, timeout=max(timeout or 0, 300)), "single": True}
        elif client == "runner_async":
            ret = s.runner_async(fun, arg=arg, kwarg=kwarg)
            out = {"jid": ret.get("jid"), "tag": ret.get("tag")}
            details["jid"] = out["jid"]
        elif client == "wheel":
            out = {"result": s.wheel(fun, arg=arg, kwarg=kwarg), "single": True}
        else:
            raise ValueError("Unsupported client")
    return jsonify(out)


@bp.route("/api/preview-target", methods=["POST"])
@login_required
@api_errors
def api_preview():
    body = json_body()
    ret = salt().local(body.get("tgt", "*"), "test.true", tgt_type=body.get("tgt_type", "glob"), timeout=5)
    return jsonify(sorted(ret.keys()))


# -- saved commands -----------------------------------------------------------
@bp.route("/api/saved", methods=["POST"])
@login_required
@api_errors
def api_save():
    b = json_body()
    if not b.get("name") or not b.get("fun"):
        raise ValueError("Name and function are required")
    arg, kwarg = parse_args(b.get("args", ""))
    row = db.query_one(
        """INSERT INTO conductor_saved_commands (name, description, client, tgt, tgt_type, fun, arg, kwarg, owner, shared)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (b["name"], b.get("description", ""), b.get("client", "local"), b.get("tgt", "*"), b.get("tgt_type", "glob"),
         b["fun"], db.Jsonb(arg), db.Jsonb(dict(kwarg, __raw__=b.get("args", ""))), g.user["username"],
         bool(b.get("shared", True))),
    )
    audit("saved_command.create", b["name"])
    return jsonify(id=row["id"])


@bp.route("/api/saved/<int:cid>", methods=["DELETE"])
@login_required
@api_errors
def api_saved_delete(cid):
    row = db.query_one("DELETE FROM conductor_saved_commands WHERE id = %s AND (owner = %s OR %s) RETURNING name",
                       (cid, g.user["username"], g.user["is_admin"]))
    if not row:
        raise ValueError("Not found or not yours")
    audit("saved_command.delete", row["name"])
    return jsonify(ok=True)


# -- remote shell -------------------------------------------------------------
@bp.route("/shell")
@login_required
def shell():
    return render_template("run/shell.html", page_title="Remote shell", target_types=TARGET_TYPES,
                           minions=keys().get("minions", []))


@bp.route("/api/shell", methods=["POST"])
@login_required
@api_errors
def api_shell():
    b = json_body()
    cmd = (b.get("cmd") or "").strip()
    if not cmd:
        raise ValueError("Empty command")
    kwarg = {"python_shell": True, "cwd": b.get("cwd") or "/root", "timeout": int(b.get("timeout") or 60)}
    if b.get("runas"):
        kwarg["runas"] = b["runas"]
    tgt_type = b.get("tgt_type", "glob")
    with audited("shell", b.get("tgt"), {"cmd": cmd, "tgt_type": tgt_type}):
        ret = salt().local(b.get("tgt"), "cmd.run_all", arg=[cmd], kwarg=kwarg, tgt_type=tgt_type,
                           timeout=kwarg["timeout"] + 5)
    return jsonify(ret)


# -- documentation ------------------------------------------------------------
@bp.route("/docs")
@login_required
def docs():
    return render_template("run/docs.html", page_title="Documentation")
