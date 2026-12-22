"""What a restricted user can see of other users' activity."""

import itertools
import json

import pytest

from salt_conductor import db
from test_pages import PAGES

SECRET = "hunter2"
THEIRS, MINE = "20260101000000000001", "20260101000000000002"


@pytest.fixture
def jobs(add_job):
    add_job(THEIRS, "root", fun="pillar.items", ret={"pw": SECRET}, ok=False, event=True)
    add_job(MINE, "viewer", fun="test.ping")
    db.execute("UPDATE salt_returns SET alter_time = now()")


def test_job_results_are_private(jobs, admin, viewer):
    assert viewer.get(f"/api/jobs/{THEIRS}").status_code == 404
    assert viewer.get(f"/jobs/{THEIRS}").status_code == 404
    assert viewer.get(f"/api/jobs/{MINE}").status_code == 200
    assert admin.get(f"/api/jobs/{THEIRS}").json["returns"]["web01"]["ret"] == {"pw": SECRET}


@pytest.mark.parametrize("page", [*PAGES, "/jobs?internal=1", f"/search?q={THEIRS}", "/search?q=pillar.items",
                                  "/jobs?user=root", "/jobs?minion=web01"])
def test_no_page_mentions_other_users_jobs(page, jobs, viewer, remote):
    text = viewer.get(page).text
    assert SECRET not in text
    if not page.startswith("/search?q=2"):  # that page repeats the query
        assert THEIRS not in text


def test_administrators_see_every_job(jobs, admin):
    for page in ("/", "/jobs", "/search?q=pillar.items", "/minions/web01"):
        text = admin.get(page).text
        assert THEIRS in text, page
        assert MINE in admin.get("/jobs").text


def test_job_without_known_owner_is_for_administrators(admin, viewer):
    db.execute("INSERT INTO salt_returns (fun, jid, return, id, success, full_ret) "
               "VALUES ('test.ping', '20260101000000000003', 'true', 'web01', 'true', '{}')")
    assert viewer.get("/api/jobs/20260101000000000003").status_code == 404
    assert admin.get("/api/jobs/20260101000000000003").status_code == 200


def test_last_state_result_is_private(add_job, admin, viewer):
    add_job(THEIRS, "root", fun="state.apply", ret={"a_|-b_|-c_|-d": {"result": True, "comment": SECRET}})
    assert viewer.get("/api/minions/web01/states").json is None
    assert SECRET in admin.get("/api/minions/web01/states").text


def test_rendering_errors_are_not_in_the_inventory(add_job, viewer):
    add_job(THEIRS, "root", fun="state.apply", ret=[f"Rendering failed near {SECRET}"], ok=False)
    resp = viewer.get("/api/minions")
    assert SECRET not in resp.text
    assert resp.json["minions"][0]["last_state"]["failed"] == 1


def test_stored_events_are_for_administrators(jobs, admin, viewer):
    assert viewer.get("/api/events/history?q=hunter2").status_code == 403
    assert admin.get("/api/events/history?q=hunter2").json["total"] == 1


def stream(user, count):
    """The first events of the live stream."""
    resp = user.get("/api/events/stream", buffered=False)
    chunks = itertools.takewhile(lambda c: not c.startswith(b": keepalive"), resp.response)
    events = [json.loads(c[6:]) for c in chunks if c.startswith(b"data: ")]
    resp.close()
    return [e["tag"] for e in events][:count]


def test_live_events_are_limited_to_own_jobs(jobs, salt, admin, viewer):
    salt.bus = [
        {"tag": f"salt/job/{MINE}/ret/web02", "data": {"jid": MINE, "return": 1}},  # started before the stream
        {"tag": f"salt/job/{THEIRS}/ret/web02", "data": {"jid": THEIRS, "return": SECRET}},
        {"tag": "salt/job/77/new", "data": {"jid": "77", "user": "viewer"}},
        {"tag": "salt/job/77/ret/web01", "data": {"jid": "77", "return": 1}},
        {"tag": "salt/job/88/new", "data": {"jid": "88", "user": "root"}},
        {"tag": "salt/job/88/ret/web01", "data": {"jid": "88", "return": SECRET}},
        {"tag": "custom/tag", "data": {"secret": SECRET}},
        {"tag": "odd", "data": None},
    ]
    assert stream(viewer, 10) == [f"salt/job/{MINE}/ret/web02", "salt/job/77/new", "salt/job/77/ret/web01"]
    assert len(stream(admin, 10)) == 8


def test_activity_and_sessions_are_private(admin, viewer):
    admin.post("/api/pillar/db", {"key": "a", "value": "1"})
    assert "pillar_db.create" in admin.get("/").text
    for page in ("/", "/audit", "/audit?user=root"):
        text = viewer.get(page).text
        assert "pillar_db.create" not in text
    assert "pam-root" not in viewer.get("/system").text
    assert ">root<" not in viewer.get("/audit").text


def test_orchestration_arguments_are_private(admin, viewer, remote):
    db.execute("INSERT INTO jids VALUES (%s, %s)", (THEIRS, db.Jsonb(
        {"fun": "runner.state.orchestrate", "user": "root", "kwarg": {"pillar": {"pw": SECRET}}})))
    assert SECRET in admin.get("/orchestrate").text
    assert SECRET not in viewer.get("/orchestrate").text


def test_remote_token_is_not_shown(app, admin, viewer):
    app.config["PILLAR_REPO"] = "https://deploy:SECRET-TOKEN@127.0.0.1:1/p.git"
    for user in (admin, viewer):
        assert "SECRET-TOKEN" not in user.get("/system").text
        assert "SECRET-TOKEN" not in user.get("/git/pillar/").text
        assert "SECRET-TOKEN" not in str(user.get("/git/pillar/api/sls").json)


def test_cache_is_not_shared_between_eauth_backends(app, salt):
    from conftest import ADMIN_PERMS, User

    User(app, "alice", ADMIN_PERMS, eauth="ldap").get("/api/keys")
    salt.answers["key.list_all"] = {"minions": []}
    assert User(app, "alice", ["test.*"], eauth="pam").get("/api/dashboard/summary").json["keys"]["accepted"] == 0
