#!/usr/bin/env python3
"""Check a commit message against the CLAUDE.md "Commit messages" rule."""

import os
import re
import sys
from pathlib import Path

TYPES = ("feat", "fix", "docs", "test", "refactor", "ci", "chore", "perf", "style", "build", "revert")
SUBJECT = re.compile(rf"^({'|'.join(TYPES)})(\([\w./-]+\))?!?: \S")
TRAILER = re.compile(r"^[A-Za-z][A-Za-z0-9-]*: \S")
AUTOSQUASH = re.compile(r"^(fixup|squash|amend)! ")
MAX_SUBJECT = 72


def problems(message: str, allow_autosquash: bool) -> list[str]:
    # Git strips these itself when it writes the commit; the hook sees them first.
    lines = message.split("# ------------------------ >8 ------------------------")[0].splitlines()
    lines = [line.rstrip() for line in lines if not line.startswith("#")]
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        return ["empty commit message"]

    subject, rest = lines[0], lines[1:]
    if allow_autosquash and AUTOSQUASH.match(subject):
        return []

    found = []
    if not SUBJECT.match(subject):
        found.append(f"subject must start with a type ({', '.join(TYPES)}), e.g. 'fix(scope): ...'")
    if len(subject) > MAX_SUBJECT:
        found.append(f"subject is {len(subject)} characters; keep it to {MAX_SUBJECT}")
    body = [line for line in rest if line and not TRAILER.match(line)]
    if body:
        found.append(f"no body allowed, only trailers such as Co-Authored-By; got: {body[0]!r}")
    return found


def main() -> int:
    message = Path(sys.argv[1]).read_text(encoding="utf-8")
    # The repo rebase-merges, so a fixup! commit in a PR would land on master as-is.
    found = problems(message, allow_autosquash=os.environ.get("CI") != "true")
    for problem in found:
        print(f"commit message: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
