import pytest

from conftest import audit_rows
from salt_conductor.saltapi import SaltAuthError


def login(app, next_url=None, **form):
    client = app.test_client()
    client.get("/login")
    with client.session_transaction() as sess:
        token = sess["csrf"]
    return client.post("/login", query_string={"next": next_url} if next_url else None,
                       data={"username": "bob", "password": "pw", "eauth": "pam", "csrf_token": token, **form})


@pytest.mark.parametrize("url, target", [
    ("/jobs?page=2", "/jobs?page=2"),
    ("//evil.example", "/"), ("https://evil.example", "/"), ("/\t/evil.example", "/"), ("/\n/evil.example", "/"),
    ("/\\evil.example", "/"), ("\\\\evil.example", "/"),
])
def test_redirect_after_login_stays_on_the_site(app, url, target):
    resp = login(app, url)
    assert resp.status_code == 302
    assert resp.headers["Location"] == target


def test_logins_are_audited(app, salt):
    login(app)
    salt.answers["login"] = SaltAuthError("no")
    assert login(app).status_code == 200
    ok, failed = audit_rows("auth.login")
    assert (ok["username"], ok["success"]) == ("bob", True)
    assert (failed["username"], failed["target"], failed["success"]) == ("anonymous", "bob", False)


def test_only_offered_backends(app, salt):
    assert "Login refused" in login(app, eauth="auto").text
    assert not any("login" in call for call in salt.calls)


def test_csrf(app, viewer):
    assert viewer.http.post("/api/run", json={}).status_code == 400
    assert viewer.http.post("/api/run", json={}, headers={"X-CSRF-Token": "\xe9"}).status_code == 400
    assert app.test_client().post("/login", data={"username": "a"}).status_code == 400
