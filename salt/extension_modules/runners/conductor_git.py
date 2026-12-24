"""
Read-only access to the git repositories cached by the master for gitfs and git_pillar.

Used by Salt Conductor in two ways:

* as a runner (``CONDUCTOR_GIT_SOURCE=salt-api``): copy this file into ``<extension_modules>/runners/``
  and allow ``conductor_git.query`` in ``external_auth``. It needs the ``git`` command on the master;
* loaded directly by the web application (``CONDUCTOR_GIT_SOURCE=master-cache``) when the cache
  directory is mounted. That is why this file only uses the standard library.

Nothing is ever written to the cache, and the remotes are never contacted.
"""

import os
import re
import subprocess

ROLES = {"states": "gitfs", "pillar": "git_pillar"}
NOT_REMOTES = {"hash", "links", "refs", "work"}
REF_PREFIX = "refs/remotes/origin/"
SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")

# The master trims the results of a runner above max_event_size (1 MiB by default)
MAX_TEXT = 512 * 1024
MAX_FILES = 10000


class CacheError(Exception):
    pass


def query(role, ops, remote=None):
    """
    Run read operations on the cached repository of a role.

    role
        ``states`` (gitfs) or ``pillar`` (git_pillar)
    ops
        list of ``{"op": name, ...arguments}``, see the ``_op_*`` functions
    remote
        which remote to read when there are several: its ``name`` or its URL

    CLI Example:

    .. code-block:: bash

        salt-run conductor_git.query states '[{"op": "info"}]'
    """
    return run(__opts__["cachedir"], role, ops, remote)


def run(cachedir, role, ops, remote=None):
    """Returns ``{"results": [...]}``, or ``{"error": message}``: an exception would come back
    through salt-api as a traceback in a string."""
    try:
        gitdir = _select(cachedir, role, remote)
        results = []
        for op in ops:
            args = dict(op)
            func = OPS.get(args.pop("op", None))
            if func is None:
                raise CacheError("Unknown operation: update conductor_git.py on the master")
            results.append(func(gitdir, **args))
        return {"results": results}
    except (CacheError, OSError, TypeError) as exc:
        return {"error": str(exc)}


def redact(url):
    """Hide the credentials of a URL (over http the user name can be the token itself)."""
    match = re.match(r"^(\w[\w+.-]*)://([^/@:]*)(:[^/@]*)?@(.*)$", url)
    if not match:
        return url
    scheme, user, password, rest = match.groups()
    creds = "***" if scheme in ("http", "https") else user + (":***" if password else "")
    return f"{scheme}://{creds}@{rest}"


# -- finding the repository ------------------------------------------------------
def _gitdir(path):
    """gitpython and pygit2 keep a normal repository, gitcli (Salt 3008) a bare one."""
    for candidate in (os.path.join(path, ".git"), path):
        if os.path.isfile(os.path.join(candidate, "HEAD")) and os.path.isdir(os.path.join(candidate, "objects")):
            return candidate
    return None


def gitdirs(cachedir, role):
    """{directory name: git directories}. The layout is <role>/<name or hash of the remote>/<_ or branch>,
    without the last level before Salt 3006."""
    root = os.path.join(cachedir, ROLES[role])
    found = {}
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if name in NOT_REMOTES or not os.path.isdir(path):
            continue
        own = _gitdir(path)
        dirs = [own] if own else [_gitdir(os.path.join(path, sub)) for sub in sorted(os.listdir(path))]
        if any(dirs):
            found[name] = [d for d in dirs if d]
    return found


def _fetched(gitdir):
    for name in ("FETCH_HEAD", "HEAD"):
        try:
            return int(os.path.getmtime(os.path.join(gitdir, name)))
        except OSError:
            pass
    return 0


def _select(cachedir, role, remote):
    if role not in ROLES:
        raise CacheError(f"Unknown repository '{role}'")
    root = os.path.join(cachedir, ROLES[role])
    if not os.path.isdir(root):
        raise CacheError(f"The master has no {ROLES[role]} cache ({root})")
    by_url, names = {}, {}
    for name, dirs in gitdirs(cachedir, role).items():
        for gitdir in dirs:
            url = _url(gitdir)
            by_url.setdefault(url, []).append(gitdir)
            names[name] = url
    if remote:
        matches = {url for url in by_url if remote in (url, redact(url))} | ({names[remote]} if remote in names else set())
    else:
        matches = set(by_url)
    if len(matches) == 1:
        # git_pillar has one repository per configured branch of the same remote: any will do, they
        # all fetch every branch
        return max(by_url[matches.pop()], key=_fetched)
    known = ", ".join(sorted(redact(url) for url in by_url)) or "none"
    if remote:
        raise CacheError(f"Remote '{redact(remote)}' is not in the {ROLES[role]} cache of the master (found: {known})")
    if not by_url:
        raise CacheError(f"The {ROLES[role]} cache of the master is empty ({root})")
    raise CacheError(f"The master has several {ROLES[role]} remotes, choose one with "
                     f"CONDUCTOR_{role.upper()}_REMOTE: {known}")


