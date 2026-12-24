import pytest

from salt_conductor import db
from salt_conductor.gitrepo import GitError, redact_url


def write(repo, path, content):
    """Save the way the editor does, from the current state of the file."""
    return repo.write(path, content, "main", repo.version(path))


def commit(repo, message, **kwargs):
    return repo.commit(message, "a", "a@example.org", "main", **kwargs)


def test_log_lists_every_commit(states, remote):
    for i in range(3):
        remote.push("top.sls", f"v{i}\n", f"commit {i}")
    states.pull()
    log = states.log()
    assert [c["subject"] for c in log] == ["commit 2", "commit 1", "commit 0", "first"]
    assert all("1 file changed" in c["stat"] for c in log)
    assert [c["subject"] for c in states.log(limit=1, skip=1)] == ["commit 1"]


def test_revert(states, remote):
    remote.push("top.sls", "new\n")
    states.pull()
    states.revert(states.log()[0]["sha"], "a", "a@example.org")
    assert "common" in states.read("top.sls")


def test_conflicting_revert_leaves_the_repository_usable(states, remote):
    sha = remote.push("top.sls", "one\n")
    remote.push("top.sls", "two\n")
    states.pull()
    write(states, "other.sls", "kept: 1\n")
    with pytest.raises(GitError, match="cannot be reverted"):
        states.revert(sha, "a", "a@example.org")
    assert states.read("top.sls") == "two\n"
    assert states.status() == [{"path": "other.sls", "status": "A"}]
    write(states, "top.sls", "three\n")
    commit(states, "still works")


def test_pull_keeps_unrelated_edits(states, remote):
    write(states, "local.sls", "a: 1\n")
    states.diff()  # used to leave "intent to add" entries that broke the stash
    remote.push("remote.sls", "b: 1\n")
    states.pull()
    assert states.read("remote.sls") == "b: 1\n"
    assert states.read("local.sls") == "a: 1\n"


@pytest.mark.parametrize("name", ["top.sls", "new.sls"])
def test_conflicting_pull_changes_nothing(states, remote, name):
    head = states.log()[0]["sha"]
    write(states, name, "local\n")
    write(states, "untracked.sls", "u\n")
    remote.push(name, "remote\n")
    with pytest.raises(GitError, match="Nothing was pulled"):
        states.pull()
    assert states.read(name) == "local\n"
    assert states.read("untracked.sls") == "u\n"
    assert states.log()[0]["sha"] == head
    assert states._git("stash", "list") == ""


def test_pull_of_a_diverged_branch_keeps_edits(states, remote):
    write(states, "a.sls", "a\n")
    commit(states, "local commit")
    remote.push("b.sls", "b\n")
    write(states, "c.sls", "c\n")
    with pytest.raises(GitError):
        states.pull()
    assert states.read("c.sls") == "c\n"


@pytest.mark.parametrize("name", ["été.sls", "with space.sls", "a -> b.sls", '"quoted".sls', "[x]*.sls"])
def test_unusual_file_names(states, name):
    write(states, name, "a: 1\n")
    assert states.status() == [{"path": name, "status": "A"}]
    assert "a: 1" in states.diff(name)
    commit(states, "add", paths=[name])
    assert states.status() == []


def test_commit_takes_only_the_given_paths(states):
    write(states, "mine.sls", "a\n")
    write(states, "theirs.sls", "b\n")
    states._git("add", "theirs.sls")
    commit(states, "mine", paths=["mine.sls"])
    assert states.status() == [{"path": "theirs.sls", "status": "A"}]


def test_diff_shows_new_files_and_leaves_the_index_alone(states):
    write(states, "new.sls", "a: 1\n")
    assert "+a: 1" in states.diff()
    assert states._git("status", "--porcelain") == "?? new.sls\n"


def test_other_encodings(states, remote, admin):
    sha = remote.push("latin1.txt", "café\n".encode("latin-1"))
    states.pull()
    assert admin.get(f"/git/states/commit/{sha}").status_code == 200
    # the editor would save it back damaged
    assert states.read("latin1.txt") is None
    assert admin.get("/git/states/edit?path=latin1.txt").status_code == 302


