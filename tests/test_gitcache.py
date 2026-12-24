"""Read-only repositories: the cache of the master, read from its directory or through the runner."""

import os
import subprocess

import pytest

from salt_conductor import create_app
from salt_conductor.config import Config
from salt_conductor.gitcache import runner
from salt_conductor.saltapi import SaltAPIError, SaltAuthError

from conftest import ADMIN_PERMS, Remote, User

WRITES = ["save", "mkdir", "delete", "rename", "commit", "discard", "push", "branch", "revert"]


def git(gitdir, *args):
    return subprocess.run(["git", f"--git-dir={gitdir}", *args], check=True, capture_output=True, text=True).stdout


def fetch(gitdir):
    git(gitdir, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")


def cache_remote(cachedir, role, name, url, bare=False, sub="_"):
    """What the gitfs code of Salt does: remote branches only, nothing checked out."""
    path = cachedir / role / name / sub
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", *(["--bare"] if bare else []), str(path)], check=True)
    gitdir = path if bare else path / ".git"
    git(gitdir, "remote", "add", "origin", url)
    fetch(gitdir)
    return gitdir


@pytest.fixture
def upstream(tmp_path):
    rem = Remote(tmp_path)
    (rem.clone / "web").mkdir()
    (rem.clone / "web" / "init.sls").write_text("nginx: pkg.installed\n")
    rem.push("top.sls", "base:\n  '*':\n    - web\n", "first")
    rem.push("été.sls", "a: 1\n", "accents")
    rem.git("push", "-q", "origin", "HEAD:dev")
    rem.push("logo.png", b"\x89PNG\0\0", "binary")
    return rem


@pytest.fixture
def cache(app, upstream, tmp_path):
    root = tmp_path / "master"
    for role in ("gitfs", "git_pillar"):
        cache_remote(root, role, "abc=", upstream.url)
        (root / role / "work" / "abc=").mkdir(parents=True)
        (root / role / "remote_map.txt").write_text("")
    return root


@pytest.fixture(params=["master-cache", "salt-api"])
def source(request, app, salt, cache, tmp_path):
    """Both ways to read the cache must give the same application."""
    app.config["GIT_SOURCE"] = request.param
    if request.param == "salt-api":
        app.config["SALT_CACHE_DIR"] = str(tmp_path / "not-mounted")
        salt.answers["conductor_git.query"] = lambda **kwargs: runner.run(str(cache), **kwargs)
    return request.param


def test_pages(source, viewer, upstream):
    page = viewer.get("/git/states/").text
    assert source in page and "read-only" in page and "top.sls" in page and "binary" in page
    assert "new-file" not in page.split("<script")[0] and "/git/states/changes" not in page
    assert "nginx" in viewer.get("/git/states/edit?path=web/init.sls").text
    assert "save-btn" not in viewer.get("/git/states/edit?path=web/init.sls").text
    assert viewer.get("/git/states/?path=top.sls").location.endswith("/edit?path=top.sls")
    assert viewer.get("/git/states/?sls=web").location.endswith("/edit?path=web/init.sls")
    assert "a: 1" in viewer.get("/git/states/edit?path=été.sls").text
    assert viewer.get("/git/states/edit?path=logo.png").status_code == 302  # not a text file
    history = viewer.get("/git/states/history").text
    assert "accents" in history and "data-revert=" not in history
    assert "accents" not in viewer.get("/git/states/history?path=web/init.sls").text
    sha = upstream.git("rev-parse", "HEAD~1").strip()
    assert "accents" in viewer.get(f"/git/states/commit/{sha}").text
    assert 'data-tgt="*"' in viewer.get("/git/states/top").text
    assert "top.sls" in viewer.get("/git/pillar/").text
    assert viewer.get("/git/states/changes").status_code == 302
    assert "web/init.sls" in viewer.get("/search?q=nginx").text
    assert "master" in viewer.get("/system").text
    assert viewer.get("/orchestrate").status_code == 200


def test_api(source, viewer, upstream):
    assert viewer.get("/git/states/api/sls").json == ["web", "été"]
    assert viewer.get("/git/states/api/grep?q=NGINX").json == [
        {"path": "web/init.sls", "line": "1", "text": "nginx: pkg.installed"}]
    first = upstream.git("rev-list", "--max-parents=0", "HEAD").strip()
    assert "web" in viewer.get(f"/git/states/api/file-at?sha={first}&path=top.sls").json["content"]
    assert viewer.get("/git/states/api/file-at?sha=--output=x&path=top.sls").status_code == 400
    for path in ("nope.sls", "../../etc/passwd"):
        assert "not available" in viewer.get(f"/git/states/edit?path={path}").text


@pytest.mark.parametrize("action", WRITES)
def test_writes_are_refused(source, admin, cache, action):
    before = git(cache / "gitfs/abc=/_/.git", "for-each-ref")
    body = {"path": "top.sls", "content": "x: 1\n", "branch": "main", "version": "", "message": "m", "name": "n",
            "old": "top.sls", "new": "b.sls", "sha": "abcdef"}
    resp = admin.post(f"/git/states/api/{action}", body)
    assert resp.status_code == 403 and "read-only" in resp.json["error"]
    assert git(cache / "gitfs/abc=/_/.git", "for-each-ref") == before


def test_each_user_has_a_branch(source, admin, viewer):
    assert viewer.post("/git/states/api/checkout", {"branch": "dev"}).status_code == 200
    assert "logo.png" not in viewer.get("/git/states/").text
    assert "logo.png" in admin.get("/git/states/").text
    assert viewer.post("/git/states/api/checkout", {"branch": "nope"}).status_code == 400


def test_a_deleted_branch_falls_back_to_the_default(source, viewer, upstream, cache):
    viewer.post("/git/states/api/checkout", {"branch": "dev"})
    upstream.git("push", "-q", "origin", ":dev")
    fetch(cache / "gitfs/abc=/_/.git")
    viewer.get("/git/states/")
    from salt_conductor import core
    core.cache_clear()
    assert "logo.png" in viewer.get("/git/states/").text


def test_refresh_makes_the_master_fetch(source, admin, salt, upstream, cache):
    admin.get("/git/states/")
    upstream.push("fresh.sls", "a: 1\n")
    salt.answers["fileserver.update"] = lambda **_: fetch(cache / "gitfs/abc=/_/.git") or True
    assert "fresh.sls" not in admin.get("/git/states/").text
    assert admin.post("/git/states/api/pull").status_code == 200
    assert "fresh.sls" in admin.get("/git/states/").text


def test_the_cache_is_never_written(app, viewer, cache):
    app.config["GIT_SOURCE"] = "master-cache"
    subprocess.run(["chmod", "-R", "a-w", str(cache)], check=True)
    before = {p: p.stat().st_mtime_ns for p in cache.rglob("*")}
    try:
        for url in ("/git/states/", "/git/states/history", "/git/states/edit?path=top.sls", "/git/states/top"):
            assert viewer.get(url).status_code == 200
        assert {p: p.stat().st_mtime_ns for p in cache.rglob("*")} == before
    finally:
        subprocess.run(["chmod", "-R", "u+w", str(cache)], check=True)


# -- choice of the source ------------------------------------------------------------
@pytest.mark.parametrize("configured", ["upstream", "master-cache"])
def test_falls_back_to_salt_api(app, salt, viewer, cache, tmp_path, configured):
    """No upstream remote is set, or the cache can't be read."""
    app.config.update(GIT_SOURCE=configured, SALT_CACHE_DIR=str(tmp_path / "not-mounted"))
    salt.answers["conductor_git.query"] = lambda **kwargs: runner.run(str(cache), **kwargs)
    page = viewer.get("/git/states/").text
    assert "salt-api" in page and "top.sls" in page


def test_upstream_is_still_the_default(app, viewer, remote, salt):
    assert "New file" in viewer.get("/git/states/").text
    assert not [c for c in salt.calls if c.get("fun") == "conductor_git.query"]


def test_unknown_source_is_refused():
    class Wrong(Config):
        SECRET_KEY = "x"
        GIT_SOURCE = "cache"

    with pytest.raises(ValueError, match="master-cache"):
        create_app(Wrong)


@pytest.mark.parametrize(("answer", "message"), [
    ("'conductor_git.query' is not available.", "runner installed"),
    (SaltAuthError("no", 401), "not allowed to run conductor_git.query"),
    (SaltAPIError("salt-api unreachable"), "salt-api unreachable"),
    ({"error": "The git command is not installed"}, "The git command is not installed"),
])
def test_errors_of_the_master_are_shown(app, salt, viewer, answer, message):
    salt.answers["conductor_git.query"] = answer
    assert message in viewer.get("/git/states/").text
    assert viewer.get("/git/states/api/sls").status_code >= 400
    assert viewer.get("/system").status_code == 200


def test_answers_are_not_shared_between_users(app, salt, viewer, cache):
    """The master decides what each user may read."""
    salt.answers["conductor_git.query"] = lambda **kwargs: runner.run(str(cache), **kwargs)
    User(app, "root", ADMIN_PERMS).get("/git/states/")
    salt.answers["conductor_git.query"] = SaltAuthError("no", 401)
    assert "not allowed" in viewer.get("/git/states/").text


def test_a_page_makes_few_calls(app, salt, viewer, cache):
    salt.answers["conductor_git.query"] = lambda **kwargs: runner.run(str(cache), **kwargs)
    viewer.get("/git/states/")
    assert len([c for c in salt.calls if c.get("fun") == "conductor_git.query"]) == 2


# -- the runner ----------------------------------------------------------------------
def info(root, role="states", remote=None):
    return runner.run(str(root), role, [{"op": "info"}], remote)


def test_bare_repository_of_the_gitcli_provider(tmp_path, upstream):
    cache_remote(tmp_path / "m", "gitfs", "abc", upstream.url, bare=True)
    assert set(info(tmp_path / "m")["results"][0]["branches"]) == {"main", "dev"}


def test_several_remotes(tmp_path, upstream):
    other = tmp_path / "o"
    other.mkdir()
    second = Remote(other)
    second.push("x.sls", "x: 1\n")
    cache_remote(tmp_path / "m", "gitfs", "one", upstream.url)
    cache_remote(tmp_path / "m", "gitfs", "two", second.url)
    assert "CONDUCTOR_STATES_REMOTE" in info(tmp_path / "m")["error"]
    assert info(tmp_path / "m", remote="two")["results"][0]["url"] == second.url
    assert info(tmp_path / "m", remote=upstream.url)["results"][0]["url"] == upstream.url
    assert "not in the gitfs cache" in info(tmp_path / "m", remote="three")["error"]


def test_git_pillar_branches_of_one_remote_use_the_latest(tmp_path, upstream):
    old = cache_remote(tmp_path / "m", "git_pillar", "h1", upstream.url)
    upstream.push("new.sls", "a: 1\n")
    cache_remote(tmp_path / "m", "git_pillar", "h2", upstream.url, sub="main")
    os.utime(old / "FETCH_HEAD", (1, 1))
    sha = info(tmp_path / "m", "pillar")["results"][0]["branches"]["main"]
    assert sha == upstream.git("rev-parse", "HEAD").strip()


def test_credentials_stay_on_the_master(tmp_path, upstream):
    gitdir = cache_remote(tmp_path / "m", "gitfs", "abc", upstream.url)
    git(gitdir, "remote", "set-url", "origin", "https://bob:s3cret@git.example.org/x.git")
    assert info(tmp_path / "m")["results"][0]["url"] == "https://***@git.example.org/x.git"
    assert "s3cret" not in str(info(tmp_path / "m", remote="nope"))
    assert runner.redact("ssh://git:pw@h/x") == "ssh://git:***@h/x"
    assert runner.redact("git@h:x") == "git@h:x"


@pytest.mark.parametrize("ops", [
    [{"op": "nope"}], [{"op": "log", "sha": "--all"}], [{"op": "log", "sha": "main"}], [{"op": "show", "sha": None}],
    [{"op": "read", "sha": "abcd", "path": "../x"}], [{"op": "info", "extra": 1}], [{}],
])
def test_bad_operations_are_errors(tmp_path, upstream, ops):
    cache_remote(tmp_path / "m", "gitfs", "abc", upstream.url)
    assert "error" in runner.run(str(tmp_path / "m"), "states", ops)


def test_empty_or_missing_cache(tmp_path):
    assert "no gitfs cache" in info(tmp_path)["error"]
    (tmp_path / "gitfs").mkdir()
    assert "is empty" in info(tmp_path)["error"]


def test_big_files_and_diffs_fit_in_an_event(tmp_path, upstream):
    sha = upstream.push("big.txt", "x" * 80 + "\n" + "line\n" * 200000)
    cache_remote(tmp_path / "m", "gitfs", "abc", upstream.url)
    read, show = runner.run(str(tmp_path / "m"), "states", [
        {"op": "read", "sha": sha, "path": "big.txt"}, {"op": "show", "sha": sha}])["results"]
    assert read == {"content": None}
    assert len(show["diff"]) < 600 * 1024 and "truncated" in show["diff"]
