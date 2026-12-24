"""Commands sent to Salt: payloads, audit trail and error answers."""

import pytest

from conftest import audit_rows
from salt_conductor.saltapi import SaltAPIError


@pytest.mark.parametrize("url, body, action, fun", [
    ("/api/shell", {"cmd": "reboot", "tgt": "*"}, "shell", "cmd.run_all"),
    ("/api/run", {"client": "local", "fun": "test.ping", "tgt": "*"}, "run", "test.ping"),
    ("/api/minions/action", {"action": "ping", "minions": ["web01"]}, "minion.ping", "test.ping"),
    ("/api/minions/action", {"action": "state_apply", "minions": ["web01"]}, "minion.state_apply", "state.apply"),
    ("/api/minions/web01/service", {"name": "nginx", "op": "stop"}, "service.stop", "service.stop"),
    ("/api/minions/web01/pkg", {"name": "nginx", "op": "remove"}, "pkg.remove", "pkg.remove"),
    ("/api/minions/web01/grains/set", {"key": "a", "value": "b"}, "grain.set", "grains.setval"),
    ("/api/keys/delete", {"minions": ["web01"]}, "key.delete", "key.delete"),
    ("/api/schedules", {"name": "n", "function": "test.ping", "every": 1}, "schedule.add", "schedule.add"),
    ("/api/schedules/delete", {"name": "n", "minions": "web01"}, "schedule.delete", "schedule.delete"),
    ("/api/compliance/run", {"minions": ["web01"], "test": False}, "compliance.remediate", "state.apply"),
    ("/api/orchestrate", {"mods": "orch.deploy"}, "orchestrate", "state.orchestrate"),
    ("/api/jobs/123/kill", {"tgt": "web01"}, "job.kill", "saltutil.kill_job"),
    ("/api/pillar/db/refresh", {"target": "*"}, "pillar.refresh", "saltutil.refresh_pillar"),
])
def test_success_and_failure_are_audited(admin, salt, url, body, action, fun):
    assert admin.post(url, body).status_code == 200
    # it timed out for us, but the minions may have run it
    salt.answers[fun] = SaltAPIError("salt-api unreachable: read timed out")
    assert admin.post(url, body).status_code == 502
    done, failed = audit_rows(action)
    assert done["success"] is True
    assert failed["success"] is False
    assert "timed out" in failed["details"]["error"]


def test_job_id_is_audited(admin, salt):
    salt.answers["state.apply"] = {"jid": "42", "minions": ["web01"]}
    admin.post("/api/minions/action", {"action": "state_apply", "minions": ["web01"]})
    assert audit_rows("minion.state_apply")[0]["details"]["jid"] == "42"


def test_runner_arguments_may_have_any_name(admin, salt):
    resp = admin.post("/api/run", {"client": "runner", "fun": "mine.get", "args": "tgt=* fun=network.ip_addrs"})
    assert resp.status_code == 200
    assert salt.calls[-1] == {"client": "runner", "fun": "mine.get",
                              "kwarg": {"tgt": "*", "fun": "network.ip_addrs"}}


def test_wheel_arguments_cannot_replace_the_command(admin, salt):
    resp = admin.post("/api/run", {"client": "wheel", "fun": "key.list_all", "args": "client=runner"})
    assert resp.status_code == 400
    assert salt.calls == []


@pytest.mark.parametrize("url", ["/jobs?page=abc", "/jobs?page=-1", "/jobs?page=99999999999999999999",
                                 "/audit?since=zzz", "/audit?page=x", "/git/states/history?page=x"])
def test_invalid_parameters(admin, remote, url):
    assert admin.get(url).status_code == 200


def test_api_errors_are_json(admin):
    assert admin.get("/api/nothing").json == {"error": "The page you are looking for does not exist."}
    assert admin.http.put("/api/run", headers={"X-CSRF-Token": "csrf"}).json["error"]


def test_function_lists(admin, salt):
    assert admin.get("/api/functions").json == []
    salt.answers["sys.list_functions"] = {"web01": ["test.ping", "cmd.run"]}
    # the empty answer above (no minion replied) was not cached
    assert admin.get("/api/functions").json == ["cmd.run", "test.ping"]
    assert admin.get("/api/docs/modules?kind=exec").json == ["cmd.run", "test.ping"]
    salt.answers["doc.runner"] = {"jobs.active": "doc", "jobs.list_jobs": "doc", "jobsx.y": "doc"}
    assert admin.get("/api/doc?client=runner_async&fun=jobs").json.keys() == {"jobs.active", "jobs.list_jobs"}
    assert admin.get("/api/docs/doc?kind=runner&name=jobs.active").json == {"jobs.active": "doc"}
    assert admin.get("/api/docs/modules?kind=other").status_code == 400
