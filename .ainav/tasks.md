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

## Release the upgrade checker

Every PR touching it: bump `version.txt` and `pg_version` together, rebuild the binary on the
build host and commit it. Steps: `CLAUDE.md` "How to edit this?".
