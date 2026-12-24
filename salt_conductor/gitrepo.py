"""Working-copy management for the states / pillar git repositories."""

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import tempfile

TEXT_EXTENSIONS = {
    ".sls", ".jinja", ".j2", ".yml", ".yaml", ".json", ".py", ".sh", ".conf", ".cfg",
    ".ini", ".txt", ".md", ".rst", ".toml", ".xml", ".html", ".css", ".js", ".pem",
    ".pub", ".service", ".tmpl", ".template", ".csv", "",
}


class GitError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def redact_url(url):
    """Hide the password of a URL. Over http(s) the user name is often the token itself."""
    scheme, sep, rest = (url or "").partition("://")
    authority, slash, path = rest.partition("/")
    if not sep or "@" not in authority:
        return url
    creds, host = authority.rsplit("@", 1)
    user, colon, _ = creds.partition(":")
    if scheme in ("http", "https"):
        creds = "***"
    elif colon:
        creds = f"{user}:***"
    return f"{scheme}://{creds}@{host}{slash}{path}"


def content_id(data):
    """Identifies a version of a file ("" when it doesn't exist), to detect concurrent edits."""
    return "" if data is None else hashlib.sha256(data).hexdigest()


def _author_env(name, email):
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def sls_names(paths):
    """SLS names (dotted) of .sls files, without the top files and the custom modules."""
    names = set()
    for rel in paths:
        if rel.startswith("_"):
            continue
        name = rel[:-4].replace("/", ".")
        if name.endswith(".init"):
            name = name[:-5]
        if name != "top":
            names.add(name)
    return sorted(names)


