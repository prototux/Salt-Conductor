"""Shared fixtures: the real application on a real PostgreSQL, with salt-api faked at the HTTP layer."""

import os
import subprocess
import time

import pytest

from salt_conductor import core, create_app, db
from salt_conductor.config import Config
from salt_conductor.saltapi import SaltAPI

DATABASE_URL = os.environ.get("CONDUCTOR_TEST_DATABASE_URL")
ADMIN_PERMS = [".*", "@wheel", "@runner"]
TABLES = ("conductor_pillar", "conductor_pillar_history", "conductor_audit", "conductor_sessions",
          "conductor_saved_commands", "salt_returns", "salt_events", "jids")


class FakeSalt(SaltAPI):
    """The real client with canned answers instead of HTTP, so the lowstate it builds is tested too."""

    def __init__(self):
        super().__init__("http://salt.invalid")
        self.calls = []
        self.answers = {"key.list_all": {"minions": ["web01", "web02"], "minions_pre": ["new01"]},
                        "manage.status": {"up": ["web01"], "down": ["web02"]},
                        "cache.grains": {"web01": {"os": "Debian"}, "web02": {"os": "Debian"}}}
        self.bus = []

    def lowstate(self, token, chunks, timeout=None):
        low = chunks[0]
        self.calls.append(low)
        answer = self.answers.get(low["fun"], {})
        if callable(answer):
            answer = answer(**low.get("kwarg", {}))
        if isinstance(answer, Exception):
            raise answer
        if low["client"] == "wheel":
            return [{"data": {"success": True, "return": answer}}]
        return [answer]

    def login(self, username, password, eauth):
        self.calls.append({"login": username, "eauth": eauth})
        answer = self.answers.get("login", {"token": "tok", "perms": ["test.*"], "expire": time.time() + 999})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def logout(self, token):
        pass

    def ping(self):
        return True

    def events(self, token):
        yield from self.bus


class User:
    """A test client logged in directly through the session table."""

    def __init__(self, app, name, perms, eauth="pam"):
        self.name = name
        self.http = app.test_client()
        db.execute(
            "INSERT INTO conductor_sessions (id, username, eauth, salt_token, perms, expires_at) "
            "VALUES (%s, %s, %s, 'tok', %s, now() + interval '1 day')",
            (f"{eauth}-{name}", name, eauth, db.Jsonb(perms)),
        )
        with self.http.session_transaction() as sess:
            sess["sid"] = f"{eauth}-{name}"
            sess["csrf"] = "csrf"

    def get(self, url, **kwargs):
        return self.http.get(url, **kwargs)

    def _send(self, method, url, body):
        return self.http.open(url, method=method, json=body or {}, headers={"X-CSRF-Token": "csrf"})

    def post(self, url, body=None):
        return self._send("POST", url, body)

    def put(self, url, body=None):
        return self._send("PUT", url, body)

    def delete(self, url):
        return self._send("DELETE", url, None)


class Remote:
    """A bare git remote and a second clone, playing the part of somebody else pushing."""

    def __init__(self, root):
        self.url = f"file://{root}/remote.git"
        self.clone = root / "elsewhere"
        self.git("init", "-q", "--bare", "-b", "main", str(root / "remote.git"), cwd=root)
        self.git("clone", "-q", self.url, str(self.clone), cwd=root)
        self.git("checkout", "-q", "-B", "main")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                              cwd=cwd or self.clone, check=True, capture_output=True, text=True).stdout

    def push(self, name, content, message="change"):
        data = content if isinstance(content, bytes) else content.encode()
        (self.clone / name).write_bytes(data)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        self.git("push", "-q", "origin", "HEAD:main")
        return self.git("rev-parse", "HEAD").strip()


@pytest.fixture(scope="session")
def _app(tmp_path_factory):
    if not DATABASE_URL:
        pytest.exit("Set CONDUCTOR_TEST_DATABASE_URL to a disposable database: the tests empty its tables.", 2)

    class TestConfig(Config):
        DATA_DIR = str(tmp_path_factory.mktemp("data"))
        SECRET_KEY = "test"
        LOG_LEVEL = "CRITICAL"
        SALT_EAUTH_BACKENDS = ["pam", "ldap"]
        OPENBAO_TOKEN = ""

    TestConfig.DATABASE_URL = DATABASE_URL
    return create_app(TestConfig)


@pytest.fixture
def app(_app, tmp_path):
    for table in TABLES:
        db.execute(f"DELETE FROM {table}")
    core.cache_clear()
    _app.extensions.pop("repo_states", None)
    _app.extensions.pop("repo_pillar", None)
    _app.config.update(REPO_DIR=str(tmp_path / "repos"), STATES_REPO="", PILLAR_REPO="",
                       GIT_SOURCE="upstream", SALT_CACHE_DIR=str(tmp_path / "master"), STATES_REMOTE="", PILLAR_REMOTE="")
    _app.extensions["salt_client"] = FakeSalt()
    return _app


@pytest.fixture
def salt(app):
    return app.extensions["salt_client"]


@pytest.fixture
def admin(app):
    return User(app, "root", ADMIN_PERMS)


@pytest.fixture
def viewer(app):
    return User(app, "viewer", ["test.*"])


@pytest.fixture
def remote(app, tmp_path):
    rem = Remote(tmp_path)
    rem.push("top.sls", "base:\n  '*':\n    - common\n", "first")
    app.config["STATES_REPO"] = rem.url
    return rem


@pytest.fixture
def states(app, remote):
    """The states working copy, as the application uses it."""
    with app.app_context():
        rp = core.repo("states")
        rp.ensure()
        yield rp


@pytest.fixture
def add_job(app):
    """Store a finished job the way the pgjsonb returner does."""

    def add(jid, user, fun="test.ping", minion="web01", ret=True, args=None, ok=True, event=False):
        db.execute("INSERT INTO jids VALUES (%s, %s)", (jid, db.Jsonb({"fun": fun, "user": user, "tgt": minion})))
        db.execute(
            "INSERT INTO salt_returns (fun, jid, return, id, success, full_ret) VALUES (%s, %s, %s, %s, %s, %s)",
            (fun, jid, db.Jsonb(ret), minion, str(ok).lower(), db.Jsonb({"retcode": 0, "fun_args": args or []})),
        )
        if event:
            db.execute("INSERT INTO salt_events (tag, data, master_id) VALUES (%s, %s, 'm')",
                       (f"salt/job/{jid}/ret/{minion}", db.Jsonb({"return": ret})))

    return add


def audit_rows(action):
    return db.query("SELECT username, target, details, success FROM conductor_audit WHERE action = %s ORDER BY id",
                    (action,))
