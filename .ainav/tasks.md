# Common tasks

After any of these, update `.ainav` if navigation changed.

## Add an upgrade-checker check

1. Cluster-wide: a new `INFO("...")` section in `weka_cluster_checks`. Per host: a command and
   a parser taking `(host_name, result)`, called from `backend_host_checks` /
   `client_hosts_checks` through `parallel_execution`.
2. Report only through `GOOD` / `WARN` / `BAD` so the verdict lands in `--json`.
3. Version-gated checks take `target_version`; compare with `_parse_sw_version`.

## Add a known issue

An entry in `weka_upgrade_checker/known_issues.json`, keyed by issue id. Copy an existing
entry's fields; `check_known_issues` matches it against each upgrade hop.

## Add or change an upgrade path

An entry in `weka_upgrade_checker/upgrade_path.json` keyed by target version: `min`, `max`,
`min_client_version`. `find_upgrade_path` (inside `target_version_check`) walks it.

## Add a supported OS version

`weka_upgrade_checker/supported_os.json`, under the OS id, then the distro version.

## Add a wekachecker check

1. `install/scripts.d/<workload>/NNN_<name>.sh`, executable, numbered like its neighbours.
   Workload dirs: `default/` (pre-install), `client/`, `ta/` (after joining), `k8s-client/`.
2. Set `DESCRIPTION` and `SCRIPT_TYPE` (`single` / `parallel` / `sequential`) at the top; copy
   an existing script. Honour `$FIX` for `--fix`.
3. Exit 0 PASS, 254 WARN, 255 HARDFAIL (stops testing), anything else FAIL
   (`install/scripts.d/default/README.md`). Same check for another workload: copy it there.

## Add a server model to bios_tool

An entry in `bios_tool/bios_settings.yml` under vendor → CPU (`AMD`/`Intel`) → model name.
Identical models share one block via a YAML anchor (see the Supermicro `ASG-1115S-NE316R`
entries). Format of the other config files: `bios_tool/README.md`.

## Release the repo

Automatic: `.github/workflows/release.yaml` cuts `YYYY-MM-DD[-N]` on push to `master`; the
commit types that skip a release are listed there.

## Release the upgrade checker

Every PR touching it: bump `version.txt` and `pg_version` together, rebuild the binary on the
build host and commit it. Steps: `CLAUDE.md` "How to edit this?".
