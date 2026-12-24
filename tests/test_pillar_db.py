import pytest

from salt_conductor import db


SECRET = "hunter2"


def count():
    return db.query_one("SELECT count(*) AS n FROM conductor_pillar")["n"]


@pytest.fixture
def entries(admin):
    for key in "abc":
        assert admin.post("/api/pillar/db", {"key": key, "value": "1"}).status_code == 200


@pytest.mark.parametrize("bad", ["- {key: '', value: 1}", "- text", "- {key: x, priority: high}",
                                 "- {key: x, tgt_type: nope}", "- {key: x, priority: 99999999999}"])
def test_failed_import_changes_nothing(admin, entries, bad):
    resp = admin.post("/api/pillar/db/import", {"replace": True, "yaml": "- {key: good, value: 1}\n" + bad})
    assert resp.status_code == 400
    assert resp.json["error"]
    assert count() == 3


def test_import_replaces(admin, entries):
    resp = admin.post("/api/pillar/db/import", {"replace": True, "yaml": "- {key: new, value: {a: 1}, priority: 0}"})
    assert resp.json == {"imported": 1}
    assert db.query("SELECT key, value, priority FROM conductor_pillar") == [
        {"key": "new", "value": {"a": 1}, "priority": 0}]
    deleted = db.query("SELECT before->>'key' AS key FROM conductor_pillar_history WHERE action = 'delete' ORDER BY 1")
    assert [r["key"] for r in deleted] == ["a", "b", "c"]


def test_export_can_be_imported_back(admin, entries):
    dump = admin.get("/api/pillar/db/export").text
    assert admin.post("/api/pillar/db/import", {"replace": True, "yaml": dump}).json == {"imported": 3}


def test_update_and_restore_keep_priority_zero(admin):
    pid = admin.post("/api/pillar/db", {"key": "a", "value": "1", "priority": 0}).json["id"]
    assert admin.put(f"/api/pillar/db/{pid}", {"key": "a", "value": "2", "priority": 5}).json["value"] == 2
    history = admin.get(f"/api/pillar/db/{pid}/history").json
    admin.post(f"/api/pillar/db/{pid}/restore/{history[0]['id']}")
    entry = admin.get(f"/api/pillar/db/{pid}").json
    assert (entry["value"], entry["priority"]) == (1, 0)


def test_saving_a_masked_value_keeps_it(admin):
    pid = admin.post("/api/pillar/db", {"key": "a", "value": "s3cret", "sensitive": True}).json["id"]
    admin.put(f"/api/pillar/db/{pid}", {"key": "b", "value": "**********", "sensitive": True})
    assert admin.get(f"/api/pillar/db/{pid}?reveal=1").json["value"] == "s3cret"


def test_missing_entry(admin):
    assert admin.post("/api/pillar/db/0/toggle").status_code == 404
    assert admin.delete("/api/pillar/db/0").status_code == 404


def test_nodegroup_matching(admin, salt):
    admin.post("/api/pillar/db", {"key": "a", "value": "1", "tgt_type": "nodegroup", "target": "web"})
    salt.answers["salt.cmd"] = {"web": ["G@role:web", "and", "web*"]}
    salt.answers["match.compound"] = {"web01": True}
    assert admin.get("/api/pillar/sources/web01").json["db"][0]["matched"] is True
    match = next(c for c in salt.calls if c.get("fun", "").startswith("match."))
    assert match["arg"] == ["G@role:web and web*"]


def test_sensitive_pillar_history(admin, viewer):
    pid = admin.post("/api/pillar/db", {"key": "db:pw", "value": SECRET, "sensitive": True}).json["id"]
    url = f"/api/pillar/db/{pid}/history"
    assert SECRET not in viewer.get(url).text
    admin.delete(f"/api/pillar/db/{pid}")
    assert len(viewer.get(url).json) == 2
    assert SECRET not in viewer.get(url).text
    # still restorable, still masked
    history = admin.get(url).json
    assert admin.post(f"/api/pillar/db/{pid}/restore/{history[0]['id']}").status_code == 200
    assert admin.get(f"/api/pillar/db/{pid}?reveal=1").json["value"] == SECRET
    assert SECRET not in viewer.get("/api/pillar/db").text


def test_history_stays_masked_once_an_entry_is_no_longer_sensitive(admin, viewer):
    pid = admin.post("/api/pillar/db", {"key": "db:pw", "value": SECRET, "sensitive": True}).json["id"]
    admin.put(f"/api/pillar/db/{pid}", {"key": "db:pw", "value": "public", "sensitive": False})
    assert SECRET not in viewer.get(f"/api/pillar/db/{pid}/history").text
