# Design decisions

## 2026-12: audit

**Refactor in place, no new layers.** The structure (blueprints over a few client modules) suits the
size of the project. Only duplicated code was merged. Rejected: a service layer, too risky while
there were no tests.

**Users only see their own jobs and events.** Reading the job cache from PostgreSQL bypasses Salt's
`external_auth`, so results of other users' commands were visible to everybody. Administrators see
everything; other users see their own jobs, the live events of those jobs, and no stored events. A
job without a known owner is for administrators only. Rejected: evaluating the Salt ACL for each
job, which would mean reimplementing Salt's matching.

**A save is refused when the file or the branch changed since it was opened.** All users share one
working copy per repository; the editor sends back the version (SHA-256) and branch it opened.
Rejected: one working copy per user, which needs its own handling of merges, disk space and
uncommitted work.

**A failed git operation leaves the working copy as it was.** Conflicting pulls and reverts are
undone and reported, conflicts are resolved outside Salt Conductor.

**Failed actions are audited** (`audited()` in `core.py`): a command that timed out may have run.

**Only a full top-file run counts for compliance.** `state.apply nginx` is ignored; an error or an
empty return is a failure.

**Strict Content-Security-Policy.** Inline scripts need `nonce="{{ csp_nonce() }}"`, inline handlers
(`onclick=`) don't run. Data sent by minions goes through `SW.esc()` before `innerHTML`.

## 2026-12: read-only git sources

**The git pages can read the cache of the master** (`CONDUCTOR_GIT_SOURCE`), in place when it is
mounted or through salt-api, which is also the fallback. Rejected: mirroring the cache into the data
directory (a second copy to keep in sync).

**One file does the reading, `conductor_git.py`.** It is a Salt runner, and the application loads the
same file for the mounted cache, so both sources behave alike. Rejected: `salt.cmd` with `cp.*`, which
gives access to every execution module on the master, has no history and doesn't cover git_pillar.

**The runner only accepts named operations** on commit ids, never git arguments: a user allowed to
call it must not be able to run commands on the master.

**A remote that is set but fails is an error, not a reason to fall back**: silently showing another
source would hide the problem, and turn an editable repository into a read-only one.

## Known limits

* With `salt-api`, Salt keeps the results of the runner in its job cache, git pillar files included.
* Caches are per Gunicorn worker: "Clear Conductor cache" clears one worker, the others follow when
  their entries expire (10 minutes at most).
* Salt tokens are stored in clear in PostgreSQL.
* The `conductor_db` ext_pillar returns an empty pillar when PostgreSQL is down (and logs an error).
* Failed logins are audited but not rate limited.
