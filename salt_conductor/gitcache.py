"""Read-only view of the repositories cached by the master (gitfs, git_pillar), without the upstream remote.

The git commands are in the conductor_git runner. It is called through salt-api, or loaded here to
read a mounted cache directory with the same code.
"""

import importlib.util
import os

from .gitrepo import GitError, sls_names
from .saltapi import SaltAPIError, SaltAuthError

SOURCES = ("upstream", "master-cache", "salt-api")
RUNNER = "conductor_git.query"
RUNNER_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "salt", "extension_modules", "runners", "conductor_git.py")


def _load_runner():
    spec = importlib.util.spec_from_file_location("conductor_git", RUNNER_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


def readable(cachedir, name):
    """Is there a repository to read in the cache directory?"""
    try:
        return bool(runner.gitdirs(cachedir, name))
    except OSError:
        return False


def query_directory(cachedir, name, ops, remote):
    return _results(runner.run(cachedir, name, ops, remote))


def query_master(salt, name, ops, remote):
    try:
        ret = salt.runner(RUNNER, kwarg={"role": name, "ops": ops, "remote": remote}, timeout=60)
    except SaltAuthError as exc:
        raise GitError(f"Your account is not allowed to run {RUNNER} on the master (external_auth, @runner)", 403) from exc
    except SaltAPIError as exc:
        raise GitError(str(exc), exc.status or 502) from exc
    return _results(ret)


def _results(ret):
    if not isinstance(ret, dict) or not ("results" in ret or "error" in ret):
        raise GitError(f"Unexpected answer from the master. Is the conductor_git runner installed?\n{str(ret)[:500]}", 502)
    if "error" in ret:
        raise GitError(ret["error"])
    return ret["results"]


class CachedRepo:
    """The reading half of GitRepo. There is no working copy: a page reads one commit of a branch."""

    read_only = True

    def __init__(self, name, source, query, branch, default_branch):
        self.name = name
        self.source = source
        self.default_branch = default_branch
        self._query = query
        self._wanted = branch
        self._known = {}

    # -- plumbing ---------------------------------------------------------
    def _ask(self, *ops):
        """Results of (operation, arguments), in one call for those not asked before."""
        keys = [(op, tuple(sorted(args.items()))) for op, args in ops]
        missing = [(key, {"op": op, **args}) for key, (op, args) in zip(keys, ops, strict=True) if key not in self._known]
        if missing:
            results = self._query([op for _, op in missing])
            self._known.update(zip([key for key, _ in missing], results, strict=True))
        return [self._known[key] for key in keys]

    def _at_head(self, op, **args):
        return self._ask((op, {"sha": self._head(), **args}))[0]

    def _info(self):
        return self._ask(("info", {}))[0]

    def _head(self):
        return self._info()["branches"][self.current_branch()]

    def prefetch(self, *ops):
        """Ask for what a page needs at once: each call of the runner takes about a second."""
        self._ask(*((op, {"sha": self._head(), **args}) for op, args in ops))

    def ensure(self):
        if not self._info()["branches"]:
            raise GitError("The master has not fetched any branch of this repository yet")

    @property
    def url(self):
        return self._info()["url"]

    @property
    def fetched(self):
        """When the master last fetched the remote."""
        return self._info()["fetched"]

    # -- branches -----------------------------------------------------------
    def current_branch(self):
        branches = self.branches()
        return self._wanted if self._wanted in branches else branches[0]

    def branches(self):
        return sorted(self._info()["branches"], key=lambda b: (b != self.default_branch, b))

    def status(self):
        return []

    def ahead_behind(self):
        return 0, 0

    # -- files ------------------------------------------------------------
    def is_file(self, path):
        return self._at_head("stat", path=path) == "file"

    def tree(self, path=""):
        entries = self._at_head("tree", path=path)
        if path and not entries:
            raise GitError("Not a directory")
        return sorted(entries, key=lambda e: (e["type"] != "dir", e["name"].lower()))

    def walk_files(self, suffix=""):
        return [path for path in self._at_head("files") if path.endswith(suffix)]

    def sls_list(self):
        return sls_names(self.walk_files(".sls"))

    def read(self, path):
        return self._at_head("read", path=path)["content"]

    def version(self, path):
        return ""  # only used to save

    # -- history ------------------------------------------------------------
    def log(self, path=None, limit=50, skip=0):
        return self._at_head("log", path=path, limit=limit, skip=skip)

    def show(self, sha):
        return self._ask(("show", {"sha": sha}))[0]

    def file_at(self, sha, path):
        content = self._ask(("read", {"sha": sha, "path": path}))[0]["content"]
        if content is None:
            raise GitError("Not a text file")
        return content

    def grep(self, pattern, limit=200):
        return self._at_head("grep", pattern=pattern, limit=limit)
