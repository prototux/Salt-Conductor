import pytest

OK = {"file_|-a_|-a_|-managed": {"result": True, "changes": {}}}
PENDING = {"file_|-a_|-a_|-managed": {"result": None, "changes": {"a": 1}}}


@pytest.fixture
def state(admin, salt, add_job):
    salt.answers["key.list_all"] = {"minions": ["web01"]}

    def run(*jobs):
        for i, (fun, args, ret) in enumerate(jobs):
            add_job(str(i), "root", fun=fun, args=args, ret=ret)
        counts = admin.get("/api/dashboard/summary").json["compliance"]
        return next(k for k, n in counts.items() if n)

    return run


@pytest.mark.parametrize("fun, args, ret, expected", [
    ("state.apply", [], OK, "compliant"),
    ("state.highstate", [], OK, "compliant"),
    ("state.test", [], PENDING, "drift"),
    ("state.apply", ["test=True"], PENDING, "drift"),
    ("state.apply", [{"__kwarg__": True, "test": True}], PENDING, "drift"),
    ("state.apply", ["saltenv=base"], OK, "compliant"),
    # part of the top file only
    ("state.apply", ["nginx"], OK, "never"),
    ("state.apply", ["mods=nginx"], OK, "never"),
    ("state.apply", [["nginx", "users"]], OK, "never"),
    ("state.test", [{"__kwarg__": True, "mods": "nginx"}], OK, "never"),
    # the states did not run
    ("state.apply", [], "The minion function caused an exception", "failed"),
    ("state.apply", [], {}, "failed"),
    ("state.apply", [], ["Rendering SLS failed"], "failed"),
])
def test_classification(state, fun, args, ret, expected):
    assert state((fun, args, ret)) == expected


def test_partial_run_does_not_hide_the_last_full_run(state):
    assert state(("state.apply", [], PENDING), ("state.apply", ["nginx"], OK)) == "drift"