# -- git -------------------------------------------------------------------------
def _git(gitdir, *args, ok=(0,)):
    env = dict(os.environ, LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_LITERAL_PATHSPECS="1",
               GIT_NO_LAZY_FETCH="1")
    try:
        # an explicit --git-dir also skips the check on the owner of the repository
        proc = subprocess.run(["git", f"--git-dir={gitdir}", *args], capture_output=True, env=env, timeout=30,
                              cwd=gitdir, check=False)
    except FileNotFoundError as exc:
        raise CacheError("The git command is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise CacheError(f"git {args[0]} timed out") from exc
    if proc.returncode not in ok:
        raise CacheError(proc.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
    return proc.stdout


def _text(data):
    return data.decode("utf-8", "replace")


def _url(gitdir):
    return _text(_git(gitdir, "config", "--get", "remote.origin.url", ok=(0, 1))).strip()


def _sha(sha):
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        raise CacheError("Invalid commit id")
    return sha


def _path(path):
    parts = [p for p in (path or "").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise CacheError("Invalid path")
    return "/".join(parts)


def _entries(gitdir, *args):
    for line in _text(_git(gitdir, "ls-tree", "-z", *args)).split("\0"):
        if line:
            meta, _, path = line.partition("\t")
            _, kind, blob, *size = meta.split()
            yield {"path": path, "type": "dir" if kind == "tree" else "file", "blob": blob,
                   "size": int(size[0]) if size and size[0].isdigit() else 0}


# -- operations: every one takes a commit id, so that a page shows a single state of the branch ---
def _op_info(gitdir):
    branches = {}
    out = _text(_git(gitdir, "for-each-ref", "--format=%(refname) %(objectname)", REF_PREFIX))
    for line in out.splitlines():
        ref, _, sha = line.rpartition(" ")
        if ref != REF_PREFIX + "HEAD":
            branches[ref[len(REF_PREFIX):]] = sha
    return {"url": redact(_url(gitdir)), "branches": branches, "fetched": _fetched(gitdir)}


def _op_stat(gitdir, sha, path):
    """"dir", "file" or None"""
    path = _path(path)
    if not path:
        return "dir"
    return next((e["type"] for e in _entries(gitdir, _sha(sha), "--", path)), None)


def _op_tree(gitdir, sha, path=""):
    path = _path(path)
    return [{**e, "name": e["path"].rsplit("/", 1)[-1], "status": None}
            for e in _entries(gitdir, "-l", _sha(sha), "--", *([path + "/"] if path else []))]


def _op_files(gitdir, sha):
    return [e["path"] for e in _entries(gitdir, "-r", _sha(sha))][:MAX_FILES]


def _op_read(gitdir, sha, path):
    """{"content": text}, None instead of the text when it isn't UTF-8 text"""
    entry = next((e for e in _entries(gitdir, "-l", _sha(sha), "--", _path(path) or ".") if e["type"] == "file"), None)
    if entry is None:
        raise CacheError("File not found")
    if entry["size"] > MAX_TEXT:
        return {"content": None}
    data = _git(gitdir, "cat-file", "blob", entry["blob"])
    if b"\0" in data[:8000]:
        return {"content": None}
    try:
        return {"content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"content": None}


def _op_log(gitdir, sha, path=None, limit=50, skip=0):
    # %x1e starts each commit: --shortstat prints its line after the formatted text
    out = _text(_git(gitdir, "log", f"--max-count={int(limit)}", f"--skip={int(skip)}", "--no-ext-diff",
                     "--no-textconv", "--format=%x1e%H%x1f%h%x1f%an%x1f%ae%x1f%at%x1f%s", "--shortstat", _sha(sha),
                     "--", *([_path(path)] if path else [])))
    commits = []
    for chunk in out.split("\x1e")[1:]:
        head, _, stat = chunk.partition("\n")
        full, short, author, email, time, subject = head.split("\x1f", 5)
        commits.append({"sha": full, "short": short, "author": author, "email": email, "time": int(time),
                        "subject": subject, "stat": stat.strip()})
    return commits


def _op_show(gitdir, sha):
    meta = _text(_git(gitdir, "show", "-s", "--format=%H%x1f%an%x1f%ae%x1f%at%x1f%B", _sha(sha) + "^{commit}"))
    full, author, email, time, message = meta.split("\x1f", 4)
    diff = _text(_git(gitdir, "show", "--no-color", "--no-ext-diff", "--no-textconv", "--format=", "--stat", "-p", full))
    if len(diff) > MAX_TEXT:
        diff = diff[:MAX_TEXT].rpartition("\n")[0] + "\n[diff truncated by Salt Conductor]\n"
    return {"sha": full, "author": author, "email": email, "time": int(time), "message": message.strip(), "diff": diff}


def _op_grep(gitdir, sha, pattern, limit=200):
    # -z: a null after the name and the line number, which may both contain ":"
    out = _text(_git(gitdir, "grep", "-n", "-I", "-i", "-F", "-z", "-e", str(pattern), _sha(sha), ok=(0, 1)))
    results = []
    for line in out.split("\n")[:-1][:int(limit)]:  # not splitlines(): it also splits on form feeds
        name, _, rest = line.partition("\0")
        lineno, _, text = rest.partition("\0")
        results.append({"path": name.partition(":")[2], "line": lineno, "text": text.strip()[:200]})
    return results


OPS = {"info": _op_info, "stat": _op_stat, "tree": _op_tree, "files": _op_files, "read": _op_read, "log": _op_log,
       "show": _op_show, "grep": _op_grep}
