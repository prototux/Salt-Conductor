"""Every page renders for an administrator and for a restricted user."""

import pytest

PAGES = ["/", "/minions", "/minions/web01", "/keys", "/run", "/shell", "/docs", "/jobs", "/jobs/active", "/schedules",
         "/orchestrate", "/compliance", "/git/states/", "/git/states/changes", "/git/states/history",
         "/git/states/top", "/git/states/edit?path=top.sls", "/pillar/db", "/pillar/viewer", "/events", "/grains",
         "/audit", "/system", "/search?q=top"]


@pytest.mark.parametrize("page", PAGES)
def test_page_renders(page, admin, viewer, remote):
    assert admin.get(page).status_code == 200
    assert viewer.get(page).status_code == 200


def test_anonymous_is_sent_to_login(app):
    client = app.test_client()
    assert client.get("/minions").headers["Location"].startswith("/login")
    assert client.get("/api/minions").status_code == 401


def test_vault_is_for_administrators(admin, viewer):
    assert admin.get("/vault").status_code == 200
    assert viewer.get("/vault").status_code == 403


def test_healthz(app):
    assert app.test_client().get("/healthz").json == {"status": "ok", "database": True}
