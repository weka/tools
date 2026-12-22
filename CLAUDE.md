# What is this?

This is a script with a set of tests to determine the viability of upgrading
WEKA in a customer environment. It is designed to test known conditions and
return a go/no-go result

## Navigation (.ainav)

Read `.ainav/index.md` first: it maps every directory and links the two topic
files (`upgrade-checker.md`: which function runs each check and the data files
it reads; `tasks.md`: where a new check, known issue, upgrade path or supported
OS goes). Max 2 hops. Fall back to grep/read only when it isn't enough.

## Guidelines

### Keep the repo map current

`.ainav/` is the map every session reads before touching anything, and its
whole value is accuracy. A stale map routes the next session to the wrong file
with full confidence — worse than no map at all.

It carries a one-line purpose for each top-level file and directory, the facts
that would otherwise cost a search to recover (which function runs each
upgrade-checker check, which JSON file holds paths, known issues and supported
OSes, and every file a new check or release must touch), and the conventions
that live in no single file.

Update it in the same change that invalidates it — a file moved, a module added,
a default changed, a convention shifted. Never as a follow-up commit.

Keep it navigational. It says where to look; it does not restate what the file
already says, and it does not grow a section for every detail.

Usage belongs in each directory's `README.md`; link to it. Topic files stay
under 3KB, `index.md` under 10KB, and every path the map names must exist.

### Agentic flow

The main agent orchestrates. Delegate when the work is independent, parallel,
or would flood context with file dumps; do it directly when it is a handful of
tool calls or a lookup whose target you already know. Set the model explicitly.

1. **Haiku** — locating: broad searches, "where is X / who calls Y". Ask for
   file:line pointers and excerpts, not conclusions.
2. **Sonnet** — well-specified edits, test runs, build/deploy loops. The brief
   names the files, the intended change, and the command that proves it.
3. **Opus** — diagnosing non-obvious bugs (version-range and upgrade-path
   logic, commands run over ssh/sudo on remote hosts, the PyInstaller binary's
   runtime environment), plans, and reviewing subagent output before reporting
   done. Skip the subagent if the main agent is already Opus.

Escalate a tier when a result is uncertain or contradicts the code; don't
retry on the same tier.

### Assumptions

When a request has a conventional reading, take it and state the assumption in
one line. Ask only when the answer changes what you'd build, or the step is hard
to reverse. Never pick silently between readings that lead to different code.

### Scope of a change

Fix what was asked, and only that. Unrelated problems you notice along the way
stay untouched — even obvious ones, even one-line ones. Mention them and offer
to open a ticket instead.

A change is in scope only if the requested fix does not work without it.

### After any code change

Once the change works, run `/simplify` on it as a whole — not after each edit.
Skip it for docs-only and one-line changes.

Then loop until a full pass finds nothing:

1. Lint the changed files: `python3 -m py_compile <changed .py files>`. Fix
   every error.
2. Comment audit: each comment you added explains *why* or is a required doc
   comment; delete any that restates *what*.
3. Test what you touched: run each changed tool's entry point with `--version`
   or `--help`.
4. Re-read your diff against these rules and fix.

### Verify before reporting done

Run the checks above and read the output before saying a change works.
"Should work" is not a result, and neither is a run you launched but never
looked at.

When a check fails, say so and show the real output. When you skipped one —
running a tool against a live cluster, no credentials, not reproducible
locally — name which and why. Silence reads as "it passed".

### Commit messages

One line, starting with a Conventional Commits type — `feat:`, `fix:`, `docs:`,
`test:`, `refactor:`, `ci:`, `chore:`, with a scope where the repo uses them
(`fix(api):`) — and short enough that GitHub shows it whole: about 72 characters.
Past that, GitHub cuts the subject and wraps the rest into the body, so a
one-line commit reads as two. No body, no bullet list, no trailing explanation —
if the change needs more words than a single subject line, those words belong in
the PR description, the code, or a comment, not in the commit. Trailers a tool
requires (`Change-Id`, `Signed-off-by`, `Co-Authored-By`) are not a body.

A PR title is the subject a squash merge keeps: it follows the same rule.

The history before this rule has none, so the bar is one of its subjects with
the type it should have carried: `fix: never understate the free-space shortfall`.

### Comments

Keep them minimal. Write a comment only when the code cannot be made obvious on
its own: a non-obvious cluster-CLI or upgrade-ordering constraint, a deliberate
omission, a workaround whose reason isn't visible in the diff. Do not comment
what the code already says.

The comment on the MTU pipeline's `if` (vs. `&&`) in `backend_host_checks`, in
the upgrade checker, is the bar — it carries information the reader cannot
recover from the code.

The test is what happens when the code is wrong. Comment what fails *silently*,
at apply time, or in only one environment — those cost a cycle to rediscover.
Say nothing about syntax, types, or API shape: `python3 -m py_compile` rejects
those instantly and loudly, so the comment buys nothing even when it is
accurate.

### Python

Applies to all Python in the repo.

- **Errors.** Catch the narrowest exception that can actually occur. No bare
  `except:`, no `except Exception: pass`. Re-raise with `raise NewError(...) from err`
  so the cause survives.
- **Resources.** Files, sockets, sessions and locks are opened with `with`. Every
  network call has an explicit timeout — `requests` has no default one.
- **Subprocess.** `subprocess.run([...], check=True)` with an argument list. Never
  `shell=True` with interpolated input.
- **Mutable defaults.** Never `def f(items=[])` — default to `None` and create
  inside.
- **Hidden inputs.** Read env and config once at the entry point and pass values
  in; no `os.environ` deep in logic. Same for time and randomness in code under
  test.
- **Types.** Annotate public functions.
- **Dependencies.** Prefer the stdlib. New packages go in the `requirements.txt`
  in that tool's directory, pinned the way the existing ones are.
- **Tests.** pytest, hermetic: fixtures over setup/teardown, `tmp_path` and
  `monkeypatch` instead of real home dirs and env. A flaky test is a bug — fix the
  wait condition, don't add a sleep.
- **Check:** `python3 -m py_compile <changed files>`.

#### In this repo

Format touched files in `topics/snapshots/locator-info/` with `black` (its
`pyproject.toml` configures it).

# How to edit this?

## Instructions for agents

 - Strip all customer-identifiable information
 - Minimise amount of text and prefer concise outputs
 - Attempt to preserve references to internal Jira references

All source files live in the `weka_upgrade_checker/` subdirectory, not the
repo root.

Branch off `master`; never commit directly to `master`.

As part of every PR:

 - Bump the version string in `weka_upgrade_checker/version.txt`. Use a patch
   bump (e.g. 1.12.8 -> 1.12.9) unless told otherwise.
 - Bump the `pg_version` in `weka_upgrade_checker/weka_upgrade_checker.py` to
   match that in version.txt
 - Compile the `weka_upgrade_checker.py` on host 172.29.5.93 -- scp the
   weka_upgrade_checker.py file to root@172.29.5.93:, ssh into 172.29.5.93 and
   run the buildit.sh script. Transfer the compiled file, at
   root@172.29.5.93:~/dist/weka_upgrade_checker to your local branch, and
   commit it (the binary is git-tracked).
 - Do NOT build locally with `weka_upgrade_checker/pyinstall.sh` -- it differs
   from the host's `buildit.sh` (system python + tarball vs. python3.8 venv)
   and produces a mismatched binary. The remote host is the only sanctioned
   build path.
