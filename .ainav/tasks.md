# Common tasks

After any of these, update `.ainav` if navigation changed.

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