class GitRepo:
    source = "upstream"
    read_only = False

    def __init__(self, name, url, workdir, default_branch="main"):
        self.name = name
        self.url = url
        self.workdir = workdir
        self.default_branch = default_branch

    # -- plumbing ---------------------------------------------------------
    @property
    def configured(self):
        return bool(self.url)

    def _global_config(self):
        """Global git config trusting repositories owned by another uid (e.g. shared with the
        salt-master container). GIT_CONFIG_* variables would not reach the local receive-pack
        spawned by a push, GIT_CONFIG_GLOBAL does. The user's own ~/.gitconfig is included."""
        path = os.path.join(os.path.dirname(self.workdir) or ".", ".gitconfig-conductor")
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[safe]\n\tdirectory = *\n[include]\n\tpath = ~/.gitconfig\n")
        return path

    def _git(self, *args, check=True, env=None, timeout=60, cwd=None):
        run_env = dict(
            os.environ,
            GIT_TERMINAL_PROMPT="0",
            LC_ALL="C",
            GIT_CONFIG_GLOBAL=self._global_config(),
            # A file name is never a pattern. Not for the other commands: "stash" uses patterns internally.
            GIT_LITERAL_PATHSPECS="1" if "--" in args else "0",
        )
        if env:
            run_env.update(env)
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=cwd or self.workdir,
                capture_output=True,
                encoding="utf-8",
                errors="replace",  # old commits and files can be in any encoding
                env=run_env,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {args[0]} timed out after {timeout} s", 504) from exc
        if check and proc.returncode != 0:
            error = (proc.stderr or proc.stdout).strip() or f"git {args[0]} failed"
            raise GitError(error.replace(self.url, redact_url(self.url)) if self.url else error)
        return proc.stdout

    @contextlib.contextmanager
    def lock(self):
        os.makedirs(os.path.dirname(self.workdir) or ".", exist_ok=True)
        with open(f"{self.workdir}.lock", "w", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def ensure(self):
        if not self.configured:
            raise GitError(f"No git remote configured for the {self.name} repository")
        if os.path.isdir(os.path.join(self.workdir, ".git")):
            return
        with self.lock():
            if os.path.isdir(os.path.join(self.workdir, ".git")):
                return
            os.makedirs(os.path.dirname(self.workdir), exist_ok=True)
            self._git("clone", self.url, self.workdir, cwd=os.path.dirname(self.workdir), timeout=300)
            self._git("config", "user.name", "Salt Conductor")
            self._git("config", "user.email", "conductor@localhost")

    def safe_path(self, path):
        path = (path or "").strip("/")
        full = os.path.realpath(os.path.join(self.workdir, path))
        root = os.path.realpath(self.workdir)
        if full != root and not full.startswith(root + os.sep):
            raise GitError("Invalid path")
        rel = os.path.relpath(full, root)
        if rel.split(os.sep)[0] == ".git":
            raise GitError("Access to .git is not allowed")
        return full, "" if rel == "." else rel

    # -- branches -----------------------------------------------------------
    def current_branch(self):
        return self._git("rev-parse", "--abbrev-ref", "HEAD").strip()

    def branches(self):
        out = self._git("for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes/origin")
        names = set()
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("origin/"):
                line = line[len("origin/"):]
            if line and line not in ("HEAD", "origin"):
                names.add(line)
        return sorted(names, key=lambda b: (b != self.default_branch, b))

    def checkout(self, branch):
        if not re.match(r"^\w[\w./-]*$", branch):
            raise GitError("Invalid branch name")
        with self.lock():
            local = self._git("branch", "--list", branch).strip()
            if local:
                self._git("checkout", branch)
            else:
                self._git("checkout", "-b", branch, "--track", f"origin/{branch}")

    def create_branch(self, name, start=None):
        if not re.match(r"^[A-Za-z0-9][\w.-]*$", name):
            raise GitError("Invalid branch name (letters, digits, '.', '_' and '-')")
        if start and not re.match(r"^\w[\w./-]*$", start):
            raise GitError("Invalid starting point")
        with self.lock():
            self._git("checkout", "-b", name, start or "HEAD")
            self._git("push", "-u", "origin", name, timeout=120)

    def pull(self):
        with self.lock():
            self._git("fetch", "--prune", "origin", timeout=120)
            branch = self.current_branch()
            if not self._git("ls-remote", "--heads", "origin", branch).strip():
                return "Branch has no upstream yet"
            if not self.status():
                return self._git("merge", "--ff-only", f"origin/{branch}").strip()

            before = self._git("rev-parse", "HEAD").strip()
            self._git("reset", "-q")  # stash refuses files only known with "add -N"
            self._git("stash", "push", "--include-untracked", "-m", "conductor-autostash")
            try:
                out = self._git("merge", "--ff-only", f"origin/{branch}").strip()
            except GitError:
                self._git("stash", "pop")
                raise
            try:
                self._git("stash", "pop")
            except GitError as exc:
                # Conflict: go back to the state before the pull rather than leave conflict markers
                # in files that could be deployed. Everything uncommitted is in the stash.
                self._git("reset", "-q", "--hard", before)
                self._git("clean", "-fdq")
                self._git("stash", "pop")
                raise GitError("Nothing was pulled: the remote changed files that also have uncommitted changes "
                               "here. Commit or discard them first.", 409) from exc
            self._git("reset", "-q")
            return out

    def ahead_behind(self):
        branch = self.current_branch()
        out = self._git("rev-list", "--left-right", "--count", f"{branch}...origin/{branch}", check=False).split()
        if len(out) == 2:
            return int(out[0]), int(out[1])
        return 0, 0

    def _check_branch(self, expected):
        """Call with the lock held: a branch switch must not slip in after the check."""
        current = self.current_branch()
        if current != expected:
            raise GitError(f"The repository was switched from {expected} to {current} since you opened this page. "
                           "Reload it before saving.", 409)

    # -- files ------------------------------------------------------------
    def tree(self, path=""):
        full, rel = self.safe_path(path)
        if not os.path.isdir(full):
            raise GitError("Not a directory")
        changed = {c["path"]: c["status"] for c in self.status()}
        entries = []
        for name in os.listdir(full):
            if name == ".git":
                continue
            p = os.path.join(full, name)
            relp = os.path.join(rel, name) if rel else name
            is_dir = os.path.isdir(p)
            status = changed.get(relp)
            if is_dir and not status:
                prefix = relp + "/"
                status = "M" if any(k.startswith(prefix) for k in changed) else None
            entries.append({
                "name": name,
                "path": relp,
                "type": "dir" if is_dir else "file",
                "size": 0 if is_dir else os.path.getsize(p),
                "status": status,
            })
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        return entries

    def walk_files(self, suffix=None):
        out = []
        for root, dirs, files in os.walk(self.workdir):
            dirs[:] = [d for d in dirs if d != ".git"]
            for f in files:
                rel = os.path.relpath(os.path.join(root, f), self.workdir)
                if suffix is None or rel.endswith(suffix):
                    out.append(rel)
        return sorted(out)

    def sls_list(self):
        """Return SLS names (dotted) present in the working copy."""
        return sls_names(self.walk_files(".sls"))

    def is_file(self, path):
        return os.path.isfile(self.safe_path(path)[0])

    def prefetch(self, *ops):
        """Only useful when reading is slow, see CachedRepo."""

    def read(self, path):
        full, _ = self.safe_path(path)
        if not os.path.isfile(full):
            raise GitError("File not found")
        with open(full, "rb") as fh:
            data = fh.read()
        if b"\0" in data[:8000]:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None  # saving it back as UTF-8 would corrupt it

    def version(self, path):
        """Identifies the current content of a file, see write()."""
        full, _ = self.safe_path(path)
        try:
            with open(full, "rb") as fh:
                return content_id(fh.read())
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return content_id(None)

    def write(self, path, content, branch, version):
        """Save a file that was opened as `version` on `branch`.

        The working copy is shared by all users: the save is refused if the file or the checked out
        branch changed in the meantime, instead of silently dropping somebody's work.
        Returns the relative path and the new version.
        """
        full, rel = self.safe_path(path)
        if not rel:
            raise GitError("Invalid file name")
        with self.lock():
            self._check_branch(branch)
            if self.version(rel) != version:
                raise GitError(f"{rel} was changed by somebody else since you opened it. Copy your text, "
                               "reload the page and apply your changes again.", 409)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            data = content.replace("\r\n", "\n").encode()
            with open(full, "wb") as fh:
                fh.write(data)
        return rel, content_id(data)

    def mkdir(self, path):
        full, rel = self.safe_path(path)
        with self.lock():
            os.makedirs(full, exist_ok=True)
            # git doesn't track empty dirs
            if not os.listdir(full):
                open(os.path.join(full, ".gitkeep"), "w", encoding="utf-8").close()
        return rel

    def delete(self, path):
        full, rel = self.safe_path(path)
        if not rel:
            raise GitError("Refusing to delete the repository root")
        with self.lock():
            if os.path.isdir(full):
                shutil.rmtree(full)
            elif os.path.exists(full):
                os.remove(full)

    def rename(self, old, new):
        src, src_rel = self.safe_path(old)
        dst, rel = self.safe_path(new)
        with self.lock():
            if not src_rel or not os.path.exists(src):
                raise GitError("File not found")
            if os.path.exists(dst):
                raise GitError("Destination already exists")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
        return rel

    # -- changes ----------------------------------------------------------
    def status(self):
        # -z: file names as they are, instead of quoted and escaped
        fields = iter(self._git("status", "--porcelain=v1", "-uall", "-z").split("\0"))
        changes = []
        for field in fields:
            if len(field) < 4:
                continue
            code, path = field[:2].strip() or "M", field[3:]
            if code[0] in "RC":
                next(fields, None)  # the original name follows in its own field
            changes.append({"path": path, "status": "A" if code == "??" else code[0]})
        return changes

    def diff(self, path=None):
        """Uncommitted changes, new files included."""
        with self.lock(), tempfile.TemporaryDirectory() as tmp:
            # "add -N" makes the new files show up; done on a copy of the index because stash and
            # other commands don't work with such entries
            index = os.path.join(tmp, "index")
            real = os.path.join(self.workdir, ".git", "index")
            if os.path.exists(real):
                shutil.copyfile(real, index)
            env = {"GIT_INDEX_FILE": index}
            self._git("add", "-N", "--", path or ".", check=False, env=env)
            return self._git("diff", "--no-color", "HEAD", "--", path or ".", check=False, env=env)

    def discard(self, path=None):
        with self.lock():
            target = path or "."
            self._git("reset", "-q", "HEAD", "--", target, check=False)
            self._git("checkout", "--", target, check=False)
            self._git("clean", "-fdq", "--", target, check=False)

    def commit(self, message, author_name, author_email, branch, paths=None):
        if not message.strip():
            raise GitError("A commit message is required")
        with self.lock():
            self._check_branch(branch)
            self._git("reset", "-q")  # commit the given paths only, not what was staged before
            if paths:
                self._git("add", "-A", "--", *paths)
            else:
                self._git("add", "-A")
            if not self._git("diff", "--cached", "--name-only").strip():
                raise GitError("Nothing to commit")
            self._git("commit", "-q", "-m", message, env=_author_env(author_name, author_email))
            return self._git("rev-parse", "HEAD").strip()

    def push(self):
        with self.lock():
            branch = self.current_branch()
            return self._git("push", "origin", f"{branch}:{branch}", timeout=120)

    # -- history ------------------------------------------------------------
    def log(self, path=None, limit=50, skip=0):
        # %x1e starts each commit: --shortstat prints its line after the formatted text
        fmt = "%x1e%H%x1f%h%x1f%an%x1f%ae%x1f%at%x1f%s"
        args = ["log", f"--max-count={limit}", f"--skip={skip}", f"--format={fmt}", "--shortstat"]
        if path:
            args += ["--", path]
        out = self._git(*args, check=False)
        commits = []
        for chunk in out.split("\x1e")[1:]:
            head, _, stat = chunk.partition("\n")
            sha, short, author, email, time, subject = head.split("\x1f", 5)
            commits.append({"sha": sha, "short": short, "author": author, "email": email, "time": int(time),
                            "subject": subject, "stat": stat.strip()})
        return commits

    def show(self, sha):
        if not re.match(r"^[0-9a-fA-F]{4,40}$", sha):
            raise GitError("Invalid commit id")
        meta = self._git("show", "-s", "--format=%H%x1f%an%x1f%ae%x1f%at%x1f%B", sha)
        parts = meta.split("\x1f", 4)
        diff = self._git("show", "--no-color", "--format=", "--stat", "-p", sha)
        return {
            "sha": parts[0], "author": parts[1], "email": parts[2], "time": int(parts[3]),
            "message": parts[4].strip(), "diff": diff,
        }

    def file_at(self, sha, path):
        if not re.match(r"^[0-9a-fA-F]{4,40}$", sha):
            raise GitError("Invalid commit id")
        _, rel = self.safe_path(path)
        return self._git("show", f"{sha}:{rel}")

    def revert(self, sha, author_name, author_email):
        if not re.match(r"^[0-9a-fA-F]{4,40}$", sha):
            raise GitError("Invalid commit id")
        with self.lock():
            try:
                self._git("revert", "--no-edit", sha, env=_author_env(author_name, author_email))
            except GitError as exc:
                if not os.path.exists(os.path.join(self.workdir, ".git", "REVERT_HEAD")):
                    raise  # git refused to start
                # don't leave the shared working copy in the middle of a revert
                self._git("revert", "--abort")
                raise GitError(f"This commit cannot be reverted automatically: later commits changed the same "
                               f"lines. Nothing was changed.\n{exc}", 409) from exc
            return self._git("rev-parse", "HEAD").strip()

    def grep(self, pattern, limit=200):
        out = self._git("grep", "-n", "-I", "-i", "--full-name", "-F", "-e", pattern, check=False)
        results = []
        for line in out.splitlines()[:limit]:
            path, _, rest = line.partition(":")
            lineno, _, text = rest.partition(":")
            results.append({"path": path, "line": lineno, "text": text.strip()[:200]})
        return results