def test_top_file_that_is_not_a_mapping(states, remote, admin):
    for content in ("just text\n", "base: [a]\n", "base:\n  '*': text\n"):
        remote.push("top.sls", content)
        states.pull()
        assert admin.get("/git/states/top").status_code == 200


# -- concurrent edits ----------------------------------------------------------------
def save(user, repo, content, version, branch="main", **kwargs):
    return user.post("/git/states/api/save",
                     dict(path="top.sls", content=content, version=version, branch=branch, **kwargs))


def test_second_save_is_refused(states, admin):
    opened = states.version("top.sls")
    first = save(admin, states, "first: 1\n", opened)
    assert first.status_code == 200
    second = save(admin, states, "second: 1\n", opened)
    assert second.status_code == 409
    assert "changed by somebody else" in second.json["error"]
    assert states.read("top.sls") == "first: 1\n"
    # the same editor goes on with the version it got back
    assert save(admin, states, "again: 1\n", first.json["version"]).status_code == 200


def test_returned_version_accounts_for_line_endings(states, admin):
    version = save(admin, states, "a: 1\r\nb: 2\r\n", states.version("top.sls")).json["version"]
    assert version == states.version("top.sls")


def test_save_is_refused_after_a_branch_switch(states, admin):
    opened = states.version("top.sls")
    assert admin.post("/git/states/api/branch", {"name": "dev"}).status_code == 200
    resp = save(admin, states, "a: 1\n", opened, commit=True)
    assert resp.status_code == 409
    assert "switched from main to dev" in resp.json["error"]
    assert states.status() == []


def test_commit_is_refused_after_a_branch_switch(states, admin):
    write(states, "a.sls", "a: 1\n")
    admin.post("/git/states/api/branch", {"name": "dev"})
    resp = admin.post("/git/states/api/commit", {"message": "m", "paths": ["a.sls"], "branch": "main"})
    assert resp.status_code == 409


def test_new_file_does_not_replace_an_existing_one(states, admin):
    assert save(admin, states, "a: 1\n", "").status_code == 409


def test_save_requires_the_opened_version(states, admin):
    assert admin.post("/git/states/api/save", {"path": "top.sls", "content": "a: 1\n"}).status_code == 400


def test_editor_page_carries_version_and_branch(states, admin):
    page = admin.get("/git/states/edit?path=top.sls").text
    assert f'let version = "{states.version("top.sls")}"' in page
    assert 'BRANCH = "main"' in page


def test_save_and_commit_pushes(states, remote, admin):
    resp = save(admin, states, "a: 1\n", states.version("top.sls"), commit=True, message="from the editor")
    assert resp.json["pushed"] is True
    remote.git("fetch", "-q")
    assert remote.git("log", "-1", "--format=%s|%an", "origin/main").strip() == "from the editor|root"


def test_viewer_cannot_write(states, viewer):
    assert save(viewer, states, "a: 1\n", states.version("top.sls")).status_code == 403


# -- credentials -----------------------------------------------------------------------
@pytest.mark.parametrize("url, shown", [
    ("https://deploy:SECRET@git.example.org/p.git", "https://***@git.example.org/p.git"),
    ("https://SECRET@git.example.org/p.git", "https://***@git.example.org/p.git"),
    ("ssh://git:SECRET@git.example.org/p.git", "ssh://git:***@git.example.org/p.git"),
    ("ssh://git@git.example.org/p.git", "ssh://git@git.example.org/p.git"),
    ("git@git.example.org:p.git", "git@git.example.org:p.git"),
    ("https://git.example.org/a@b.git", "https://git.example.org/a@b.git"),
    ("", ""),
])
def test_redact_url(url, shown):
    assert redact_url(url) == shown


def test_failed_push_is_audited(states, remote, admin):
    remote.push("top.sls", "ahead\n")
    write(states, "a.sls", "a\n")
    commit(states, "diverge")
    assert admin.post("/git/states/api/push").status_code == 400
    assert db.query_one("SELECT success FROM conductor_audit WHERE action = 'git.states.push'") == {"success": False}
