# tools navigation index

Entry point for AI navigation. Max 2 hops: this file, then one topic file. Code is the source of
truth; usage lives in each directory's `README.md`.

## Quick reference

| Area | Entry | When to use |
|------|-------|-------------|
| **Tasks** | [tasks.md](tasks.md) | Add a wekachecker check or a bios_tool server model; release the repo |
| Usage | `README.md`, `<dir>/README.md` | Install flow, per-tool usage |

## Repository layout

```
weka_upgrade_checker/   moved to weka/weka_upgrade_checker; the script left here only says so
install/                cluster install: wekachecker, wekadeploy.sh, wekaconfig, wekanetperf, weka_hvt,
                        resources_generator.py; scripts.d/ holds wekachecker's per-role check scripts
preinstall/             before install: NIC/port/kernel/PCI scripts; sbr-config/ source-based routing
postinstall/            after install: one-off fix and info scripts (failure domains, NUMA mounts, drives)
prodiags/               hardware diagnostics; testbank/ holds one test per directory
wekatester/             distributed fio performance test; fio-jobfiles/ holds the job definitions
bios_tool/              view/set BIOS settings; *.yml are per-platform setting sets
topics/                 tools grouped by topic: MBC_cluster_conversion/, S3/, SMBW/, snapshots/
utils/                  standalone helpers (core alignment, NUMA, rolling reboots, cloud/)
.github/                CI workflows (lint, commit-msg, release), scripts/check_commit_msg.py, CODEOWNERS
.pre-commit-config.yaml syntax hooks + commit-msg hook; `pre-commit install` once per clone
SPECS/wekatools.spec    RPM spec; `make` packs the tree (minus tar_excludes.txt) into an RPM
_config.yml, CNAME      GitHub Pages site for the repo
CLAUDE.md               agent rules
```

## Tooling

No test suite. CI on PRs: `lint.yaml` runs pre-commit on changed files only (the tree predates
it); `commit-msg.yaml` checks each commit and the PR title. `release.yaml` cuts a dated GitHub release
on push to `master` (see tasks.md).
`Makefile`: `make` (RPM build) · `make clean`.
`topics/snapshots/locator-info/pyproject.toml` configures `black` for that tool only.
