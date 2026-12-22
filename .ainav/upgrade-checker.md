# Upgrade checker

All in `weka_upgrade_checker/`. One script, `weka_upgrade_checker.py`; find code by symbol, not
line. The JSON files sit beside it and are read at runtime (bundled into the binary).

## Files

| File | Holds |
|------|-------|
| `weka_upgrade_checker.py` | every check; `main()` parses args and picks the run mode |
| `upgrade_path.json` | target version → `min` / `max` source versions, `min_client_version` |
| `known_issues.json` | issue id → description, version ranges, protocol/link filters, recommendation |
| `supported_os.json` | OS id → per-distro-version supported backend/client versions |
| `version.txt` | release version; must equal `pg_version` in the script |
| `weka_upgrade_checker` | built binary, git-tracked; rebuilt on every release |
| `pyinstall.sh` | local PyInstaller build: not the release path (see `CLAUDE.md`) |

## Flow

`main()` → `target_version_check` (path + known issues) → `weka_cluster_checks` (cluster-wide,
via the CLI) → `backend_host_checks` (per host over ssh) → `client_hosts_checks` (with `-a`) →
`finish()`. `--cluster-checks-only` and `--check-specific-backend-hosts` run subsets.

## Where a check lives

| Kind | Function |
|------|----------|
| Cluster-wide (alerts, rebuild, drives, overrides, tasks, S3/NFS/SMB health) | `weka_cluster_checks` |
| Per backend host (OS, time, MTU, space, memory, kernel, CPU, ports) | `backend_host_checks` |
| Per client host | `client_hosts_checks` |
| Upgrade path, hops, fsck, mixed versions | `target_version_check` (nested `find_upgrade_path`) |
| Known issues against the hops | `check_known_issues` |
| OS support | `check_os_release`, `_check_os_distro` |
| Self version check | `check_pg_version` |

A per-host check is a shell command run by `parallel_execution` on every host, then a
parser taking `(host_name, result)` (e.g. `time_check`). Section titles are the `INFO("...")` lines: grep the
title printed in the output to find a check.

## Output

`GOOD` / `WARN` / `BAD` print and `_record` a verdict under the current `INFO` section.
`--json FILE`: `write_json_results`, written on every exit (`exit_on_signal`, `finish`);
`run_completed` marks a run that reached `finish()`.
