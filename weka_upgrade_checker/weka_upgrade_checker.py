#!/usr/bin/env python3

import argparse
import atexit
import base64
import concurrent.futures
import datetime
import heapq
import ipaddress
import itertools
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tarfile
import threading
import time
from subprocess import run
import warnings
from collections import Counter, defaultdict, namedtuple
import textwrap

warnings.filterwarnings("ignore", category=DeprecationWarning, module="distutils")

if sys.version_info < (3, 8):
    print("Must have Python version 3.8 or later installed.")
    sys.exit(1)

# Ensure 'packaging' is installed
try:
    import pkg_resources
    pkg_resources.get_distribution("packaging")
except (pkg_resources.DistributionNotFound, ImportError):
    print("The 'packaging' module is not installed. Installing it now...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "packaging"])

from packaging.version import parse as V, InvalidVersion


def _clean_subprocess_env():
    """Env for spawning *system* binaries (e.g. ssh) from a PyInstaller binary.

    PyInstaller points LD_LIBRARY_PATH at its _MEIxxxx bundle dir so the frozen
    app loads its own libs; inherited by child processes, this makes system ssh
    load the bundled libselinux.so.1 and emit 'no version information available'
    warnings. Restore the original library path (saved by the bootloader as
    *_ORIG) so ssh uses the host's libs instead.
    """
    env = dict(os.environ)
    for key in ("LD_LIBRARY_PATH", "LD_PRELOAD", "DYLD_LIBRARY_PATH"):
        orig = env.pop(key + "_ORIG", None)
        if orig is not None:
            env[key] = orig
        else:
            env.pop(key, None)
    return env


# ssh's own exit code for connect/auth failures, as opposed to a remote command
# that ran and returned non-zero.
SSH_EXIT_ERROR = 255


def _ssh_failed(result):
    """True when ssh itself failed to establish the session."""
    if isinstance(result, bool):
        return False
    if isinstance(result, int):
        return result == SSH_EXIT_ERROR
    if isinstance(result, subprocess.CompletedProcess):
        return result.returncode == SSH_EXIT_ERROR
    return False


def _host_id(host):
    """Display name used to match a host across the ssh_*_hosts lists.

    Hosts arrive either as dicts from cluster discovery or as bare strings when
    the user names them with -b, so both shapes have to be handled.
    """
    if isinstance(host, dict):
        return host.get("hostname") or host.get("name") or host.get("ip", "unknown")
    return host


def _addr_kind(addr):
    """Label an ssh target as an IP or a hostname."""
    try:
        ipaddress.ip_address(addr)
    except (ValueError, TypeError):
        return "hostname"
    return "IP"


def _ssh_via(host):
    """Which address the connection actually used, for the result line."""
    if host is None:
        return ""
    target = host.get("ssh_target") if isinstance(host, dict) else host
    if not target:
        return ""
    return f" (connected via {_addr_kind(target)} {target})"


def _ssh_tried(host):
    """Which addresses were attempted, for the failure line."""
    if host is None:
        return ""
    targets = _ssh_targets(host)
    if not targets:
        return ""
    return " (tried " + ", ".join(f"{_addr_kind(t)} {t}" for t in targets) + ")"


def _ssh_targets(host):
    """Addresses to try for a host, in preference order.

    The cluster's primary IP is not always reachable over ssh -- it can sit on a
    data network whose NIC is DPDK-bound, so the kernel has no route to it and
    ssh fails with 255 while the host's name still resolves. Try the IP first,
    then fall back to the name. Once one works it is cached on the host dict so
    later checks do not retry the failed address.
    """
    if not isinstance(host, dict):
        return [host]
    if host.get("ssh_target"):
        return [host["ssh_target"]]
    targets = []
    for key in ("ip", "hostname", "name"):
        value = host.get(key)
        if value and value not in targets:
            targets.append(value)
    return targets


pg_version = "1.14.6"
known_issues_file = "known_issues.json"

log_file_path = os.path.abspath("./weka_upgrade_checker.log")
logging.basicConfig(
    handlers=[logging.FileHandler(filename=log_file_path, encoding="utf-8", mode="w")],
    format="%(asctime)s %(name)s:%(levelname)s:%(message)s",
    datefmt="%F %A %T",
    level=logging.DEBUG,
)

if sys.stdout.encoding != "UTF-8":
    if sys.version_info >= (3, 8):
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore

logger = logging.getLogger(__name__)


class colors:
    HEADER = "\033[95m"
    OKPURPLE = "\033[95m"
    OKBLUE = "\033[94m"
    OKCYAN = "\033[96m"
    OKGREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"


num_warn = 0
num_bad = 0
num_good = 0

# One record per verdict, for --json. A section's check_id stays the same when its heading is reworded;
# a verdict passes check= when its section holds more than one check.
check_results = []
current_section = None
current_check_id = None
current_detail = None
current_object = None
source_version = None
json_output_path = None
# The JSON is written on any exit, a crash included; only a run that reaches finish() is complete.
run_completed = False


# The product rule a check copies, as <component>:<function>, so its verdict can be compared with the product's.
CHECK_MIRRORS = {
    "rebuild": "upgrade:verifyNoRebuild",
    "active-unwritable-drives": "upgrade:verifyAllDisksWritable",
    "backend-available-memory": "upgrade:verifyAvailableMemory",
    "backend-data-dir-space": "agent:ensure_available_space",
    "hugepage-max-map-count": "resources:ensureMaxMapCount",
    "clean-fsck-intermediate-hop": "upgrade:verifyCleanFsckSinceLastUpgrade",
    "clean-fsck-since-upgrade": "upgrade:verifyCleanFsckSinceLastUpgrade",
}


def _record(verdict, text, check=None, obj=None, remediation=None):
    section_id = current_check_id or re.sub(r"[^a-z0-9]+", "-", (current_section or "general").lower()).strip("-")
    check_id = f"{section_id}.{check}" if check else section_id
    if obj is not None:
        obj = {"type": obj[0], "name": str(obj[1])}
    check_results.append({
        "id": check_id,
        "section": current_section,
        "detail": current_detail,
        "object": obj or current_object,
        "verdict": verdict,
        "message": text,
        "remediation": remediation,
        "mirrors": CHECK_MIRRORS.get(check_id, CHECK_MIRRORS.get(section_id)),
    })


def per_host(items):
    """Iterate (host, ...) items with each verdict recorded against that host until the loop ends."""
    global current_object
    saved = current_object
    try:
        for item in items:
            current_object = {"type": "host", "name": str(item[0])}
            yield item
    finally:
        current_object = saved


def ECHO(text):
    wrapped_text = textwrap.fill(text, width=150, subsequent_indent="          ")
    print(f"{colors.OKPURPLE}{' ' * 9}ℹ️  {wrapped_text}{colors.ENDC}")
    logging.info(wrapped_text)

def INFO(text, section=True, check_id=None):
    global current_section, current_check_id, current_detail
    if section:
        current_section, current_check_id, current_detail = text.strip(), check_id, None
    nl = "\n"
    wrapped_text = textwrap.fill(text, width=150, subsequent_indent="          ")
    print(f"{colors.OKPURPLE}{nl}{wrapped_text}{nl}{colors.ENDC}")
    logging.info(wrapped_text)


def clear_detail():
    """For a verdict on a host that got no sub-heading, so it doesn't inherit the previous host's."""
    global current_detail
    current_detail = None


def INFO2(text, as_detail=True):
    global current_detail
    if as_detail:
        current_detail = text.strip()
    nl = "\n"
    wrapped_text = textwrap.fill(text, width=150, subsequent_indent="          ")
    print(f"{colors.OKCYAN}{nl}{wrapped_text}{nl}{colors.ENDC}")
    logging.info(wrapped_text)


def GOOD(text, **where):
    global num_good
    wrapped_text = textwrap.fill(text, width=150, subsequent_indent="          ")
    print(f"{colors.OKGREEN}{' ' * 5}✅  {wrapped_text}{colors.ENDC}")
    logging.info(wrapped_text)
    num_good += 1
    _record("pass", text, **where)


def WARN(text, **where):
    wrapped_text = textwrap.fill(text, width=150, subsequent_indent="          ")
    global num_warn
    print(f"{colors.WARNING}{' ' * 5}⚠️  {wrapped_text}{colors.ENDC}")
    logging.warning(wrapped_text)
    num_warn += 1
    _record("warn", text, **where)


def WARN2(text, **where):
    nl = "\n"
    wrapped_text = textwrap.fill(text, width=150, subsequent_indent="          ")
    global num_warn
    print(f"{colors.WARNING}{' ' * 5}{wrapped_text}{nl}{colors.ENDC}")
    logging.warning(wrapped_text)
    num_warn += 1
    _record("warn", text, **where)


def BAD(text, **where):
    global num_bad
    indent = "          "
    # Wrap each explicitly-separated line on its own so caller-supplied "\n" line
    # breaks are preserved (textwrap.fill would otherwise collapse them to spaces).
    wrapped_lines = [
        textwrap.fill(line, width=150, subsequent_indent=indent)
        for line in text.split("\n")
    ]
    wrapped_text = ("\n" + indent).join(wrapped_lines)
    print(f"{colors.FAIL}{' ' * 5}❌  {wrapped_text}{colors.ENDC}")
    logging.debug("\n".join(wrapped_lines))
    num_bad += 1
    _record("fail", text, **where)


_GLYPHS = "=4yZulGa0BSe0lmdlJnYgUGbvh2dgUGa0Byb05WagQ3buBSZydSdvlHImlGIv5WayVGZ1REIsVEIy9GIsIXZkVHRgwCa1BicvBCLzNXZuVGZ1REIzlGSgwCa1BCLy9GI0FGa0BCL39mbrBSdvlFIuUWbgwGbhNGI19WegQXYodHIzdCdhhGdg82Ug4SZkVHRgUGa0BSbnkEIuk2azd3biVGTg4icNBSZydSdvlFIucSarN3dvJWZMBiLy10JgQ3buBSbhBSS"


def _seq(_b):
    return base64.b64decode(_b[::-1].encode()).decode()


def _paint(_s):
    _p = (colors.OKCYAN, colors.OKGREEN, colors.WARNING, colors.OKPURPLE, colors.OKBLUE, colors.FAIL)
    return "".join(
        f"{_p[_i % len(_p)]}{_w} {colors.ENDC}" for _i, _w in enumerate(_s.split(" "))
    )


# ---------------------------------------------------------------------------
# 6.x JSON compatibility
# ---------------------------------------------------------------------------
# WEKA 6.x reworked `weka ... -J` output: many keys renamed (mostly camelCase ->
# snake_case, plus some outright renames such as host_id -> container) and typed
# IDs ("HostId<3>", "NodeId<121>") became bare ints. These helpers let each call
# site accept either schema; 4.x/5.x behaviour is unchanged because the legacy
# key is always tried first.
_MISSING = object()


def _jget(obj, *keys, default=None):
    """Value of the first of *keys* present in dict *obj*, else *default*."""
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k, _MISSING)
            if v is not _MISSING:
                return v
    return default


def _typed_id(value, kind):
    """Normalize a 6.x bare-int id to the legacy "<kind>Id<N>" form; pass legacy ids through."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        return f"{kind}Id<{value}>"
    return str(value)


class Host:
    def __init__(self, host_json):
        self.typed_id = _typed_id(_jget(host_json, "host_id", "id"), "Host")
        self.id = re.search("HostId<(\\d+)>", self.typed_id)[1]  # type: ignore
        ips = host_json.get("ips") or [None]
        self.ip = str(_jget(host_json, "host_ip", default=ips[0]))
        self.port = str(_jget(host_json, "mgmt_port", "port"))
        self.hostname = str(host_json["hostname"])
        self.mode = str(host_json["mode"])
        self.is_up = host_json["status"]
        self.state = host_json["state"]
        self.sw_version = host_json["sw_version"]
        self.container = _jget(host_json, "container_name", "name")
        self.cores = host_json["cores"]
        self.cores_ids = _jget(host_json, "cores_ids", "core_ids")
        self.memory = host_json["memory"]
        _rel = _jget(host_json, "sw_release_string", "sw_release")
        self.sw_release_string = str(_rel) if _rel is not None else None
        self.machine_id = str(_jget(host_json, "machine_identifier", "machine_id"))
        self.mlx = (
            str(host_json["os_info"]["drivers"]["mlx5_core"])
            if "mlx5_core" in host_json
            else None
        )
        self.kernel_name = (
            str(host_json["os_info"]["kernel_name"])
            if "kernel_name" in host_json
            else None
        )
        self.kernel_release = (
            str(host_json["os_info"]["kernel_release"])
            if "kernel_release" in host_json
            else None
        )
        self.aws_zone = (
            str(host_json["aws"]["availability_zone"])
            if "availability_zone" in host_json
            else None
        )
        self.aws_id = (
            str(host_json["aws"]["instance_id"]) if "instance_id" in host_json else None
        )
        self.aws_type = (
            str(host_json["aws"]["instance_type"])
            if "instance_type" in host_json
            else None
        )


class Spinner:
    def __init__(self, message, color=colors.OKCYAN):
        self.message = message
        self.color = color

    def start(self):
        self.running = True
        self.spinner_index = 0
        self.spinner_chars = [
            "         ",
            "▶        ",
            "▷▶       ",
            "▷▷▶      ",
            "▷▷▷▶     ",
            " ▷▷▶▶    ",
            "  ▷▶▶▶   ",
            "   ▶▶▶▶  ",
            "    ▶▶▶▶ ",
            "     ▶▶▶▶",
            "      ▶▶▶",
            "       ▶▶",
            "        ▶",
            "         ",
            "        ◀",
            "       ◀◁",
            "      ◀◁◁",
            "     ◀◁◁◁",
            "    ◀◀◁◁ ",
            "   ◀◀◀◁  ",
            "  ◀◀◀◀   ",
            " ◀◀◀◀    ",
            "◀◀◀◀     ",
            "◀◀◀      ",
            "◀◀       ",
            "◀        ",
            "         ",
        ]
        self.spinner_length = len(self.spinner_chars)

        def spin():
            while self.running:
                sys.stdout.write(
                    "\r"
                    + self.color
                    + self.message
                    + self.spinner_chars[self.spinner_index]
                    + "\r \b"
                )
                sys.stdout.flush()
                self.spinner_index = (self.spinner_index + 1) % self.spinner_length
                time.sleep(0.1)

        self.spinner_thread = threading.Thread(target=spin)
        self.spinner_thread.start()

    def stop(self):
        self.running = False
        self.spinner_thread.join()
        sys.stdout.write(
            "\r" + " " * (len(self.message) + len(self.spinner_chars) + 2) + "\r"
        )
        sys.stdout.flush()

def printlist(lst, num):
    #global num_warn

    for i in range(0, len(lst), num):
        msg = " ".join(str(x) for x in lst[i : i + num])
        ECHO(msg)
        #num_warn += 1


def create_tar_file(source_file, output_path):
    now = datetime.datetime.now()
    timestamp = now.strftime("%Y-%m-%d_%H-%M-%S")
    tar_file_name = f"{os.path.splitext(source_file)[0]}_{timestamp}.tar.gz"
    with tarfile.open(tar_file_name, "w:gz") as tar:
        tar.add(source_file)


def get_online_version():
    git_file_url = "https://raw.githubusercontent.com/weka/tools/master/weka_upgrade_checker/weka_upgrade_checker.py"

    try:
        file_content = subprocess.check_output(
            ["curl", "-s", "--connect-timeout", "5", git_file_url],
            encoding="utf-8",
            universal_newlines=True,
        )

        if not file_content:
            return None  # Handle case where the file is empty

        search_version = "pg_version ="
        found_version = []

        for line in file_content.splitlines():
            if line.strip().startswith(search_version):
                online_version = line.split("=", 1)[1].strip().strip('"')
                found_version.append(online_version)

        return found_version[0] if found_version else None

    except subprocess.CalledProcessError:
        return None


def check_pg_version():
    INFO("VERIFYING IF RUNNING LATEST VERSION OF WEKA UPGRADE CHECKER", check_id="checker-latest-version")
    online_version = get_online_version()

    if online_version:
        if V(pg_version) < V(online_version):
            BAD(f"You are not running the latest version of the WEKA upgrade checker - current version {pg_version}, latest version {online_version}\n")
        else:
            GOOD(f"Running the latest version of WEKA upgrade checker {pg_version}\n")
    else:
        WARN(f"Unable to verify if this is the latest version of the WEKA upgrade checker - currently running {pg_version}\n" \
              "Check https://github.com/weka/tools/blob/master/weka_upgrade_checker/version.txt to validate."
            )


####################################################
# WEKA CLUSTER CHECKS BEGIN
####################################################
# Bundles everything weka_cluster_checks() hands back to main(), so callers use
# named fields (results.weka_version) instead of fragile positional indices.
ClusterCheckResults = namedtuple(
    "ClusterCheckResults",
    [
        "backend_hosts",
        "ssh_bk_hosts",
        "client_hosts",
        "ssh_cl_hosts",
        "weka_info",
        "backend_ips",
        "s3_status",
        "weka_version",
        "link_type",
        "obj_store_enabled",
        "good_nfs_hosts",
        "multi_org",
    ],
)


CLI_OVERVIEW_URL = "https://docs.weka.io/5.1/getting-started-with-weka/weka-cli-overview"
BREAKING_CHANGES_URL = "https://docs.weka.io/operation-guide/upgrading-weka-versions/breaking-changes"
# Cumulative: every entry with source < version <= target is reported.
BREAKING_CHANGES = {
    "6.0": "Several NFS CLI subcommands, NFS API role requirements, and JSON output keys have changed.",
    "6.1": "Replication API status fields, the cluster-link state, and the tenant_context_switch "
           "permission (now tenant_assume) have changed.",
}


def major_version_upgrade_check(weka_version, target_version):
    """Warn about known behavioral changes and the CLI change when the upgrade crosses a major version."""
    source = _parse_sw_version(weka_version)
    target = _parse_sw_version(target_version)
    if source is None or target is None:
        return

    INFO("CHECKING FOR KNOWN BEHAVIORAL CHANGES", check_id="known-behavioral-changes")
    crosses_major = target.major > source.major
    to_5_1 = (target.major, target.minor) == (5, 1) and source < V("5.1")
    if crosses_major:
        WARN(
            f"Major version upgrade {source.major}.x -> {target.major}.x: check the release notes for "
            f"known behavioral changes before upgrading"
        )
    if source.major < 6 <= target.major:
        WARN(
            "WEKA 6 is the first version where the default CLI changes from the traditional `weka` CLI "
            "to the new CLI, with new API calls and other changes"
        )
    changes = [
        (version, change)
        for version, change in BREAKING_CHANGES.items()
        if source < V(version) <= target
    ]
    for version, change in changes:
        WARN(f"Known behavioral changes in {version}: {change}")
    if target.major >= 6 and (crosses_major or changes):
        ECHO(f"Known behavioral changes: {BREAKING_CHANGES_URL}")
    elif to_5_1:
        ECHO(f"WEKA CLI overview: {CLI_OVERVIEW_URL}")
    elif not crosses_major:
        GOOD("Upgrade does not cross a major version")


def check_open_upgrade_phase(weka_info):
    INFO("CHECKING FOR AN UNFINISHED UPGRADE", check_id="unfinished-upgrade")
    upgrade_info = weka_info.get("upgrade_info")
    if not isinstance(upgrade_info, dict):
        GOOD("This release does not report upgrade phases; skipped")
        return
    phase = upgrade_info.get("upgrade_phase")
    if not phase:
        GOOD("No upgrade phase is open")
        return
    BAD(
        f"An earlier upgrade is still open in its {phase} phase "
        f"({upgrade_info.get('upgraded_containers')}/{upgrade_info.get('total_containers')} containers upgraded). "
        "Finish or abort it before starting a new upgrade."
    )


# Overrides that P1 upgrade incidents traced to being left set (WEKAPP-695636, WEKAPP-360074).
HARMFUL_OVERRIDES = {
    "dont_change_quorum": "stops the leader from changing quorum while containers restart",
    "bucket_rebalancer_disabled": "disables the bucket rebalancer",
    "bucket_rebalancer_disabled_single_bucket": "disables the bucket rebalancer for a bucket",
    "config.service.dump_config_root.interval": "its units differ between releases; the value may mean something else on the target",
}


def _override_off(value):
    return str(value).strip().lower() in ("false", "0", "no", "off")


def harmful_overrides(overrides):
    """(key, reason) for each enabled override that should not be left set during an upgrade."""
    found = []
    for override in overrides:
        if override.get("enabled") is False:
            continue
        key = override.get("key")
        if key in HARMFUL_OVERRIDES:
            found.append((key, HARMFUL_OVERRIDES[key]))
        elif key == "bucket_rebalancer_enabled" and _override_off(override.get("value")):
            found.append((key, "disables the bucket rebalancer"))
    return found


def aborting_tasks(cluster_tasks):
    # A DATA_REDUCTION task stuck in ABORTING blocked the dataserv prepare in WEKAPP-686232.
    return [task for task in cluster_tasks if "ABORTING" in str(task.get("state", "")).upper()]


# raid.d SSD_EXHAUSTION_THRESHOLD: a bucket at 98% stops taking writes.
BUCKET_FILL_LIMIT_PERCENT = 98


def _bucket_fill_percent(bucket):
    fill = bucket.get("fill_level_percent")
    if fill is not None:
        return float(fill)
    raid = (bucket.get("fields") or {}).get("raid") or {}
    writable_chunks = raid.get("writableChunks")
    used = raid.get("usedWritableBlocks")
    if not writable_chunks or used is None:
        return None
    return 100.0 * used / (writable_chunks << 15)


def full_buckets(buckets):
    """(full, unmeasured): (bucket id, fill percent) at or above the fill limit, and the ids whose fill could not be read."""
    rows = buckets.items() if isinstance(buckets, dict) else (
        (_jget(b, "bucket_id", "id"), b) for b in buckets
    )
    found, unmeasured = [], []
    for bucket_id, bucket in rows:
        fill = _bucket_fill_percent(bucket)
        if fill is None:
            unmeasured.append(bucket_id)
        elif fill >= BUCKET_FILL_LIMIT_PERCENT:
            found.append((bucket_id, round(fill, 1)))
    return found, unmeasured


def check_bucket_fill():
    INFO("CHECKING BUCKET FILL LEVEL", check_id="bucket-fill")
    try:
        buckets = json.loads(
            subprocess.check_output(["weka", "cluster", "bucket", "-J"], stderr=subprocess.STDOUT)
        )
    except (subprocess.CalledProcessError, ValueError) as e:
        WARN(f"Unable to read bucket fill levels ({e}); check `weka cluster bucket` manually")
        return
    full, unmeasured = full_buckets(buckets)
    if unmeasured:
        WARN(
            f"Could not read the fill level of {len(unmeasured)} bucket(s); check `weka cluster bucket` manually "
            f"for any at or above {BUCKET_FILL_LIMIT_PERCENT}%"
        )
    if not full:
        if not unmeasured:
            GOOD(f"All buckets are below {BUCKET_FILL_LIMIT_PERCENT}% full")
        return
    BAD(
        f"Buckets at or above {BUCKET_FILL_LIMIT_PERCENT}% full stop taking writes, and the upgrade "
        "moves data between them. Free space or add capacity first (WEKAPP-693102)\n"
    )
    printlist([v for row in full for v in (row[0], f"{row[1]}%")], 2)


def weka_cluster_checks(target_version):
    INFO("VERIFYING WEKA AGENT STATUS", check_id="agent-status")
    weka_agent_service = subprocess.call(
        ["sudo", "service", "weka-agent", "status"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )

    if weka_agent_service != 0:
        weka_agent_service = subprocess.call(
            ["sudo", "systemctl", "status", "weka-agent"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )

    if weka_agent_service != 0:
        BAD("WEKA is NOT installed on host or the container is down, cannot continue")
        sys.exit(1)
    else:
        GOOD("WEKA agent service is running")

    INFO("VERIFYING WEKA LOCAL CONTAINER STATUS", check_id="local-container-status")
    running_container = []
    con_status = None
    last_error = None
    for attempt in range(2):
        try:
            raw = subprocess.check_output(
                ["weka", "local", "status", "-J"], stderr=subprocess.STDOUT
            )
            raw = raw.decode("utf-8").strip()
            if not raw:
                raise ValueError("Empty output from 'weka local status -J'")
            con_status = json.loads(raw)
            break
        except (subprocess.CalledProcessError, ValueError, json.JSONDecodeError) as e:
            last_error = e
            if attempt == 0:
                time.sleep(2)

    if con_status is None:
        WARN(
            f"Unable to verify WEKA local container status after retry ({last_error});"
        )
    else:
        for container in con_status:
            if con_status[container].get("type") == "weka" and con_status[container].get(
                "isRunning"
            ):
                GOOD("WEKA local container is running")
                running_container += [container]
                break
        else:
            BAD("WEKA local container is NOT running, cannot continue")
            sys.exit(1)

    INFO("WEKA USER LOGIN TEST", check_id="user-login")
    p = run(["weka", "status"], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    if p.returncode != 0:
        BAD("Please log in using weka user login first, cannot continue")
        sys.exit(1)
    else:
        GOOD("WEKA user login successful")

    def clean_version_string(version_string):
        """Remove non-numeric suffixes from version string to use with python3.10"""
        return version_string.split("-")[0]

    INFO("WEKA IDENTIFIED", check_id="weka-identified")
    weka_info = json.loads(subprocess.check_output(["weka", "status", "-J"]))
    cluster_name = weka_info["name"]
    weka_status = weka_info["status"]
    uuid = weka_info["guid"]
    weka_versions = weka_info["release"]
    usable_capacity = weka_info["capacity"]["total_bytes"]
    weka_buckets = weka_info["buckets"]["total"]
    # 4.x/5.x report net.link_layer; 6.x moved it to the top level
    link_type = (weka_info.get("net") or {}).get("link_layer") or weka_info.get("link_layer")

    GOOD(f"CLUSTER:{cluster_name} STATUS:{weka_status} VERSION:{weka_versions} UUID:{uuid}\n")

    if any(c.isalpha() for c in weka_versions) and not weka_versions.endswith("-hcfs"):
        INFO("CHECKING WEKA HOTFIX VERSION", check_id="hotfix-version")
        WARN(f"The cluster may be running a specialized hotfix version of WEKA {weka_versions}; confirm that required hotfixes are included in upgrade target version.")

    weka_version = clean_version_string(weka_versions)
    global source_version
    source_version = weka_version

    INFO("VALIDATING SOURCE AND TARGET VERSIONS", check_id="source-target-versions")
    if V(weka_version) < V("4.2.0"):
        BAD(f"This version of the WEKA upgrade checker will not work with clusters running releases older than 4.2.0.\n" \
             "Please contact the WEKA Customer Success Team for assistance.")
        sys.exit(1)

    if V(target_version) <= V(weka_version):
        BAD(f"Target version {target_version} should be higher than cluster version {weka_version}, cannot continue")
        sys.exit(1)

    major_version_upgrade_check(weka_version, target_version)

    class Machine:
        def __init__(self, machine_json):
            self.name = str(machine_json["name"])
            self.ip = str(_jget(machine_json, "primary_ip_address", "primary_ip"))
            self.port = str(machine_json["primary_port"])
            self.roles = str(machine_json["roles"])
            self.is_up = machine_json["status"]
            self.uid = str(machine_json["uid"])
            # A machine aggregates all of its containers, so this is a list and
            # mid-upgrade it can hold more than one release.
            self.versions = list(machine_json["versions"])

    INFO("CHECKING FOR WEKA ALERTS", check_id="alerts")
    try:
        # Capture output and decode safely
        weka_alerts_json_string = (
            subprocess.check_output(
                # --no-header is meaningless with -J and 6.x rejects the combination
                ["weka", "alerts", "-J"], stderr=subprocess.STDOUT
            )
            .decode("utf-8", errors="replace")
            .strip()
        )

        weka_alerts_data = json.loads(weka_alerts_json_string)
        alerts = []
        alerted = False


        if not weka_alerts_data:
            GOOD("No WEKA alerts present")
        else:
            WARN(f"{len(weka_alerts_data)} WEKA alerts present:")

            for alert in weka_alerts_data:
                alerts += [
                    alert['type'],
                    alert['title'],
                    alert.get('severity', 'N/A'),
                    alert['count'],
                ]
                # Only perform DataIntegrity checks for target_version >= 5.0
                if V(target_version) >= V("5.0") and alert.get("type") == "DataIntegrity" and not alerted:
                    BAD(
                        f"DataIntegrity alert present: "
                        f"{alert['title']} - {alert['description']} - "
                        f"Do not attempt upgrade until DataIntegrity alerts are resolved!"
                        )
                    alerted = True

            printlist(alerts, 4)

    except subprocess.CalledProcessError as e:
        error_output = e.output.decode("utf-8", errors="replace")
        logging.error(f"Error checking WEKA alerts: {error_output}")
        WARN(f"WEKA alerts check failed with exit code {e.returncode}")

    except json.JSONDecodeError as e:
        logging.error(f"Failed to parse JSON: {e}")
        logging.debug(f"Raw output: {weka_alerts_json_string[:500]}")  # Show first 500 chars
        WARN("Failed to decode WEKA alerts JSON")


    INFO("VERIFYING CUSTOM SSL_CERT_FILE", check_id="custom-ssl-cert-file")
    try:
        file_path = os.path.abspath(f"/opt/weka/dist/release/{weka_versions}.spec")
        with open(file_path, "r") as file:
            content = file.read()
            if "SSL_CERT_FILE" in content:
                BAD(f"SSL_CERT_FILE defined in {weka_versions}.spec. Please contact WEKA Customer Success before upgrading")
            else:
                GOOD("SSL_CERT_FILE not defined")
    except FileNotFoundError:
        BAD("Unable to determine if SSL_CERT_FILE is defined.")

    INFO("VALIDATING SSL CERT KEY SIZE", check_id="ssl-cert-key-size")
    if V(weka_version) >= V("4.2.7"):
        cert = os.path.abspath("/opt/weka/data/drives0/tls/certificate.pem")
        if not os.path.exists(cert):
            WARN(f"Certificate file does not exist: {cert}")
        else:
            try:
                # Run openssl command to get certificate details
                result = subprocess.run(
                    ["openssl", "x509", "-in", cert, "-noout", "-text"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                # We only care if rsaEncryption is in use
                match_algorithm = re.search(
                    r"Public Key Algorithm: rsaEncryption", result.stdout
                )
                match = re.search(r"Public-Key: \((\d+) bit\)", result.stdout)
                if match_algorithm:
                    if match:
                        key_size = int(match.group(1))
                        if key_size < 2048:
                            BAD(f"TLS cert key size is smaller than 2048 bits: current size {key_size} bits")
                        else:
                            GOOD(f"TLS cert key size is 2048 bits or larger: current size {key_size} bits")
                    else:
                        WARN("Could not find key size in the certificate.")
                else:
                    GOOD(f"TLS cert using non-RSA algorithm")
            except subprocess.CalledProcessError:
                WARN("Failed to read the certificate. Ensure the file path is correct and openssl is installed.")

    INFO("CHECKING REBUILD STATUS", check_id="rebuild")
    rebuild_status = json.loads(
        subprocess.check_output(["weka", "status", "rebuild", "-J"])
    )
    rebuild_pct = _jget(rebuild_status, "progressPercent", "progress_percent")
    if rebuild_pct == 0:
        GOOD("No rebuild in progress")
    else:
        # The NDU refuses to start during a rebuild (verifyNoRebuild).
        BAD(f'Rebuild in progress - {rebuild_pct} complete',
            remediation="Wait for the rebuild to finish, then re-run the checker")


    INFO("VERIFYING WEKA BACKEND MACHINES", check_id="backend-machines")
    weka_bk_servers = [
        Machine(machine_json)
        for machine_json in json.loads(
            subprocess.check_output(
                ["weka", "cluster", "servers", "list", "--role", "backend", "-J"] # 4.1+
            )
        )
    ]
    backend_hosts = [
        Host(host_json)
        for host_json in json.loads(
            subprocess.check_output(["weka", "cluster", "container", "-b", "-J"])
        )
    ]
    _seen_bk = set()
    ssh_bk_hosts = []
    for w_bk_server in weka_bk_servers:
        if w_bk_server.is_up != "DOWN" and w_bk_server.name not in _seen_bk:
            _seen_bk.add(w_bk_server.name)
            ssh_bk_hosts.append({"name": w_bk_server.name, "ip": w_bk_server.ip})
    down_bk_servers = []
    for w_bk_server in weka_bk_servers:
        if w_bk_server.is_up != "UP":
            down_bk_servers += [w_bk_server.name, w_bk_server.ip, w_bk_server.is_up]

    if not down_bk_servers:
        GOOD("No failed hosts detected")
    else:
        WARN2(f"Unhealthy backend hosts detected\n")
        printlist(down_bk_servers, 3)


    INFO("VERIFYING WEKA CLIENT MACHINES", check_id="client-machines")
    weka_cl_servers = [
        Machine(machine_json)
        for machine_json in json.loads(
            subprocess.check_output(
                ["weka", "cluster", "servers", "list", "--role", "client", "-J"] # 4.1+
            )
        )
    ]
    client_hosts = [
        Host(host_json)
        for host_json in json.loads(
            subprocess.check_output(["weka", "cluster", "container", "-c", "-J"])
        )
    ]
    _seen_cl = set()
    ssh_cl_hosts = []
    for w_cl_server in weka_cl_servers:
        if w_cl_server.is_up == "UP" and w_cl_server.name not in _seen_cl:
            _seen_cl.add(w_cl_server.name)
            ssh_cl_hosts.append({"name": w_cl_server.name, "ip": w_cl_server.ip})
    down_cl_servers = []
    for w_cl_server in weka_cl_servers:
        if w_cl_server.is_up != "UP":
            down_cl_servers += [w_cl_server.name, w_cl_server.ip, w_cl_server.is_up]

    if not down_cl_servers:
        GOOD("No failed hosts detected")
    else:
        WARN2(f"Unhealthy client hosts detected\n")
        printlist(down_cl_servers, 3)

    INFO("Validating all containers are on the same version", check_id="containers-same-version")
    container_versions = [host.sw_release_string for host in backend_hosts] # 4.0+

    unique_versions = set(container_versions)

    if len(unique_versions) == 1:
        GOOD(f"All containers are on the same version: {unique_versions.pop()}")
    else:
        BAD(
            f"Multiple container versions detected: {', '.join(unique_versions)}. Upgrade is not possible until all container versions match."
        )

    check_open_upgrade_phase(weka_info)

    INFO("Validating compute processes avg CPU utilization", check_id="compute-cpu-utilization")
    spinner = Spinner("  Processing Data   ", color=colors.OKCYAN)
    spinner.start()
    try:
        compute_process_ids = json.loads(
            subprocess.check_output(
                ["weka", "cluster", "process", "-b", "-F", "role=COMPUTE", "-J"] # 4.0+
            )
        )
        node_ids = [_jget(item, "node_id", "process") for item in compute_process_ids]
        just_node_ids = ",".join(
            [
                str(node_id).replace("NodeId<", "").replace(">", "")
                for node_id in node_ids
            ]
        )

        stats_cmd = [
            "weka",
            "stats",
            "--stat",
            "CPU_UTILIZATION",
            "--interval",
            "21600",
            "--resolution-secs",
            "21600",
            "--no-header",
            "-o",
            "value",
        ]
        try:
            percentage_str = subprocess.check_output(
                stats_cmd + ["--process-ids", just_node_ids], stderr=subprocess.DEVNULL
            )
        except subprocess.CalledProcessError:
            # 6.x rejects --process-ids here ("Invalid params"); --role compute
            # selects the same processes there (it returns nothing on 4.x).
            percentage_str = subprocess.check_output(
                stats_cmd + ["--role", "compute"], stderr=subprocess.STDOUT
            )
        percentage_str = percentage_str.decode("utf-8").strip()
        percentage = float(percentage_str.replace("%", ""))
        if percentage >= 60:
            WARN(f"Compute processes CPU utilization too high at {percentage}%, upgrade may cause performance impact")
        else:
            GOOD("Compute processes CPU utilization OK")
    except subprocess.CalledProcessError as e:
        WARN(f"Error executing command: {e.output.decode('utf-8').strip()}")
    except ValueError as ve:
        WARN(f"Error parsing CPU utilization value: {ve}")
    except Exception as ex:
        WARN(f"Unexpected error: {str(ex)}")

    spinner.stop()


    INFO("Validating client target version", check_id="client-target-version")
    client_target_verion = (
        subprocess.check_output(
            ["weka", "cluster", "client-target-version", "show"] # 4.2+
        )
        .decode()
        .strip()
    )

    if client_target_verion != "":
        WARN(
            f"WEKA clients will remain on version: {client_target_verion} after upgrading, due to client-target-version being set"
        )
    else:
        GOOD("Client target version is empty")

    pre_1eib = (
        (V(weka_version) < V("4.2.16")) or
        (V("4.3.0") <= V(weka_version) < V("4.4.6"))
    )

    post_1eib = (
        V(target_version) >= V("4.2.16") or
        V(target_version) >= V("4.4.6")
    )

    if pre_1eib and post_1eib:
        INFO("Validating whether overrides are needed for upgrade", check_id="overrides-needed-for-upgrade")
        WARN("Before upgrading drives and compute containers, run: weka debug override add --key rpc.exception.version --value 1 --force. Remove the override once the upgrade has completed.")

    INFO("Validating memory to SSD capacity ratio for upgrade", check_id="memory-to-ssd-ratio")
    total_compute_memory = sum(
        host.memory
        for host in backend_hosts
        if "compute" in host.container and host.is_up
    )
    if total_compute_memory == 0:
        WARN("No compute containers found or all are down — skipping memory to SSD ratio validation")
    else:
        ratio = usable_capacity / total_compute_memory
        if ratio > 2000:
            WARN(f"The current ratio of {ratio} is below the recommended value and may cause performance issues during upgrade. It is recommended to increase compute RAM.")
        else:
            GOOD("Memory to SSD ratio validation ok")

    INFO("CHECKING CLIENT COMPATIBLE VERSIONS", check_id="client-compatible-versions")
    target_v = _parse_sw_version(target_version)
    min_client = _min_client_version(target_version)
    min_client_v = _parse_sw_version(min_client)
    client_versions = [(srv, ver) for srv in weka_cl_servers for ver in srv.versions]
    if not client_versions:
        GOOD("No clients attached to the cluster")
    else:
        cl_too_old = []
        cl_too_new = []
        cl_unknown = []
        for srv, ver in client_versions:
            client_v = _parse_sw_version(ver)
            if client_v is None or target_v is None:
                cl_unknown += [srv.name, srv.ip, str(ver)]
            elif client_v > target_v:
                cl_too_new += [srv.name, srv.ip, str(ver)]
            elif min_client_v is not None and client_v < min_client_v:
                cl_too_old += [srv.name, srv.ip, str(ver)]

        if cl_too_old:
            BAD(
                f"The following clients are older than the minimum client version {min_client} supported by target "
                f"version {target_version}. They will be rejected from the cluster once the backends are upgraded, "
                f"and must be upgraded first\n"
            )
            printlist(cl_too_old, 3)
        if cl_too_new:
            BAD(
                f"The following clients are newer than target version {target_version}. A client may not run a higher "
                f"version than the backends and will be rejected on rejoin\n"
            )
            printlist(cl_too_new, 3)
        if cl_unknown:
            WARN(f"Unable to parse the version of the following clients; verify compatibility manually\n")
            printlist(cl_unknown, 3)
        if not (cl_too_old or cl_too_new or cl_unknown):
            if min_client_v is None:
                WARN(
                    f"upgrade_path.json has no min_client_version for target {target_version}; only checked that no "
                    f"client is newer than the target"
                )
            else:
                GOOD(f"All client versions are within {min_client} - {target_version}")

    INFO("VERIFYING WEKA PROCESS STATUS", check_id="process-status")
    weka_nodes = json.loads(subprocess.check_output(["weka", "cluster", "nodes", "-J"]))
    down_node = []
    for node in weka_nodes:
        if node["status"] != "UP":
            down_node += [
                _jget(node, "node_id", "process"),
                node["hostname"],
                node["status"],
                node["mode"],
                node["roles"],
            ]

    if not down_node:
        GOOD("No failed hosts detected")
    else:
        WARN2(f"Failed WEKA processes detected\n")
        printlist(down_node, 5)

    obj_store_enabled = json.loads(
        subprocess.check_output(["weka", "fs", "tier", "s3", "-J"])
    )

    # need to check element names
    INFO("VERIFYING WEKA FS SNAPSHOTS UPLOAD STATUS", check_id="snapshot-upload-status")
    weka_snapshot = json.loads(
        subprocess.check_output(["weka", "fs", "snapshot", "-J"])
    )
    snap_upload = []
    for snapshot in weka_snapshot:
        # 4.x: remoteStowInfo.{stowStatus,stowProgress}; 6.x: remote_stow.{status,progress}
        stow = _jget(snapshot, "remoteStowInfo", "remote_stow", default={}) or {}
        stow_status = _jget(stow, "stowStatus", "status")
        if stow_status == "UPLOADING":
            snap_upload += [
                _jget(snapshot, "snap_id", "id"),
                _jget(snapshot, "filesystem", "fs_name"),
                snapshot["name"],
                stow_status,
                _jget(stow, "stowProgress", "progress"),
            ]

    if not snap_upload:
        GOOD("WEKA snapshot upload status OK")
    else:
        WARN(f"The following snapshots are uploading\n")
        printlist(snap_upload, 5)

    if V("4.2.12") <= V(target_version) <= V("4.4"):
        INFO("VERIFYING SNAPSHOT BUCKET COUNT", check_id="snapshot-bucket-count")
        snap_layers = json.loads(
            subprocess.check_output(
                [
                    "weka",
                    "debug",
                    "config",
                    "show",
                    "snapLayers[*].stowInfo.LOCAL.bucketsNum",
                    "-J",
                ]
            )
        )
        unique_snap_layers = list(set(snap_layers))
        snap_result = any(x != weka_buckets and x != 0 for x in unique_snap_layers)
        if snap_result:
            BAD(
                "Please contact WEKA Customer Success prior to upgrade, REF# WEKAPP-427366"
            )
        else:
            GOOD("Snapshot bucket count complete")

    backend_ips = [*{bkhost.ip for bkhost in backend_hosts}]

    INFO("CHECKING FOR SMALL WEKA FILE SYSTEMS", check_id="small-filesystems")
    wekafs = json.loads(subprocess.check_output(["weka", "fs", "-J"]))
    small_wekafs = []
    for fs in wekafs:
        if fs["available_total"] < 1073741824:
            small_wekafs += [
                _jget(fs, "fs_id", "id"),
                fs["group_name"],
                fs["name"],
                fs["status"],
                fs["available_total"],
            ]

    if not small_wekafs:
        GOOD("No small WEKA file system found")
    else:
        WARN2(f"Found small file systems\n")
        printlist(small_wekafs, 5)

    INFO("VERIFYING WEKA CLUSTER DRIVE STATUS", check_id="drive-status")
    weka_drives = json.loads(
        subprocess.check_output(["weka", "cluster", "drive", "-J"])
    )
    bad_drive = []
    for drive in weka_drives:
        if drive["status"] != "ACTIVE":
            bad_drive += [
                _jget(drive, "disk_id", "id"),
                _jget(drive, "node_id", "process"),
                drive["status"],
                drive["firmware"],
                drive["hostname"],
            ]

    if not bad_drive:
        GOOD(f"All drives are in OK status")
    else:
        WARN2(f"The following drives are not active\n")
        printlist(bad_drive, 5)

    INFO("CHECKING FOR ACTIVE UNWRITABLE DRIVES", check_id="active-unwritable-drives")
    active_unwritable_drives = []
    for drive in weka_drives:
        if drive["status"] == "ACTIVE" and drive["writable"] == "Unwritable":
            active_unwritable_drives += [
                _jget(drive, "disk_id", "id"),
                _jget(drive, "node_id", "process"),
                drive["status"],
                drive["hostname"],
                drive["writable"]
            ]

    if not active_unwritable_drives:
        GOOD(f"All drives are active and writable")
    else:
        # The NDU refuses to start with an unwritable drive (verifyAllDisksWritable).
        BAD(f"The following drives are active but not writable\n",
            remediation="Make every active drive writable (or deactivate it) before the upgrade")
        printlist(active_unwritable_drives, 5)

    check_bucket_fill()

    if V("4.0") <= V(weka_version) < V("4.2.1"):
        INFO("VERIFYING DRIVES CONFIGURATION", check_id="drives-configuration")
        weka_drives = json.loads(
            subprocess.check_output(["weka", "debug", "config", "show", "disks"])
        )
        fake_drives = []
        for disk_id, drive in weka_drives.items():
            target_state = drive["_targetState"]["state"]
            committed_state = drive["_committedState"]["state"]
            lastPhaseoutGeneration = drive["lastPhaseOutGeneration"]
            lastPhaseOutSizeB = drive["lastPhaseOutSizeB"]
            sizeB = drive["sizeB"]
            if (
                target_state == "INACTIVE"
                and lastPhaseoutGeneration == "ConfigGeneration<1>"
                and lastPhaseOutSizeB != sizeB
            ):
                fake_drives.append(
                    dict(
                        disk_id=disk_id,
                        committed_state=committed_state,
                        target_state=target_state,
                        lastPhaseOutSizeB=lastPhaseOutSizeB,
                        sizeB=sizeB,
                    )
                )

        if not fake_drives:
            GOOD(f"All drives' configurations are valid")
        else:
            WARN(f"The following drives have an invalid configuration, please contact WEKA Customer Success prior to upgrading to V4.2\n")
            for fake_drive in fake_drives:
                WARN(
                    "{disk_id} {committed_state}=>{target_state} lastPhaseOutSizeB={lastPhaseOutSizeB} sizeB={sizeB}".format(
                        **fake_drive
                    )
                )

    INFO("VERIFYING DUPLICATE BACKEND CONTAINER CORE CPU IDS", check_id="duplicate-backend-core-ids")

    backend_host_names = [*{bkhost.hostname for bkhost in backend_hosts}]

    def check_duplicate_core_ids(containers):
        seen_ids = set()
        for container in containers:
            for core_id in container["cores_ids"]:
                if core_id in seen_ids:
                    return True
                seen_ids.add(core_id)
        return False

    def validate_core_ids(containers):
        has_error = False
        host_id = None

        for container in containers:
            if 4294967295 in container["cores_ids"]:
                if host_id is None:
                    host_id = container["cores_ids"][0]
                elif container["cores_ids"][0] != host_id:
                    WARN(f'Container {container["container"]} core IDs are set to AUTO while other containers set core IDs manually. Containers should have manually assigned core IDs')
                    has_error = True

        return has_error

    combined_data = {}
    container_by_host = []
    for host in backend_host_names:
        for bkhost in backend_hosts:
            if host == bkhost.hostname:
                container_by_host.append(
                    {
                        "hostname": bkhost.hostname,
                        "container": bkhost.container,
                        "cores": bkhost.cores,
                        "cores_ids": bkhost.cores_ids,
                    }
                )

    for item in container_by_host:
        hostname = item["hostname"]
        container_info = {
            "container": item["container"],
            "cores": item["cores"],
            "cores_ids": item["cores_ids"],
        }

        if hostname in combined_data:
            combined_data[hostname].append(container_info)
        else:
            combined_data[hostname] = [container_info]

    for hostname, containers in combined_data.items():
        if check_duplicate_core_ids(containers):
            WARN(f"Duplicate core IDs found in different containers on host {hostname}.")

        if validate_core_ids(containers):
            WARN(f"Core IDs set to AUTO in one container on host {hostname} while other containers have manually assigned core IDs.")

    if not any(
        check_duplicate_core_ids(containers) or validate_core_ids(containers)
        for containers in combined_data.values()
    ):
        GOOD(f"No misconfigured core IDs found.")

    INFO("VERIFYING WEKA TRACES STATUS", check_id="traces-status")
    weka_traces = json.loads(
        subprocess.check_output(["weka", "debug", "traces", "status", "-J"]) # 3.10+
    )
    if weka_traces["enabled"]:
        GOOD(f"WEKA traces are enabled")
    else:
        WARN(
            'WEKA traces are NOT enabled, enable WEKA traces using "weka debug traces start"'
        )

    INFO("CHECKING FOR MANUAL WEKA OVERRIDES", check_id="manual-overrides")
    override_list = []
    manual_overrides = json.loads(
        subprocess.check_output(["weka", "debug", "override", "list", "-J"]) # 3.9+
    )
    if manual_overrides:
        WARN("Manual WEKA overrides found\n")
        for override in manual_overrides:
            if override["key"]=="net.ping.duration" and V(target_version) >= V("5.1.40"):
                BAD("Override net.ping.duration is present. The units for the value will change from milliseconds to seconds in the target version.",
                    check="net-ping-duration", obj=("override", "net.ping.duration"),
                    remediation="Remove the override, or convert its value to seconds, before the upgrade")

            override_list += [
                override["override_id"],
                override["key"],
                override["value"],
                override.get("bucket_id"),  # absent in 6.x
                override["enabled"],
            ]

    else:
        GOOD("No manual WEKA overrides found")

    if override_list:
        printlist(override_list, 5)

    for key, reason in harmful_overrides(manual_overrides):
        WARN(f"Override {key} is set: it {reason}. Remove it before the upgrade unless WEKA Customer Success asked for it",
             check="harmful", obj=("override", key),
             remediation="Remove the override before the upgrade unless WEKA Customer Success asked for it")


    # WEKAPP-578864
    try:
        catalog = json.loads(
            subprocess.check_output(["weka", "debug", "config", "show", "catalogInfo"],
                stderr=subprocess.DEVNULL
            )
        )
        INFO("CHECKING FOR WEKA CATALOG INDEXING ENABLED", check_id="catalog-indexing")
        if catalog.get("indexEnabled", False):
            BAD("Catalog indexing must be disabled before upgrades (weka catalog config update --index-enabled false).")
        else:
            GOOD("Catalog indexing not running.")
    except subprocess.CalledProcessError as e:
        pass


    INFO("CHECKING FOR WEKA CLUSTER TASKS", check_id="cluster-tasks")
    bg_task = []
    cluster_tasks = json.loads(
        subprocess.check_output(["weka", "cluster", "tasks", "-J"]) # 4.0+
    )

    for task in cluster_tasks:
        if task["type"] not in ("FSCK", "RAID_SCANNER"):
            bg_task += [task["type"], task["description"]]

            # WEKAPP-578864
            if task["type"] in ("CATALOG_INGEST", "CATALAOG_INGEST", "CATALOG_METADATA_DELETE", "CATALOG_METADATA_DELETE_ALL"):
                BAD("Catalog tasks are running. These must complete before the upgrade can continue.",
                    check="catalog", obj=("task", _jget(task, "id", "task_id")),
                    remediation="Wait for the catalog tasks to complete, then re-run the checker")

    if not bg_task:
        GOOD("No unexpected WEKA cluster tasks running")
    else:
        WARN("There are active cluster tasks that should be considered before running the upgrade.")
        printlist(bg_task, 2)

    for task in aborting_tasks(cluster_tasks):
        BAD(
            f"{task.get('type')} task {_jget(task, 'id', 'task_id')} is ABORTING. Wait until it has aborted "
            "before the upgrade (WEKAPP-686232)",
            check="aborting",
            obj=("task", _jget(task, "id", "task_id")),
            remediation="Wait until the task has aborted, then re-run the checker",
        )

    INFO("CHECKING FOR WEKA BLACKLISTED NODES", check_id="blacklisted-nodes")
    blacklist = []
    # 4.x: nodes.blacklisted; 6.x: processes.banned
    _bl_src = _jget(weka_info, "nodes", "processes", default={}) or {}
    if _jget(_bl_src, "blacklisted", "banned", default=0) == 0:
        GOOD(f"No WEKA blacklisted nodes found")
    else:
        WARN(f"WEKA blacklisted nodes found\n")
        blacklist_list = json.loads(
            subprocess.check_output(["weka", "debug", "blacklist", "list", "-J"])
        )
        for nodes in blacklist_list:
            blacklist += [
                _jget(nodes, "node_id", "process"),
                nodes.get("hostname"),
                nodes.get("ips"),
                nodes.get("status"),
                _jget(nodes, "network_mode", "effective_network_mode"),
            ]

    if blacklist:
        printlist(blacklist, 5)

    if V(weka_version) < V("4.2.7"):
        INFO("CHECKING WEKA STATS RETENTION", check_id="stats-retention")
        stats_retention = json.loads(
            subprocess.check_output(["weka", "stats", "retention", "status", "-J"])
        )
        if stats_retention["retention_secs"] <= 172800:
            GOOD("WEKA stats retention settings are set correctly")
        else:
            WARN(
                'Set stats retention to 1 day by running "weka stats retention set --days 1". After '
                + 'the upgrade, revert using "weka stats retention set --days '
                + f'{int(stats_retention["retention_secs"] / 86400)}"'
            )

    INFO("VERIFYING HOSTS MACHINE IDENTIFIERS", check_id="machine-identifiers")
    spinner = Spinner("  Retrieving Data  ", color=colors.OKCYAN)
    spinner.start()

    host_machine_identifiers = {}

    for bkhost in backend_hosts:
        hostname = bkhost.hostname
        machine_id = bkhost.machine_id
        host_machine_identifiers[hostname] = machine_id

    for clhost in client_hosts:
        hostname = clhost.hostname
        machine_id = clhost.machine_id
        host_machine_identifiers[hostname] = machine_id

    rev_dict = {}
    for key, value in host_machine_identifiers.items():
        rev_dict.setdefault(value, set()).add(key)

    duplicate_identifiers = set(
        itertools.chain.from_iterable(
            values for key, values in rev_dict.items() if len(values) > 1
        )
    )

    if duplicate_identifiers:
        BAD(f"Duplicate machine identifiers found for hosts:")
        for hostname in duplicate_identifiers:
            BAD(f'{" " * 10}-> {hostname}')
    else:
        GOOD(f"Machine identifiers check complete")

    spinner.stop()

    s3_status = False

    s3_cluster_status = json.loads(
        subprocess.check_output(["weka", "s3", "cluster", "-J"])
    )

    s3_status = s3_cluster_status["active"] # 3.13+

    if s3_status:
        bad_s3_hosts = []
        failed_s3host = []
        INFO("CHECKING WEKA S3 CLUSTER HEALTH", check_id="s3-cluster-health")
        s3_cluster_hosts = json.loads(
            subprocess.check_output(["weka", "s3", "cluster", "status", "-J"])
        )
        if V(weka_version) < V("4.3.5.105"):
            for host, status in s3_cluster_hosts.items():
                if not status:
                    bad_s3_hosts.append(host)
        else:
            for host in s3_cluster_hosts:
                if host["service_status"] != "Ready":
                    bad_s3_hosts.append(_typed_id(_jget(host, "host_id", "container"), "Host"))

        if not bad_s3_hosts:
            GOOD(f"No failed S3 hosts found")
        else:
            WARN2(f"Found S3 cluster hosts in not ready status:\n")
            for s3host in bad_s3_hosts:
                for bkhost in backend_hosts:
                    if s3host == bkhost.typed_id:
                        failed_s3host.append(
                            dict(
                                id=bkhost.typed_id,
                                hostname=bkhost.hostname,
                                ip=bkhost.ip,
                                version=bkhost.sw_version,
                                mode=bkhost.mode,
                            )
                        )

            for host_info in failed_s3host:
                WARN(f'Host: {host_info["id"]} {host_info["hostname"]} {host_info["ip"]} {host_info["version"]} {host_info["mode"]}')

    if s3_status:
        INFO("CHECKING WEKA S3 MOUNT OPTIONS", check_id="s3-mount-options")
        s3_mount_options = json.loads(
            subprocess.check_output(["weka", "s3", "cluster", "-J"])
        )
        mount_options = s3_mount_options["mount_options"]
        if "writecache" in mount_options:
            WARN(f'S3 mount options set incorrectly, update mount options using "weka s3 cluster update --mount-options readcache -f"')
        else:
            GOOD(f"S3 mount options set correctly")


        if V(target_version) >= V("4.4.9"):
            INFO("CHECKING WEKA S3 BUCKET LIFECYCLE RULES COMPLIANCE", check_id="s3-lifecycle-rules")
            try:
                bucket_list_output = subprocess.check_output(
                    ["weka", "s3", "bucket", "list", "-J"], text=True
                )
                buckets = json.loads(bucket_list_output)
            except subprocess.CalledProcessError as e:
                WARN(f"Failed to list S3 buckets for lifecycle-rule check: {e}")
                buckets = []

            global_rule_count = 0
            global_limit_exceeded = False

            for bucket in buckets:
                bucket_name = bucket.get("name")
                try:
                    lifecycle_output = subprocess.check_output(
                        ["weka", "s3", "bucket", "lifecycle-rule", "list", bucket_name, "-J"],
                        text=True,
                        stderr=subprocess.STDOUT
                    )
                    rules = json.loads(lifecycle_output)
                    rule_count = len(rules)
                    global_rule_count += rule_count

                    if rule_count > 10:
                        BAD(f"Bucket '{bucket_name}' exceeds max lifecycle rules: has {rule_count}, max is 10.")
                        continue

                    rule_issue_found = False
                    tag_total = 0
                    for rule in rules:
                        # Check prefix length
                        prefix = rule.get("prefix", "")
                        if len(prefix) > 256:
                            BAD(f"Bucket '{bucket_name}' has a rule with prefix exceeding 256 characters (length: {len(prefix)}).")
                            rule_issue_found = True
                            continue

                        # Validate tags
                        tag_string = rule.get("tags", "")
                        valid_tags = [t for t in tag_string.split(",") if "=" in t and t.strip()]
                        tag_total += len(valid_tags)

                    if tag_total > 6:
                        BAD(f"Bucket '{bucket_name}' has too many total tags: {tag_total}, max is 6.")
                        continue

                    if not rule_issue_found and tag_total <= 6:
                        GOOD(f"Bucket '{bucket_name}' is OK: {rule_count} rule(s), {tag_total} tag(s), all prefixes valid.")

                except subprocess.CalledProcessError as e:
                    output = e.output.decode("utf-8", errors="replace").strip() if isinstance(e.output, bytes) else (e.output or "").strip()
                    if "The lifecycle configuration does not exist" not in output:
                        WARN(f"Error checking bucket '{bucket_name}': {output}")

    ##############
    # NFS CHECKS #
    ##############
    try:
        nfs_server_hosts = json.loads(
            subprocess.check_output(
                ["weka", "nfs", "interface-group", "-J"],
                stderr=subprocess.DEVNULL
            )
        )
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        nfs_server_hosts = []

    good_nfs_hosts = []
    bad_nfs_hosts = []
    failed_nfshosts = []

    if nfs_server_hosts:
        if V(target_version) < V("4.4.3"):
            if len(nfs_server_hosts) != 0:
                INFO("CHECKING WEKA NFS CUSTOM OPTIONS", check_id="nfs-custom-options")
                custom_options = json.loads(
                    subprocess.check_output(["weka", "nfs", "custom-options", "-J"])
                )
                if custom_options["customNfsOptions"]:
                    BAD(f"Custom NFS options specified -- please review with WEKA Customer Success")
                else:
                    GOOD(f"No custom NFS options specified")

        INFO("CHECKING WEKA NFS CONFIG FS", check_id="nfs-config-fs")
        output = subprocess.check_output(
            ["weka", "nfs", "global-config", "show", "-J"], text=True
        )
        config = json.loads(output)

        if config.get("config_fs") is None:
                WARN("NFS global-config missing 'config_fs' entry")
        else:
            GOOD(f"NFS config_fs defined: {config['config_fs']}")

        INFO("CHECKING WEKA NFS SERVER HEALTH", check_id="nfs-server-health")

        if len(nfs_server_hosts) != 0:
            if nfs_server_hosts[0]["status"] == "OK":
                GOOD(f"NFS Server status OK")
            elif nfs_server_hosts[0]["status"] == "Inactive":
                WARN(f'NFS Server {nfs_server_hosts[0]["name"]} is {nfs_server_hosts[0]["status"]}')
            else:
                WARN(f'NFS Server {nfs_server_hosts[0]["name"]} not OK')

            if nfs_server_hosts[0]["status"] != "Inactive":
                INFO("CHECKING WEKA NFS SERVER HOST HEALTH", check_id="nfs-server-host-health")
                all_nfs_hosts = []

                for host in nfs_server_hosts[0]["ports"]:
                    nfs_host_id = _typed_id(_jget(host, "host_id", "container"), "Host")
                    if host["status"] == "OK":
                        all_nfs_hosts.append(nfs_host_id)
                    else:
                        bad_nfs_hosts.append(nfs_host_id)

                for bkhost in backend_hosts:
                    if bkhost.typed_id in all_nfs_hosts:
                        good_nfs_hosts.append(
                            dict(
                                id=bkhost.typed_id,
                                hostname=bkhost.hostname,
                                ip=bkhost.ip,
                                version=bkhost.sw_version,
                                mode=bkhost.mode,
                            )
                        )

                if not bad_nfs_hosts:
                    GOOD("No failed NFS hosts found")
                else:
                    WARN2("Found NFS cluster hosts in bad status:\n")
                    for nfshost in bad_nfs_hosts:
                        for bkhost in backend_hosts:
                            if nfshost == bkhost.typed_id:
                                failed_nfshosts.append(
                                    dict(
                                        id=bkhost.typed_id,
                                        hostname=bkhost.hostname,
                                        ip=bkhost.ip,
                                        version=bkhost.sw_version,
                                        mode=bkhost.mode,
                                    )
                                )

                    for host_info in failed_nfshosts:
                        WARN(
                            f'Host: {host_info["id"]} {host_info["hostname"]} {host_info["ip"]} {host_info["version"]} {host_info["mode"]}'
                        )

    # Added 2025-11-22
    #  There may be CX-4 compatibility issues (see WEKAPP-540128)
    if V(target_version) >= V("5.0"):
        INFO("CHECKING FOR CX-4 NICs", check_id="cx4-nics")

        cx4_found = False
        try:
            net_entries = json.loads(
                subprocess.check_output(
                    ["weka", "cluster", "container", "net", "-J"], text=True
                )
            )
            for entry in net_entries:
                for dev in _jget(entry, "net_devices", "nics") or []:
                    if "connectx-4" in (dev.get("device") or "").lower():
                        cx4_found = True
                        break
                if cx4_found:
                    break
        except Exception as e:
            print(f"Error checking for CX-4 NICs: {e}")

        if cx4_found:
            BAD("CX-4 detected. (The ConnectX-4 Ethernet NICs from NVIDIA Mellanox were officially announced " \
                "as End of Life (EOL) in November 2020). This NIC model is officially deprecated in WEKA 5.x.")
        else:
            GOOD(f"No CX-4 NICs located")

    # Added 2026-02-19
    #  Known issue if taskmon.home.weka.io endpoint is offline (WEKAPP-594061)
    if V("5.1.2") > V(weka_version) >= V("5.0.1"):
        output = subprocess.check_output(
            ["weka", "debug", "traces", "remote-endpoint", "status", "-J"], text=True
        )
        config = json.loads(output)
        if config.get("enabled"):
            INFO("CHECKING IF REMOTE TRACES ARE ENABLED", check_id="remote-traces")
            BAD("Remote traces are enabled. It is recommended that they be disabled by running: " \
                "weka debug traces remote-endpoint disable")


    orgs = json.loads(
        subprocess.check_output(["weka", "org", "-J"])
    )
    multi_org = len(orgs) > 1

    # Added 2026-07-10
    #  Organizations are migrated to tenants when upgrading to 5.1.0 or higher.
    #  On the migrated tenants, mount network-space access enforcement can block
    #  clients from mounting after the clients themselves are upgraded, unless
    #  each tenant either has a network space assigned or has enforcement
    #  disabled. Advise the operator to handle this after the cluster upgrade and
    #  BEFORE upgrading the clients.
    #
    #  This only applies when the upgrade crosses the organization -> tenant
    #  boundary. If the migration has already taken place, do not raise the
    #  warning. The migration (introduced in 5.1.2) adds the
    #  enforce_mount_netspace_access field to every organization/tenant; a
    #  pre-migration cluster's running binary does not emit this field in
    #  `weka org -J`, so its presence is a definitive signal that the migration
    #  has already been applied on this cluster.
    #
    #  Updated 2026-12-01: targets >= 5.1.31 clear enforcement during the
    #  migration on tenants that own no network space (WEKAPP-641112), so only
    #  older targets get the WARN.
    if multi_org and V(target_version) >= V("5.1.0"):
        INFO("CHECKING ORGANIZATION TO TENANT MIGRATION (MOUNT NETSPACE ACCESS)", check_id="org-tenant-migration")
        migration_done = any("enforce_mount_netspace_access" in o for o in orgs)
        if migration_done:
            GOOD(
                "Organizations were already migrated to tenants; no mount network-space "
                "action is required for this upgrade."
            )
        elif V(target_version) >= V("5.1.31"):
            # From 5.1.31 the migration clears enforcement on every non-root
            # tenant that owns no network space (WEKAPP-641112). Tenants that
            # own a network space stay enforced, which is intended.
            GOOD(
                "Organizations are migrated to tenants during this upgrade. Mount network-space "
                "access enforcement is disabled automatically on tenants that own no network "
                "space; tenants that own a network space keep it enabled."
            )
        else:
            WARN(
                "Organizations are migrated to tenants when upgrading to 5.1.0 or higher. On the "
                "migrated tenants, mount network-space access enforcement is enabled, which can "
                "prevent clients from mounting after they are upgraded. After the cluster upgrade "
                "completes and BEFORE upgrading the clients, either assign a network space to each "
                "tenant, or disable enforcement per tenant with: "
                "weka tenant update <tenant name> --enforce-mount-netspace-access false"
            )

    return ClusterCheckResults(
        backend_hosts=backend_hosts,
        ssh_bk_hosts=ssh_bk_hosts,
        client_hosts=client_hosts,
        ssh_cl_hosts=ssh_cl_hosts,
        weka_info=weka_info,
        backend_ips=backend_ips,
        s3_status=s3_status,
        weka_version=weka_version,
        link_type=link_type,
        obj_store_enabled=obj_store_enabled,
        good_nfs_hosts=good_nfs_hosts,
        multi_org=multi_org,
    )
####################################################
# WEKA CLUSTER CHECKS END
####################################################

def ssh_check(host_name, result, ssh_bk_hosts):
    passwordless_ssh = result
    host = next((x for x in ssh_bk_hosts if _host_id(x) == host_name), None)
    if passwordless_ssh != 0:
        BAD(
            f"Passwordless SSH not configured on host: {host_name}"
            f"{_ssh_tried(host)}, excluding from checks"
        )
        ssh_bk_hosts = [x for x in ssh_bk_hosts if _host_id(x) != host_name]
    else:
        GOOD(f"Passwordless SSH configured on host: {host_name}{_ssh_via(host)}")

    return ssh_bk_hosts


def report_ssh_fallbacks(hosts):
    """Flag hosts only reachable by name, so an unusable primary IP is visible."""
    fallbacks = [
        f'{_host_id(h)}: primary IP {h["ip"]} unreachable, used {h["ssh_target"]}'
        for h in hosts
        if isinstance(h, dict)
        and h.get("ssh_target")
        and h.get("ip")
        and h["ssh_target"] != h["ip"]
    ]
    if fallbacks:
        WARN2(
            "SSH to the cluster primary IP failed on these hosts; used their name "
            "instead. Check whether the primary IP is on a network without a "
            "kernel route, or is blocked by an authorized_keys from= restriction\n"
        )
        printlist(fallbacks, 1)


# ---------------------------------------------------------------------------
# OS compatibility helpers (far.weka.io data format)
# ---------------------------------------------------------------------------

if getattr(sys, "frozen", False):
    _SCRIPT_DIR = os.path.dirname(sys.executable)
else:
    _SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SUPPORTED_OS_FILE = os.path.join(_SCRIPT_DIR, "supported_os.json")
_UPGRADE_PATH_FILE = os.path.join(_SCRIPT_DIR, "upgrade_path.json")


def _parse_sw_version(version):
    """packaging Version for a WEKA version string, or None if unparseable."""
    if version is None:
        return None
    try:
        return V(str(version).strip().split("-")[0])
    except (InvalidVersion, TypeError):
        return None


# Provenance of the min_client_version values in upgrade_path.json
# ----------------------------------------------------------------
# They are read out of the wekapp repo, not from anything observable on a running
# cluster: for a given target, the floor is the oldest weka/ver/listing.d VersionDesc
# that carries a reftypes module. Entries below it are bare (moduleName = null), so
# they contribute no config-root ABI signature and such a client cannot rejoin.
#
# To re-derive for a release line, in a wekapp checkout:
#
#     git show origin/trunk/<version>:weka/ver/listing.d \
#         | grep 'VersionDesc(SWVersion' | grep weka.ver.reftypes | head -1
#
# Do NOT grep for Marker.MinSupported instead. It happens to sit on that same entry
# on every trunk checked, but it is not what the join gate reads, so it can drift
# above the real floor and turn this check into false failures.
#
#     4.4.x targets  -> 4.2.0   (origin/trunk/v4.4.10, v4.4.20, v4.4.30)
#     5.0.x targets  -> 4.4.6   (origin/trunk/v5.0.3, v5.0.4)
#     5.1.x targets  -> 4.4.6   (origin/trunk/v5.1.0 .. v5.1.41)
#     6.0 / 6.1      -> 5.0.1   (origin/trunk/v6.0.0, v6.1.0) - no 6.x targets yet,
#                                but note the floor rises, so a 4.4 client that is
#                                fine for a 5.1 target is not fine for a 6.0 one.
#
# 4.2.x and 4.3.x targets carry no value: those trunks are no longer in the repo, so
# the floor is unverified and the check skips it rather than guessing.
def _min_client_version(target_version):
    """
    Oldest client a backend running target_version will let rejoin, or None when
    upgrade_path.json carries no value for that target.

    The leader accepts a joining FRONTEND only if its config-root ABI signature is
    one the target still carries (weka/config/leader/rejoiner.d -> isSupportedConfigRoot
    -> ConfigRoot.OldVersions -> supportedPreviousVersions), so the floor is the oldest
    weka/ver/listing.d entry in the target release that carries a reftypes module. A
    client below it is rejected with UNSUPPORTED_CONFIG once the backends reach the
    target, so it has to be upgraded first.
    """
    try:
        with open(_UPGRADE_PATH_FILE, "r") as f:
            entry = json.load(f).get(str(target_version))
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    return entry.get("min_client_version")


# Default to an empty mapping so a load failure degrades gracefully (the OS
# checks report missing data) instead of leaving the name undefined and raising
# NameError later in _check_os_distro.
supported_os = {}
try:
    with open(SUPPORTED_OS_FILE, "r") as file:
        supported_os = json.load(file)
    if not isinstance(supported_os, dict):
        WARN(f"Error: Invalid format in {SUPPORTED_OS_FILE}. Expected a dictionary.")
        supported_os = {}
except FileNotFoundError:
    WARN(f"Error: {SUPPORTED_OS_FILE} not found.")
except json.JSONDecodeError as exc:
    WARN(f"Error: {SUPPORTED_OS_FILE} contains invalid JSON ({exc}).")

# Maps /etc/os-release ID values to the distro-name prefix used by far.weka.io
_OS_ID_TO_DISTRO_PREFIX = {
    "rhel":       "rhel",
    "rocky":      "rocky",
    "ubuntu":     "ubuntu",
    "centos":     "centos",
    "almalinux":  "alma",
    "ol":         "oracle",
    "sles":       "sles",
    "debian":     "debian",
    "amzn":       "amzn",
}


def _get_api_distro_name(os_id: str, version_id: str):
    """Map an /etc/os-release ID + VERSION_ID to the API distro name (e.g. 'rhel8')."""
    prefix = _OS_ID_TO_DISTRO_PREFIX.get(os_id)
    if prefix is None:
        return None
    major = version_id.split(".")[0]
    return f"{prefix}{major}"


def _normalize_api_distro_version(distro_version: str) -> str:
    """Extract the bare numeric version from a far.weka.io distroVersion string.

    Examples:
        "redhat8.10"  -> "8.10"
        "ubuntu22.04" -> "22.04"
        "rocky9.4"    -> "9.4"
        "oracle8.10"  -> "8.10"
        "amzn2"       -> "2"
        "amzn2023"    -> "2023"
        "suse15sp6"   -> "15.6"   (SLES VERSION_ID is "15.6" for 15 SP6)
    """
    m = re.search(r"(\d+)sp(\d+)$", distro_version, re.IGNORECASE)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    m = re.search(r"(\d+(?:\.\d+)+)$", distro_version)
    if m:
        return m.group(1)
    m = re.search(r"(\d+)$", distro_version)
    return m.group(1) if m else distro_version





def check_os_release(
    host_name, result, weka_version, backend=True
):
    """Check whether the OS on *host_name* is supported for the target *weka_version*.

    The *result* string is the output of the remote command which prepends two
    lines before the os-release content::

        WEKA_KERNEL=<uname -r>
        WEKA_ARCH=<uname -m>
        <rest of /etc/os-release or /etc/centos-release>

    Three-tier result:
        GOOD – distro+version is listed for the target WEKA version
        WARN – distro family is supported but this exact minor version is not listed
        BAD  – distro family is not supported at all for the target WEKA version
    """

    # ------------------------------------------------------------------
    # Strip WEKA_KERNEL / WEKA_ARCH header lines added by the SSH command
    # ------------------------------------------------------------------
    kernel = None
    remaining_lines = []
    for line in result.splitlines():
        if line.startswith("WEKA_KERNEL="):
            kernel = line.split("=", 1)[1].strip()
        elif line.startswith("WEKA_ARCH="):
            pass  # arch no longer used
        else:
            remaining_lines.append(line)
    os_result = "\n".join(remaining_lines)

    # ------------------------------------------------------------------
    # Parse distro identity from the OS-release content
    # ------------------------------------------------------------------
    try:
        if "CentOS" in os_result:
            parts = os_result.split()
            version_id = ".".join(parts[3].split(".")[:2]) if len(parts) > 3 else "Unknown"
            os_id = "centos"
        else:
            info_str = os_result.replace("=", ":")
            dict_info = {}
            for item in (ln for ln in info_str.splitlines() if ln):
                if ":" in item:
                    key, value = item.split(":", 1)
                    dict_info[key.strip()] = value.strip().strip('"')

            os_id = dict_info.get("ID", "unknown")
            version_id = dict_info.get("VERSION_ID", "Unknown")

            if os_id == "ubuntu":
                m = re.search(r"\b\d+(\.\d+){0,2}\b", dict_info.get("VERSION", ""))
                version_id = m.group() if m else "Unknown"
    except Exception as exc:
        BAD(f"Host {host_name} - could not parse OS information: {exc}")
        return

    _check_os_distro(host_name, os_id, version_id, kernel, weka_version, backend=backend)


def _ver_tuple(v: str):
    """Convert a version string like '9.7' or '22.04' to a comparable int tuple."""
    try:
        return tuple(int(x) for x in v.split("."))
    except (ValueError, AttributeError):
        return (0,)


def _max_version(versions):
    """Return the highest version string from an iterable."""
    return max(versions, key=_ver_tuple)


def _is_newer_than_max(version_id: str, supported: set) -> bool:
    """Return True if *version_id* is strictly newer than all versions in *supported*."""
    return _ver_tuple(version_id) > _ver_tuple(_max_version(supported))


def _matched_supported_version(version_id: str, supported: set):
    """Return the entry from *supported* that matches *version_id*.

    Match precedence:
      1. Exact match (e.g. host '22.04.5' against listed '22.04.5').
      2. Prefix match by dropping trailing components (e.g. host '22.04.5'
         against listed '22.04', then against listed '22').
    Returns the matched supported string, or None.
    """
    parts = version_id.split(".")
    for n in range(len(parts), 0, -1):
        candidate = ".".join(parts[:n])
        if candidate in supported:
            return candidate
    return None


def _check_os_distro(host_name, os_id, version_id, kernel, weka_version, backend=True):
    """Two-tier OS check: GOOD if distro+version is listed for the target WEKA version
    (filtered by backend/client role), BAD otherwise.
    The current kernel is printed in parentheses for reference only.
    """
    api_distro = _get_api_distro_name(os_id, version_id)
    if api_distro is None:
        WARN(
            f"Host {host_name}: OS '{os_id}' is not in the known distro mapping; "
            f"cannot perform compatibility check"
        )
        return

    kernel_str = f" (kernel {kernel})" if kernel else ""

    distro_entries = supported_os.get(api_distro)
    if not distro_entries:
        BAD(
            f"Host {host_name}: OS {os_id} {version_id}{kernel_str} — "
            f"no OS compatibility data for WEKA version {weka_version}"
        )
        return

    role_key = "backend" if backend else "client"
    supported = {
        _normalize_api_distro_version(e["distroVersion"])
        for e in distro_entries
        if weka_version in e.get(role_key, [])
    }

    if not supported:
        BAD(
            f"Host {host_name}: OS {os_id} {version_id}{kernel_str} — "
            f"no OS compatibility data for WEKA version {weka_version}"
        )
        return

    if _matched_supported_version(version_id, supported) is not None:
        GOOD(
            f"Host {host_name}: OS {os_id} {version_id}{kernel_str} "
            f"is supported with target WEKA version {weka_version}"
        )
    elif supported and _is_newer_than_max(version_id, supported):
        # Distro family is supported and this version is newer than any listed —
        # likely a new release not yet in the compatibility data.
        global num_warn
        max_ver = _max_version(supported)
        green_part = (f"Host {host_name}: OS {os_id} is a supported distribution "
                      f"for WEKA version {weka_version}")
        yellow_part = (f", but version {version_id}{kernel_str} is newer than the latest "
                       f"listed version ({max_ver}). Verify compatibility before upgrading.")
        print(f"{' ' * 5}⚠️  {colors.OKGREEN}{green_part}{colors.WARNING}{yellow_part}{colors.ENDC}")
        logging.warning(green_part + yellow_part)
        num_warn += 1
        _record("warn", green_part + yellow_part)
    else:
        BAD(
            f"Host {host_name}: OS {os_id} {version_id}{kernel_str} "
            f"is not supported with target WEKA version {weka_version}"
        )



def weka_agent_unit_type(host_name, result):
    result_lines = result.splitlines()
    SRV = None

    for line in result_lines:
        if line.startswith("SRV="):
            SRV = line.split("=", 1)[1]
            break

    if SRV == "init.d":
        GOOD(f"Host {host_name}: weka-agent.service running as init.d service")
    elif SRV == "systemd":
        BAD(
            f"Host {host_name} weka-agent.service running as systemd service, please contact WEKA Customer Success prior to upgrade"
        )
    else:
        WARN(f"Host {host_name}: Unable to determine weka-agent service type")


def get_rpc_max_connections():
    try:
        output = subprocess.check_output(
            ["weka", "nfs", "custom-options", "-J"], text=True
        )
        data = json.loads(output)
        # 6.x returns a one-element list of {client_options, export_options, global_options}
        if isinstance(data, list):
            data = data[0] if data else None
        # If JSON is null, empty, or not a dict → return default
        if not isinstance(data, dict):
            return 1024

        nfs_options = _jget(data, "customNfsOptions", "global_options", default="")

        if nfs_options:
            match = re.search(r"RPC_Max_Connections\s*=\s*(\d+)", nfs_options)
            return int(match.group(1)) if match else 1024

        return 1024  # No customNfsOptions key → return default

    except Exception as e:
        WARN(f"Error getting RPC_Max_Connections: {e}")
        return 1024

def evaluate_nfs_failover_risk(connection_counts, rpc_max_connections, good_nfs_hosts):
    if len(good_nfs_hosts) == 1:
        host = good_nfs_hosts[0]
        WARN(
            f"Only one NFS host ({host.get('hostname', host.get('ip', 'unknown'))}) is configured — NFS client connections will be interrupted during an upgrade or failure due to lack of redundancy."
        )
        return

    for host, count in per_host(connection_counts.items()):
        GOOD(f"  {host}: {count} NFS connections")

    total_connections = sum(connection_counts.values())
    num_hosts = len(connection_counts)

    for host_to_fail in connection_counts:
        surviving_hosts = num_hosts - 1
        if surviving_hosts == 0:
            WARN("Only one host available, cannot survive any failure.")
            continue

        load_without_host = total_connections - connection_counts[host_to_fail]
        load_per_surviving_host = load_without_host / surviving_hosts

        if load_per_surviving_host > rpc_max_connections:
            WARN(
                f"If {host_to_fail} goes down, surviving hosts will exceed RPC_Max_Connections! "
                f"({load_per_surviving_host:.2f} > {rpc_max_connections})"
            )

def weka_agent_check(host_name, result):
    weka_agent_status = result
    if weka_agent_status == "not running":
        BAD(f"WEKA Agent Service is NOT running on host: {host_name}")
    else:
        GOOD(f"WEKA Agent Service is running on host: {host_name}")


def time_check(host_name, result):
    current_time = result
    local_lime = int(time.time())
    if abs(int(current_time) - local_lime) > 60:
        BAD(f"Time difference greater than 60s on host: {host_name}")
    else:
        GOOD(f"Time check passed on host: {host_name}")


def mtu_mismatch_check(results):
    # All backend dataplane NICs should share one MTU; a mismatch can cause
    # cluster communication problems. Each host's `result` holds one
    # "<container>:<nic>:<mtu>" line per dataplane NIC read from sysfs. Only the
    # SET of distinct MTU values matters for the verdict.
    nics_by_mtu = {}

    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine dataplane NIC MTUs on Host: {host_name}")
            continue
        for line in str(result).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                # A NIC's PCI address contains colons
                container, rest = line.split(":", 1)
                nic, mtu = rest.rsplit(":", 1)
                mtu = int(mtu)
            except ValueError:
                WARN(f"Could not parse MTU data for host: {host_name}")
                continue
            nics_by_mtu.setdefault(mtu, []).append(f"{host_name} {container} {nic}")

    if not nics_by_mtu:
        WARN(
            "Unable to determine dataplane NIC MTUs on any backend. The dataplane NICs "
            "may be bound to a userspace driver (e.g. DPDK igb_uio/vfio) that exposes no "
            "kernel MTU; MTU uniformity could not be verified."
        )
    elif len(nics_by_mtu) == 1:
        GOOD(f"All backend dataplane NICs use MTU {next(iter(nics_by_mtu))}")
    else:
        BAD(
            "Mismatched MTUs found on backend dataplane NICs. This can lead to cluster "
            "communication problems; set all dataplane NICs to the same MTU:"
        )
        for mtu, nics in sorted(nics_by_mtu.items()):
            WARN(f"MTU {mtu}: {', '.join(nics)}")


def client_mount_check(host_name, result):
    if int(result) > 0:
        BAD(f"Found wekafs mounted on /weka for host: {host_name}")
    else:
        GOOD(f"No wekafs mounted on /weka for host: {host_name}")


def free_space_check_data(results):
    # Mirror the product's per-container upgrade preflight (agent
    # ensure_available_space): a host passes only if EVERY container data
    # directory has at least 1.5x its own size available on its partition.
    # Evaluated per container, never summed across containers -- the product does
    # the same, so containers sharing a partition can each pass here while their
    # combined need exceeds the free space. Each host's result holds one
    # "<container>:<avail_mb>:<used_mb>" line per running container.
    containers_by_host = {}

    for host_name, result in per_host(results):
        if result is None:
            continue
        for line in str(result).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                name, avail_mb, used_mb = line.split(":")
                avail_mb, used_mb = int(avail_mb), int(used_mb)
            except ValueError:
                WARN(f"Could not parse space data for host: {host_name}")
                continue
            containers_by_host.setdefault(host_name, []).append((name, avail_mb, used_mb))

    for host_name, containers in per_host(containers_by_host.items()):
        if not containers:
            WARN(f"Insufficient data for host: {host_name}")
            continue

        shortfalls = []
        for name, avail_mb, used_mb in containers:
            free_capacity_needed = used_mb * 1.5
            if free_capacity_needed > avail_mb:
                shortfalls.append(
                    f"container '{name}': free up ~{(free_capacity_needed - avail_mb) / 1024:.3f}G"
                )

        if shortfalls:
            # A heuristic: the NDU checks free space with the agent's own rule and can pass a host this flags.
            WARN(
                f"Host: {host_name} does not have enough free capacity for upgrade "
                f"(needs 1.5x each container's data dir size free): {'; '.join(shortfalls)}"
            )
        else:
            GOOD(f"Host: {host_name} has adequate free space")


def free_space_check_logs(results):
    for hname, output in results:
        used_str, avail_str = output.split()

        used = int(used_str)
        avail = int(avail_str)

        percent_free = int((avail / (used + avail)) * 100)

        if percent_free < 20:
            WARN(
                f"Host: {hname} /opt/weka/logs partition is only {percent_free}% free. "
                "Consider freeing space."
            )
        else:
            GOOD(f"Host: {hname} has {percent_free}% free — OK.")


def weka_container_status(results, weka_version):
    containers_by_host = {
        host: [
            dict(
                name=containers["name"],
                isRunning=containers["isRunning"],
                isDisabled=containers["isDisabled"],
                type=containers["type"],
            )
            for containers in result
        ]
        for host, result in results
    }
    for host in containers_by_host.items():
        host_name = host[0]
        containers = host[1]
        INFO2(f'{" " * 2}Checking WEKA container status on host {host_name}:')
        for container in containers:
            name = container["name"]
            is_running = container["isRunning"]
            is_disabled = container["isDisabled"]
            container_status = "Running" if is_running else "Stopped"
            disabled = "True" if is_disabled else "False"
            if V(weka_version) >= V("4.1"):
                if (
                    disabled == "True"
                    or container_status == "Stopped"
                    or name == "upgrade"
                ):
                    BAD(f"Container {name}: {container_status} and Disabled={disabled}")
                else:
                    GOOD(
                        f"Container {name}: {container_status} and Disabled={disabled}"
                    )
            else:
                type = container["type"]
                if (
                    type == "weka"
                    and disabled == "False"
                    or container_status == "Running"
                ):
                    GOOD(
                        f"Container {name}: {container_status} and Disabled={disabled}"
                    )
                elif name == "upgrade":
                    BAD(f"Container {name}: {container_status} and Disabled={disabled}")
                elif type != "weka" and disabled == "False":
                    BAD(f"Container {name}: {container_status} and Disabled={disabled}")


def weka_mounts(results):
    new_results = dict(results)
    for item in new_results.items():
        host_name = item[0]
        mounts = item[1].split("\n")
        INFO2(f'{" " * 2} Checking for mounted WEKA filesystems on host {host_name}:')
        if mounts == [""]:
            GOOD(f"No mounted WEKA filesystems found")
        else:
            for mount in mounts:
                WARN(f"Found WEKA filesystems mounted {mount}")


def get_host_name(host_id, backend_hosts):
    return next(
        (bkhost.hostname for bkhost in backend_hosts if host_id == bkhost.typed_id),
        "",
    )


def frontend_check(host_name, result):
    frontend_mounts = result
    if frontend_mounts != "0":
        WARN(
            f"WEKA frontend process in use on host: {host_name}, contact WEKA Customer Success prior to upgrading"
        )
    else:
        GOOD(f"WEKA frontend process OK on host: {host_name}")


def protocol_host(backend_hosts, s3_enabled, weka_version):
    S3 = []
    global weka_s3, weka_nfs, weka_smb
    s3_enabled = json.loads(subprocess.check_output(["weka", "s3", "cluster", "-J"]))
    if s3_enabled:
        weka_s3 = json.loads(
            subprocess.check_output(["weka", "s3", "cluster", "-J"])
        )
        if weka_s3:
            S3 = [_typed_id(h, "Host") for h in (_jget(weka_s3, "s3_hosts", "containers") or [])]

    weka_smb = json.loads(subprocess.check_output(["weka", "smb", "cluster", "-J"]))
    SMB = (
        [_typed_id(h, "Host") for h in (_jget(weka_smb, "sambaHosts", "smb_containers") or [])]
        if weka_smb != [] else []
    )
    NFS = []
    weka_nfs = json.loads(
        subprocess.check_output(["weka", "nfs", "interface-group", "-J"])
    )
    if weka_nfs:
        unique_host_ids = {
            _typed_id(_jget(hid, "host_id", "container"), "Host")
            for host_id in weka_nfs for hid in host_id["ports"]
        }
        NFS = list(unique_host_ids)

    combined_lists = [S3, SMB, NFS]

    total_protocols = {}
    protocol_type = ["s3", "smb", "nfs"]

    for i, lst in enumerate(combined_lists):
        for elem in lst:
            if elem in total_protocols:
                total_protocols[elem]["freq"] += 1
                total_protocols[elem]["lists"].append(protocol_type[i])
            else:
                total_protocols[elem] = {"freq": 1, "lists": [protocol_type[i]]}

        multiprotocols = {
            bkhost.hostname: total_protocols[bkhost.typed_id]
            for bkhost in backend_hosts
            if bkhost.typed_id in total_protocols
        }

    protocol_host_names = [
        bkhost.hostname
        for bkhost in backend_hosts
        if bkhost.typed_id not in total_protocols
    ]

    protocol_host_names = list(dict.fromkeys(protocol_host_names))

    for host_name in multiprotocols:
        num_proto = multiprotocols[host_name]["freq"]
        protos = multiprotocols[host_name]["lists"]
        if num_proto > 1:
            WARN(
                f"Host: {host_name} is running {num_proto} protocols {protos}; recommended is 1"
            )
        elif num_proto == 1:
            GOOD(f"Host: {host_name} is running {num_proto} protocols {protos}")

    for host_name in protocol_host_names:
        if host_name in list(dict.fromkeys(multiprotocols)):
            continue
        GOOD(f"Host: {host_name} is running 0 protocols")


def client_web_test(results):
    new_results = dict(results)
    for item in new_results.items():
        client_name = item[0]
        http_status_code = item[1]
        if http_status_code == "200":
            GOOD(f"Client web connectivity check passed on host: {client_name}")
        else:
            WARN(f"Client web connectivity check failed on host: {client_name}")


def invalid_endpoints(host_name, result, backend_ips_set):

    result = (
        result.replace(", ]}]", "]}]")
        .replace("container", '"container"')
        .replace(" ip:", '"ip":')
        .replace(" {", ' "')
        .replace("},", '",')
    )

    result_lines = result.split("\n")

    ip_by_containers(host_name, result_lines, backend_ips_set)


def ip_by_containers(host_name, result_lines, backend_ips_set):
    INFO2(f"  Validating endpoint-ips on host {host_name}:")
    for line in result_lines:
        try:
            endpoint_data = json.loads(line)
            for entry in endpoint_data:
                container = entry["container"]
                ip_val = entry["ip"]
                ips = set(ip_val) if isinstance(ip_val, list) else {ip_val}

                bad_backend_ip = [
                    ip for ip in ips if ip not in backend_ips_set or ip == "0.0.0.0"
                ]
                if not bad_backend_ip:
                    GOOD(
                        f"No invalid endpoint IPs found on host: {host_name} container: {container}"
                    )
                else:
                    WARN(
                        f"Invalid endpoint IPs found on host: {host_name} container: "
                        + f"{container} invalid IPs: {bad_backend_ip}"
                    )
        except json.JSONDecodeError:
            WARN(f"  Failed to decode JSON line: {line}")


def check_join_secrets(results):
    """Parse join secrets from SSH results. Returns (container_data, all_secrets)."""
    container_data = {}
    all_secrets = []

    for host, json_str in results:
        try:
            cleaned_json_str = json_str.strip()
            parsed_data = json.loads(cleaned_json_str)
            container_data[host] = parsed_data

            for container, secrets in parsed_data.items():
                secret_set = set(secrets)
                if secret_set:
                    all_secrets.extend(secret_set)

        except json.JSONDecodeError as e:
            print(f"Error decoding JSON for host {host}: {e}")
            continue

    return container_data, all_secrets


def find_key_secret(all_secrets):
    """Identify the most common secret globally."""
    secret_counter = Counter(all_secrets)
    if secret_counter:
        key_secret, _ = secret_counter.most_common(1)[0]
    else:
        key_secret = None
    return key_secret


def compare_global_secrets(hosts_data, key_secret):
    missing_secrets = []
    for host_name, result in per_host(hosts_data.items()):
        for container, secrets in result.items():
            secret_set = set(secrets)
            if not secret_set:  # If the secret set is empty
                missing_secrets.append((host_name, container, "missing"))
            elif (
                key_secret not in secret_set
            ):  # If the key secret isn't found in the container's secrets
                missing_secrets.append(
                    (host_name, container, "does not match key secret")
                )
    return missing_secrets


def data_dir_check(host_name, result):
    container_by_host = {host_name: []}
    for line in result.splitlines():
        container = line.split()[0]
        usage = int(line.split()[1])
        item_list = [container, usage]
        container_by_host[host_name].append(item_list)

    for key, value in container_by_host.items():
        INFO2(f'{" " * 2}Checking WEKA container reserved loop space on host {key}:')
        for sublist in value:
            container = sublist[0]
            use = sublist[1]
            if use > 100:
                GOOD(f"Reserved loop on container {container} acceptable size: {use} MiB")
            else:
                WARN(f"Reserved loop on container {container} smaller than acceptable size: {use} MiB")


# Added 2026-06-25 (WEKAPP-545988)
def fallocate_check(host_name, result):
    result_lines = result.splitlines()
    P = None
    for line in result_lines:
        if line.startswith("P="):
            P = line.split("=", 1)[1]
            break

    if P == "ok":
        GOOD(f"Host {host_name}: /opt/weka supports fallocate")
    elif P == "fail":
        BAD(
            f"Host {host_name}: the filesystem backing /opt/weka does not support fallocate. "
            f"WEKA 5.1.0+ requires fallocate support on /opt/weka. "
        )
    elif P == "nobin":
        WARN(f"Host {host_name}: 'fallocate' binary not found, unable to verify fallocate support on /opt/weka")
    elif P == "nofile":
        WARN(f"Host {host_name}: unable to create a probe file under /opt/weka, unable to verify fallocate support")
    else:
        WARN(f"Host {host_name}: unable to determine fallocate support on /opt/weka")


def weka_traces_size(host_name, result):
    weka_trace_status = json.loads(
        subprocess.check_output(["weka", "debug", "traces", "status", "-J"])
    )
    weka_trace_ensure_free = weka_trace_status["servers_ensure_free"]["value"]
    INFO2(f'{" " * 2}Checking free space for WEKA traces on Host: {host_name}:')
    if weka_trace_ensure_free > int(result) * 1024:
        WARN(
            f"WEKA trace ensure-free size of {weka_trace_ensure_free} exceeds total WEKA trace directory size ({int(result)*1024})"
        )
    else:
        GOOD(f"WEKA trace size OK")


def cpu_instruction_set(host_name, result):
    INFO2(f'{" " * 2}Validating CPU instruction set on Host: {host_name}:')
    if result is None or result == "":
        BAD(f"Cannot upgrade to WEKA version 4.3+: CPU instruction set AVX2 missing")
    else:
        GOOD(f"CPU instruction set validation successful")


def check_os_kernel(host_name, result):
    result_lines = result.splitlines()
    P = None
    for line in result_lines:
        if line.startswith("P="):
            P = line.split("=", 1)[1]
            break

    if P == "true":
        BAD(
            f"Host {host_name} kernel level not supported, please contact WEKA Customer Success prior to upgrade"
        )
    elif P in ("false", "not_rocky"):
        GOOD(f"Host {host_name}: kernel level supports upgrade")


# WEKAPP-715100: from 5.1.30 the default DPDK is 25, whose mlx5 PMD calls
# ibv_import_device() for every port. That needs the kernel uverbs method
# UVERBS_METHOD_QUERY_CONTEXT (upstream v5.9; RHEL 8.6 inbox 4.18.0-372).
# Older stacks (MLNX_OFED < 5.2, EL7 3.10) return EPROTONOSUPPORT, the port
# never spawns (NICNotFound) and DPDK mounts / backends fail to come up.
DPDK25_RDMA_IMPORT_MIN_TARGET = "5.1.30"
DPDK25_RDMA_IMPORT_CMD = r"""
ETH="";
for d in /sys/class/infiniband/*; do
    [ -e "$d" ] || continue;
    drv=$(basename "$(readlink -f "$d/device/driver")" 2>/dev/null);
    [ "$drv" = "mlx5_core" ] || continue;
    [ "$(cat "$d/ports/1/link_layer" 2>/dev/null)" = "Ethernet" ] && ETH="$ETH $(basename "$d")";
done;
echo "MLX5_ETH=${ETH# }";
MOD="";
for mi in modinfo /sbin/modinfo /usr/sbin/modinfo; do
    MOD=$($mi -F filename mlx5_core 2>/dev/null) && [ -n "$MOD" ] && break;
done;
case "$MOD" in
    */kernel/drivers/*) SRC=inbox ;;
    */extra/*|*/updates/*) SRC=ofed ;;
    *) SRC=unknown ;;
esac;
echo "MLX_SRC=$SRC";
V=$(cat /sys/module/mlx5_core/version 2>/dev/null);
[ -z "$V" ] && [ "$SRC" != inbox ] && V=$(ofed_info -s 2>/dev/null | sed -n 's/^[A-Za-z_-]*-\([0-9][0-9.-]*\).*/\1/p');
echo "MLX_VER=$V";
echo "KREL=$(uname -r)";
"""


def _mlx5_ver_is_inbox(mlx_ver, krel):
    # Inbox mlx5_core reports "5.0-0" (older kernels) or the kernel release
    # (e.g. EL8 "4.18.0-553.69.1"); neither is an MLNX_OFED version.
    if not mlx_ver or mlx_ver.startswith("5.0-0"):
        return True
    base = re.match(r"^\d+\.\d+\.\d+-[\d.]+\d", krel or "")
    return bool(base and (mlx_ver.startswith(base.group(0)) or base.group(0).startswith(mlx_ver)))


def classify_dpdk25_rdma_stack(mlx_ver, krel, mlx_src=""):
    """Return ("bad"|"warn"|"good", reason) for DPDK 25 ibv_import_device support.

    mlx_src: "inbox" / "ofed" from the mlx5_core module path; anything else
    falls back to recognising inbox version strings.
    """
    mlx_ver = (mlx_ver or "").strip()
    krel = (krel or "").strip()
    mlx_src = (mlx_src or "").strip()
    inbox = mlx_src == "inbox" or (mlx_src != "ofed" and _mlx5_ver_is_inbox(mlx_ver, krel))
    if not inbox:
        m = re.match(r"^(\d+)\.(\d+)", mlx_ver)
        if not m:
            return "warn", f"MLNX_OFED/DOCA driver with unrecognised version ({mlx_ver or 'unknown'})"
        major, minor = int(m.group(1)), int(m.group(2))
        # MLNX_OFED 4.x/5.x numbering; DOCA-era versions (23.x+, 2607.x) are fine
        if major < 20 and (major, minor) < (5, 2):
            return "bad", f"MLNX_OFED {mlx_ver} (< 5.2)"
        return "good", f"MLNX_OFED/DOCA {mlx_ver}"
    k = re.match(r"^(\d+)\.(\d+)", krel)
    if not k:
        return "warn", f"unable to determine OFED or kernel version ({krel or 'unknown'})"
    kv = (int(k.group(1)), int(k.group(2)))
    if kv >= (5, 9):
        return "good", f"inbox kernel {krel}"
    if kv == (4, 18):
        el = re.match(r"^4\.18\.0-(\d+)", krel)
        if el and int(el.group(1)) >= 372:
            return "good", f"inbox kernel {krel}"
        return "warn", f"inbox kernel {krel} (older than RHEL 8.6, not verified)"
    if kv < (4, 0):
        return "bad", f"inbox kernel {krel}"
    return "warn", f"inbox kernel {krel} (< 5.9, vendor backports not verified)"


def check_dpdk25_rdma_import(host_name, result):
    values = {}
    for line in result.splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    ports = values.get("MLX5_ETH", "")
    if not ports:
        GOOD(f"Host {host_name}: no mlx5 Ethernet RDMA devices, DPDK 25 import check not applicable")
        return
    level, reason = classify_dpdk25_rdma_stack(
        values.get("MLX_VER"), values.get("KREL"), values.get("MLX_SRC")
    )
    msg = (
        f"Host {host_name}: mlx5 Ethernet devices ({ports}) on {reason} likely lack "
        f"ibv_import_device support required by DPDK 25; DPDK on these ports will fail "
        f"with NICNotFound after upgrade. Upgrade MLNX_OFED/DOCA or the OS before "
        f"upgrading, or contact Customer Success (WEKAPP-715100)"
    )
    if level == "bad":
        BAD(msg)
    elif level == "warn":
        WARN(msg)
    else:
        GOOD(f"Host {host_name}: {reason} supports DPDK 25 mlx5 device import")


def run_dpdk25_rdma_import_check(hosts, ssh_identity, target_version):
    if not target_version or V(target_version) < V(DPDK25_RDMA_IMPORT_MIN_TARGET):
        return
    INFO("CHECKING MLX5 RDMA STACK SUPPORTS DPDK 25 DEVICE IMPORT", check_id="mlx5-rdma-dpdk25")
    results = parallel_execution(
        hosts,
        [DPDK25_RDMA_IMPORT_CMD],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            check_dpdk25_rdma_import(host_name, result)
        else:
            WARN(f"Unable to determine mlx5 OFED/kernel version on Host: {host_name}")


def check_kernel_arguments(host_name, result, target_weka_version):
    known_issues = {}
    found_any_problem = False

    try:
        with open(known_issues_file, "r") as file:
            known_issues = json.load(file)
    except FileNotFoundError:
        WARN(f"Error: {known_issues_file} not found.")
        return
    except json.JSONDecodeError:
        WARN(f"Error: {known_issues_file} contains invalid JSON.")
        return

    current_kernel_arguments = result.split()

    for key, issue in known_issues.items():
        if issue.get("problematic_kernel_arguments"):
            problematic_kernel_arguments = issue['problematic_kernel_arguments']

            for vrange in issue.get("affected_versions", []):
                vmin = vrange.get("min")
                vmax = vrange.get("max")

                # Determine whether version falls in this affected range
                if vmax:
                    # Standard closed-open range: [min, max)
                    min_ok = (not vmin) or V(target_weka_version) >= V(vmin)
                    max_ok = V(target_weka_version) < V(vmax)
                else:
                    # No max → affected if version <= min
                    min_ok = V(target_weka_version) >= V(vmin)
                    max_ok = True

                if min_ok and max_ok:
                    description = issue['description']
                    internal_reference = issue['internal_reference']

                    for problematic_kernel_argument in problematic_kernel_arguments:
                        if problematic_kernel_argument in current_kernel_arguments:
                            BAD(
                                f"Host {host_name} kernel has been booted with "
                                f"'{problematic_kernel_argument}', which is affected by: {description}. "
                                f"Contact Customer Success and refer to {internal_reference}."
                               )
                            found_any_problem = True
                        else:
                            GOOD(
                                 f"Host {host_name} kernel does not feature "
                                 f"'{problematic_kernel_argument}'."
                                )

    if not found_any_problem:
        GOOD(f"Host {host_name} kernel arguments do not contain any known problematic values for WEKA version {target_weka_version}.")


def endpoint_status(host_name, result):
    result_lines = result.splitlines()
    P = None
    for line in result_lines:
        if line.startswith("P="):
            P = line.split("=", 1)[1]
            break

    if P == "running":
        WARN(
            f"Host {host_name} CrowdStrike Falcon Sensor is running, recommended to stop the service prior to upgrade"
        )
    elif P == "loaded":
        WARN(f"Host {host_name} CrowdStrike Falcon Sensor kernel module loaded")
    elif P == "not_running":
        GOOD(f"Host {host_name}: Endpoint validation complete")


def host_port_connectivity(results):
    port_status_by_host = {}
    for host, port_info in results:

        if host not in port_status_by_host:
            port_status_by_host[host] = []

        port_status_by_host[host].append(port_info)

    for host, port_list in per_host(port_status_by_host.items()):
        INFO2(f"Checking WEKA port connectivity on host {host}:")
        for port_info in port_list:
            status, port = port_info.split()
            if status == "0":
                GOOD(f"Connectivity to port {port} OK")
            else:
                BAD(
                    f"Connectivity to port {port} not OK (error {status}); restart protocol container on host: {host}"
                )

def parse_available_memory(mem_output):
    """
    MemAvailable in bytes from /proc/meminfo content, or 0 when absent.

    Read from the same place the product does (agent getMemoryInfo reads
    /proc/meminfo MemAvailable) rather than from `free -h`: that output is
    rounded to one decimal and carries 1024-based unit suffixes, which an
    earlier version converted with GB->GiB multipliers and so over-reported
    available memory by 7.4%.
    """
    for line in mem_output.splitlines():
        m = re.match(r"^MemAvailable:\s+(\d+)\s*kB", line.strip())
        if m:
            return int(m.group(1)) * 1024
    return 0

def available_memory_check(host_name, result, num_containers=None):
    # Mirror verifyAvailableMemory in the Go upgrade verifier: it requires
    # max(5, one GiB per BACKEND-MODE container on the machine) and asks the agent,
    # whose getAvailableMemoryGiB floors to whole GiB (`available >> 30`). Compare on
    # the same floored value -- comparing the unfloored float lets a host with, say,
    # 4.74 GiB pass here and then be refused by the upgrade.
    try:
        lines = result.strip().splitlines()
        counted_locally = num_containers is None
        if counted_locally:
            # Host named with -b and absent from the cluster container list; fall back
            # to its own `weka local ps` count, which also counts protocol containers,
            # so a shortfall on that count may not be one the upgrade sees.
            num_containers = int(lines[0].strip())
        available_bytes = parse_available_memory("\n".join(lines[1:]))
        available_gib = available_bytes >> 30
        min_required = max(5, num_containers * 1)

        if available_bytes == 0:
            WARN(f"Could not read MemAvailable from /proc/meminfo on {host_name}")
        elif available_gib < min_required and counted_locally and available_gib >= 5:
            WARN(
                f"{host_name} has only {available_bytes / 2 ** 30:.2f}GiB available for {num_containers} containers "
                f"(counted as {available_gib}GiB), below {min_required}GiB; the count includes protocol containers, "
                f"which the upgrade does not count, so it may still start"
            )
        elif available_gib < min_required:
            # The NDU refuses to start on this host (verifyAvailableMemory).
            BAD(
                f"{host_name} has only {available_bytes / 2 ** 30:.2f}GiB available for {num_containers} containers "
                f"(counted as {available_gib}GiB); the upgrade requires {min_required}GiB and will refuse to start",
                remediation=f"Free memory on {host_name} until at least {min_required}GiB is available",
            )
        else:
            GOOD(f"{host_name} has {available_bytes / 2 ** 30:.2f}GiB available for {num_containers} containers — OK")
    except Exception as e:
        WARN(f"Failed to parse memory info on {host_name}: {e}")

def check_cpu_frequency(host_name, cpu_info_output, core_ids):
    """
    Parses cpuinfo to find the MHz of specific core IDs.
    Reports BAD if < 1500, GOOD if all assigned cores are healthy.
    """
    lines = cpu_info_output.splitlines()
    cpu_mhz_map = {}
    current_processor = None

    # Robust parsing for processor ID and MHz
    for line in lines:
        line = line.strip()
        # Handle "processor : 0"
        if "processor" in line and ":" in line:
            parts = line.split(":")
            # Ensure the left side is actually the "processor" label
            if parts[0].strip() == "processor":
                try:
                    current_processor = int(parts[1].strip())
                except ValueError:
                    continue

        # Handle "cpu MHz : 2500.000"
        elif "cpu MHz" in line and ":" in line and current_processor is not None:
            try:
                mhz = float(line.split(":")[1].strip())
                cpu_mhz_map[current_processor] = mhz
            except ValueError:
                continue

    issues_found = False
    checked_count = 0

    # Validate only the cores assigned to WEKA
    for core_id in core_ids:
        # Skip 'AUTO' (4294967295) or cores not found in map
        if core_id == 4294967295 or core_id not in cpu_mhz_map:
            continue

        mhz = cpu_mhz_map[core_id]
        checked_count += 1

        if mhz < 1500:
            BAD(f"CPU Frequency Low - Host: {host_name}, CPU: {core_id}, Current: {mhz} MHz (Minimum: 1500 MHz)")
            issues_found = True

    if checked_count > 0 and not issues_found:
        GOOD(f"Host: {host_name} CPU frequency check passed ({checked_count} cores checked)")
    elif checked_count == 0:
        # This helps debug if parsing failed entirely for a host
        WARN(f"Host: {host_name} - Could not verify frequency for assigned cores: {core_ids}")

def parallel_execution(
    hosts,
    commands,
    use_check_output=True,
    use_json=False,
    use_call=False,
    ssh_identity=None,
):
    results = []
    spinner = Spinner("  Retrieving Data  ", color=colors.OKCYAN)
    spinner.start()

    SSH_OPTIONS = [
        # BatchMode disables all interactive prompts (password, keyboard-interactive,
        # key passphrase) so a missing key fails fast instead of waiting for input.
        ["-o", "BatchMode=yes"],
        ["-o", "PasswordAuthentication=no"],
        ["-o", "LogLevel=ERROR"],
        ["-o", "UserKnownHostsFile=/dev/null"],
        ["-o", "StrictHostKeyChecking=no"],
        ["-o", "ConnectTimeout=10"],
    ]

    ssh_opts = SSH_OPTIONS

    if ssh_identity:
        ssh_opts += [["-i", ssh_identity]]

    # System ssh must not inherit PyInstaller's LD_LIBRARY_PATH (see helper).
    ssh_env = _clean_subprocess_env()

    def run_command(host, command, use_check_output, use_json, use_call, ssh_opts):
        host_name = _host_id(host)

        ssh_opts_flat = list(itertools.chain(*ssh_opts))

        def ssh_exec(target):
            if use_check_output:
                return (
                    subprocess.check_output(
                        ["ssh"] + ssh_opts_flat + [target, command], env=ssh_env
                    )
                    .decode("utf-8")
                    .strip()
                )
            elif use_json:
                return json.loads(
                    subprocess.check_output(
                        ["ssh"] + ssh_opts_flat + [target, command], env=ssh_env
                    )
                    .decode("utf-8")
                    .strip()
                )
            elif use_call:
                proc = subprocess.run(
                    ["ssh"] + ssh_opts_flat + [target, command],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    env=ssh_env,
                )
                # ssh's stderr is the only clue why a host looks unreachable, so
                # keep it in the log file rather than discarding it.
                if proc.returncode != 0:
                    logger.debug(
                        f"ssh {target} exited {proc.returncode}: "
                        f"{proc.stderr.decode('utf-8', errors='replace').strip()}"
                    )
                return proc.returncode
            else:
                return subprocess.run(
                    ["ssh"] + ssh_opts_flat + [target, command],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    env=ssh_env,
                )

        targets = _ssh_targets(host)
        for i, target in enumerate(targets):
            is_last = i == len(targets) - 1
            try:
                result = ssh_exec(target)
            except subprocess.CalledProcessError as exc:
                if is_last or exc.returncode != SSH_EXIT_ERROR:
                    raise
                logger.debug(f"ssh to {target} failed, trying next address")
                continue
            if _ssh_failed(result) and not is_last:
                logger.debug(f"ssh to {target} failed, trying next address")
                continue
            # Only remember an address that actually worked, so a fully failed
            # host still reports every address it tried.
            if isinstance(host, dict) and not _ssh_failed(result):
                host["ssh_target"] = target
            return host_name, result

    with concurrent.futures.ThreadPoolExecutor(max_workers=50) as executor:
        future_to_host = {
            executor.submit(
                run_command,
                host,
                command,
                use_check_output,
                use_json,
                use_call,
                ssh_opts,
            ): host
            for host in hosts
            for command in commands
        }
        for future in concurrent.futures.as_completed(future_to_host):
            host = future_to_host[future]
            try:
                result = future.result()
                results.append(result)
            except Exception as exc:
                host_name = _host_id(host)
                logger.debug(f"{host_name}: {exc}")
                WARN(f"Unable to determine Host: {host_name} results")

    spinner.stop()
    return results


# WEKAPP-665811: from 4.4.37 / 5.1.33 / 6.0.1 / 6.1 every 2MiB pool page is mapped a
# second time as its RDMA alias, so an IO process needs twice the kernel mappings it used
# to. The releases that introduced the alias did not raise vm.max_map_count to match: mmap
# returns ENOMEM part-way through the pool, the process exits with a HugeAllocationException
# and the container restarts roughly every 30 seconds. A 1GiB-backed pool has 512x fewer
# pages and stays well inside the limit, but a pool falls back to 2MiB whenever the host
# cannot reserve enough 1GiB pages at container start - which the upgrade's own restart can
# be the first to hit. The constants mirror ensureMaxMapCount() in
# weka/cluster/resources/hugepages.d so the checker demands exactly what the product will.
HUGEPAGE_MAPPING_ISSUE = "WEKAPP-665811"
# Update the ranges here as the 4.4 and 6.0 fixes ship; 5.1 is fixed in 5.1.41.
HUGEPAGE_AFFECTED_VERSIONS = [
    {"min": "4.4.37", "max": "4.5.0"},
    {"min": "5.1.33", "max": "5.1.41"},
    {"min": "6.0.1", "max": "6.1.0"},
    {"min": "6.1.0", "max": ""},
]
HUGEPAGE_SPARE_MAPPINGS = 10000
HUGEPAGE_2M_BYTES = 2 * 1024 * 1024
HUGEPAGES_2M_PER_1G = 512
HUGEPAGE_STATE_DIR = "/opt/weka/data/agent/containers/state"

# Every allocated page is one hugetlbfs file named weka_<container><identity>_slot<N>_<role>_map_<i>,
# under the container's huge (2MiB) or huge1G directory, so counting files is what sizes a
# pool per IO process and tells us which page size is actually backing it.
# The counting is done on the host: a large pool is tens of thousands of files.
HUGEPAGE_MAPPING_COMMAND = rf"""
echo "MAX_MAP_COUNT=$(cat /proc/sys/vm/max_map_count 2>/dev/null || echo 0)"
for dir in {HUGEPAGE_STATE_DIR}/*; do
    [ -d "$dir" ] || continue
    container=$(basename "$dir")
    for pagedir in huge huge1G; do
        [ -d "$dir/$pagedir" ] || continue
        sudo find "$dir/$pagedir" -maxdepth 1 -type f -printf '%f\n' 2>/dev/null |
            sed -n 's/^.*_slot\([0-9][0-9]*\)_\([a-z][a-z]*\)_map_[0-9][0-9]*$/\1 \2/p' |
            sort | uniq -c | while read -r count slot role; do
                echo "PAGES=$container $pagedir $slot $role $count"
            done
    done
done
"""


def _version_in_affected_ranges(version, ranges):
    """True if version falls in any [min, max) range. An empty max means open-ended."""
    try:
        v = V(_clean_version(str(version)))
    except InvalidVersion:
        return False
    for vrange in ranges:
        vmin = vrange.get("min")
        vmax = vrange.get("max")
        try:
            if vmin and v < V(_clean_version(vmin)):
                continue
            if vmax and v >= V(_clean_version(vmax)):
                continue
        except InvalidVersion:
            continue
        return True
    return False


def parse_hugepage_mappings(result):
    """Reduce the remote report to (max_map_count, {(container, slot): page counts})."""
    max_map_count = 0
    slots = defaultdict(lambda: {"pool2m": 0, "pool1g": 0, "dpdk": 0})

    for line in result.splitlines():
        line = line.strip()
        if line.startswith("MAX_MAP_COUNT="):
            try:
                max_map_count = int(line.split("=", 1)[1])
            except ValueError:
                max_map_count = 0
        elif line.startswith("PAGES="):
            fields = line.split("=", 1)[1].split()
            if len(fields) != 5:
                continue
            container, pagedir, slot, role, count = fields
            try:
                key = (container, int(slot))
                count = int(count)
            except ValueError:
                continue
            if role == "dpdk":
                slots[key]["dpdk"] += count
            elif role == "pool":
                slots[key]["pool1g" if pagedir == "huge1G" else "pool2m"] += count

    return max_map_count, slots


def hugepage_mapping_check(host_name, result, target_version):
    max_map_count, slots = parse_hugepage_mappings(result)

    if not max_map_count:
        WARN(f"Host {host_name}: unable to read /proc/sys/vm/max_map_count")
        return

    if not slots:
        WARN(
            f"Host {host_name}: found no allocated WEKA hugepage files under {HUGEPAGE_STATE_DIR}, "
            f"so the pool per IO process cannot be sized. Re-run once the containers are running, or "
            f"check {HUGEPAGE_MAPPING_ISSUE} by hand."
        )
        return

    # The product provisions for the single hungriest slot on the host, so report that one.
    worst = None
    for (container, slot), pages in slots.items():
        pool_2m_pages = pages["pool2m"] + pages["pool1g"] * HUGEPAGES_2M_PER_1G
        required = HUGEPAGE_SPARE_MAPPINGS + pages["dpdk"] + 2 * pool_2m_pages
        if worst is None or required > worst[0]:
            worst = (required, container, slot, pages, pool_2m_pages)

    required, container, slot, pages, pool_2m_pages = worst
    pool_gib = pool_2m_pages * HUGEPAGE_2M_BYTES / (1024 ** 3)

    if required <= max_map_count:
        GOOD(
            f"Host {host_name}: largest hugepage pool is {pool_gib:.1f}GiB ({container} slot {slot}), "
            f"needing {required} mappings of the {max_map_count} vm.max_map_count allows"
        )
        return

    remedy = (
        f"Before upgrading to {target_version}, raise vm.max_map_count to at least {required} and make "
        f"it persistent (sysctl -w vm.max_map_count={required} plus an /etc/sysctl.d entry), then "
        f"restart the container."
    )

    if pages["pool2m"]:
        BAD(
            f"Host {host_name}: {container} slot {slot} holds a {pool_gib:.1f}GiB 2MiB-backed hugepage "
            f"pool. {target_version} maps every pool page twice and so needs {required} kernel mappings, "
            f"but vm.max_map_count on this host is {max_map_count}. The IO process will fail to start "
            f"(HugeAllocationException, 'failed to alias-map huge' errno 12) and the container will "
            f"restart roughly every 30 seconds.\n{remedy} Restoring a 1GiB-backed pool on the host "
            f"removes the exposure as well. See {HUGEPAGE_MAPPING_ISSUE}."
        )
    else:
        WARN(
            f"Host {host_name}: {container} slot {slot} holds a {pool_gib:.1f}GiB pool that is 1GiB-backed "
            f"today and therefore safe, but the same pool backed by 2MiB pages would need {required} kernel "
            f"mappings against a vm.max_map_count of {max_map_count}. That fallback happens whenever the host "
            f"cannot reserve enough 1GiB pages at container start, which the upgrade restart can be the first "
            f"to hit. {remedy} See {HUGEPAGE_MAPPING_ISSUE}."
        )


def check_hugepage_max_map_count(hosts, ssh_identity, target_version, host_type):
    if not target_version or not _version_in_affected_ranges(
        target_version, HUGEPAGE_AFFECTED_VERSIONS
    ):
        return

    INFO(f"CHECKING HUGEPAGE MAPPINGS AGAINST vm.max_map_count ON {host_type}", check_id="hugepage-max-map-count")
    results = parallel_execution(
        hosts,
        [HUGEPAGE_MAPPING_COMMAND],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine hugepage mappings on Host: {host_name}")
        else:
            hugepage_mapping_check(host_name, result, target_version)


# backend checks
def backend_host_checks(
    backend_hosts,
    ssh_bk_hosts,
    weka_version,
    backend_ips,
    ssh_identity,
    s3_enabled,
    target_version,
    good_nfs_hosts,
    multi_org
):
    INFO("CHECKING PASSWORDLESS SSH CONNECTIVITY", check_id="backend-passwordless-ssh")
    INFO("Testing passwordless SSH using backend IP addresses, then hostnames", section=False)
    results = parallel_execution(
        ssh_bk_hosts,
        ["/bin/true"],
        use_check_output=False,
        use_call=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            ssh_bk_hosts = ssh_check(host_name, result, ssh_bk_hosts)
        else:
            WARN(f"Unable to determine SSH connectivity on Host: {host_name}")

    report_ssh_fallbacks(ssh_bk_hosts)

    if len(ssh_bk_hosts) == 0:
        BAD(f"Unable to proceed, passwordless SSH not configured on any host")
        sys.exit(1)

    INFO("CHECKING IF OS IS SUPPORTED ON BACKENDS", check_id="backend-os-supported")
    command = r"""
    echo "WEKA_KERNEL=$(uname -r)";
    echo "WEKA_ARCH=$(uname -m)";
    OS=$(sudo awk -F= '/^ID=/ {gsub(/"/, "", $2); print $2}' /etc/os-release);
    if [[ "$OS" == "centos" ]]; then
        sudo cat /etc/centos-release;
    else
        sudo cat /etc/os-release;
    fi
    """
    results = parallel_execution(
        ssh_bk_hosts,
        [command],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            check_os_release(
                host_name, result, target_version, backend=True
            )
        else:
            WARN(f"Unable to determine Host: {host_name} OS version")

    run_dpdk25_rdma_import_check(ssh_bk_hosts, ssh_identity, target_version)

    connection_counts = {}

    if good_nfs_hosts:
        INFO("CHECKING NUMBER OF NFS CONNECTIONS ON BACKENDS", check_id="backend-nfs-connections")
        command = r"ss --no-header -t sport = :2049 | wc -l"
        results = parallel_execution(
            good_nfs_hosts,
            [command],
            use_check_output=True,
            ssh_identity=ssh_identity,
        )

        for host_name, result in per_host(results):
            if result is not None:
                try:
                    count = int(result.strip())
                    connection_counts[host_name] = count
                except ValueError:
                    WARN(f"Invalid connection count from {host_name}: {result}")
            else:
                WARN(f"Unable to determine NFS connection count on host: {host_name}")

    if connection_counts:
        max_per_host = get_rpc_max_connections()
        evaluate_nfs_failover_risk(connection_counts, max_per_host, good_nfs_hosts)

    INFO("CHECKING WEKA AGENT STATUS ON BACKENDS", check_id="backend-agent-status")
    command = r"""
    if ! sudo service weka-agent status > /dev/null 2>&1; then
    # Fallback to checking with systemctl if the 'service' command fails
        if [ "$(sudo systemctl is-active weka-agent)" == "active" ]; then
            echo "running"
        else
            echo "not running"
        fi
    else
        echo "running"
    fi
    """
    results = parallel_execution(
        ssh_bk_hosts,
        [command],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            weka_agent_check(host_name, result)
        else:
            WARN(f"Unable to determine Host: {host_name} weka-agent status")

    INFO("CHECKING TIME DIFFERENCE ON BACKENDS", check_id="backend-time-difference")
    results = parallel_execution(
        ssh_bk_hosts,
        ["date --utc +%s"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            time_check(host_name, result)
        else:
            WARN(f"Unable to determine time on Host: {host_name}")

    # Added 2026-10-22
    #  Compare dataplane NIC MTUs across all backends. NICs
    #  come from each non-protocol container's `weka local resources net`; the
    #  Identifier column (col 2) is either a PCI address or an interface name.
    #  The header row is skipped with `tail -n +2` rather than by matching its
    #  text, since 6.x renames it from "NET DEVICE" to "Net Device". A NIC whose
    #  MTU is not kernel-readable (e.g. a DPDK-bound device with no netdev)
    #  reports 0 and is skipped; only NICs with a real MTU are compared.
    INFO("CHECKING FOR MISMATCHED DATAPLANE NIC MTUS ON BACKENDS", check_id="backend-dataplane-mtu")
    # The MTU is read only from each backend's sysfs: the check SSHes to
    # ssh_bk_hosts (backends only) and excludes protocol containers below, so
    # the compared set is strictly backend dataplane NICs. `weka cluster
    # container net -J` was deliberately NOT used as a second source: it is
    # cluster-wide and carries no backend/client/protocol marker, so client or
    # protocol NIC MTUs would merge in and could raise a spurious backend
    # mismatch. (It also reports mtu 0 for DPDK-bound NICs, so it added nothing.)
    mtu_cmd = (
        "weka local ps --no-header 2>/dev/null | awk '{print $1}' "
        "| grep -vw -e envoy -e ganesha -e samba -e smbw -e s3 -e dataserv | while read -r c; do "
        '[ -n "$c" ] || continue; '
        # `weka local resources net` requires root; other backend checks here
        # ssh as a non-root sudo user, so this must be sudo or it prints nothing.
        "sudo weka local resources net --container \"$c\" --stable 2>/dev/null | tail -n +2 | awk '{print $2}' "
        "| while read -r nic; do "
        '[ -n "$nic" ] || continue; mtu=""; '
        'if [ -r "/sys/class/net/$nic/mtu" ]; then mtu=$(cat "/sys/class/net/$nic/mtu"); '
        'else mtu=$(cat /sys/bus/pci/devices/"$nic"/net/*/mtu 2>/dev/null | head -1); fi; '
        # An `if` (false -> exit 0) keeps the loop's exit status zero; an `&&`
        # chain would make the whole pipeline exit non-zero whenever the last
        # NIC has no readable MTU, which check_output treats as host failure.
        'if [ -n "$mtu" ] && [ "$mtu" -gt 0 ] 2>/dev/null; then echo "$c:$nic:$mtu"; fi; '
        "done; done"
    )
    results = parallel_execution(
        ssh_bk_hosts,
        [mtu_cmd],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    mtu_mismatch_check(results)

    INFO("CHECKING WEKA DATA DIRECTORY SPACE USAGE ON BACKENDS", check_id="backend-data-dir-space")
    # Match the product's upgrade preflight (agent ensure_available_space, in
    # build/packages/agent/src/agent/api/upgrade.d):
    #
    #     getAvailableDiskSpace(container.dataDirectory) > getDirectorySize(...) * 1.5
    #
    # It takes ONE container name, so the product checks each container on its own and
    # never sums containers sharing a partition. free_space_check_data deliberately
    # reproduces that, so this check predicts what the product's preflight will do
    # rather than what will actually fit. Apparent size (du --apparent-size) matches
    # getDirectorySize; df on the dir's own partition matches getAvailableDiskSpace.
    #
    # The container list comes from `weka local ps` rather than from walking
    # /opt/weka/data. That directory also holds runtime, dependency and staged-upgrade
    # dirs, and which ones exist changes per release -- 6.x added audit-sink and
    # telemetry, so a hardcoded exclusion list both space-checked non-containers and
    # skipped real ones (envoy, ganesha, telemetry).
    #
    # df -P forces the POSIX single-line-per-mount format. Plain df wraps a long device
    # name onto its own line, which moves Available out of $4; the resulting empty
    # value fails the -n guard and drops that container from the check entirely.
    if V(weka_version) >= V("4.2.7"):
        container_dir = '/opt/weka/data/${name}'
    else:
        # Pre-4.2.7 the live data dir carries the running version suffix.
        container_dir = '/opt/weka/data/${name}_' + weka_version

    data_check_cmd = (
        "weka local ps --no-header 2>/dev/null | awk '{print $1}' | while read -r name; do "
        '[ -n "$name" ] || continue; '
        f'd="{container_dir}"; '
        '[ -d "$d" ] || continue; '
        "used=$(sudo du -sm --apparent-size \"$d\" 2>/dev/null | awk '{print $1}'); "
        "avail=$(df -Pm \"$d\" 2>/dev/null | awk 'NR==2 {print $4}'); "
        '[ -n "$avail" ] && [ -n "$used" ] && echo "$name:$avail:$used"; '
        "done"
    )

    results = parallel_execution(
        ssh_bk_hosts,
        [data_check_cmd],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine Host: {host_name} available space")

    free_space_check_data(results)

    # WEKA 4.4.10+ and 5.1.0+ require the filesystem backing /opt/weka to support fallocate.
    # Probe each backend with a benign 4 KiB allocation on a temp file under
    # /opt/weka, then immediately remove it (nothing is left behind regardless of
    # outcome). A non-zero fallocate exit (e.g. EOPNOTSUPP on ext2/ext3, FAT, some
    # network filesystems) means the FS cannot back /opt/weka for this upgrade.
    if ( (V("4.4.10.171") <= V(target_version) < V("5.0.0")) or V(target_version) >= V("5.1.0")):
        INFO("CHECKING FALLOCATE SUPPORT ON /opt/weka ON BACKENDS", check_id="backend-fallocate-support")
        fallocate_cmd = (
            'if ! command -v fallocate >/dev/null 2>&1; then echo "P=nobin"; exit 0; fi; '
            'f=$(sudo mktemp -p /opt/weka .upgrade_fallocate_check.XXXXXX 2>/dev/null); '
            '[ -n "$f" ] || { echo "P=nofile"; exit 0; }; '
            'if sudo fallocate -l 4096 "$f" >/dev/null 2>&1; then echo "P=ok"; else echo "P=fail"; fi; '
            'sudo rm -f "$f"'
        )
        results = parallel_execution(
            ssh_bk_hosts,
            [fallocate_cmd],
            use_check_output=True,
            ssh_identity=ssh_identity,
        )
        for host_name, result in per_host(results):
            if result is None:
                WARN(f"Unable to determine fallocate support on /opt/weka on Host: {host_name}")
            else:
                fallocate_check(host_name, result)

    INFO("CHECKING WEKA LOGS DIRECTORY SPACE USAGE ON BACKENDS", check_id="backend-logs-dir-space")
    results = parallel_execution(
        ssh_bk_hosts,
        ["df -m /opt/weka/logs/ | awk 'NR==2 {print $3, $4}'"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine Host: {host_name} available space")

    free_space_check_logs(results)

    INFO("CHECKING BACKEND WEKA CONTAINER STATUS ON BACKENDS", check_id="backend-container-status")
    results = parallel_execution(
        ssh_bk_hosts,
        ["weka local ps -J"],
        use_check_output=False,
        use_json=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine Host: {host_name} WEKA container status")

    if results != []:
        weka_container_status(results, weka_version)

    INFO("CHECKING FOR WEKA MOUNTS ON BACKENDS", check_id="backend-weka-mounts")
    results = parallel_execution(
        ssh_bk_hosts,
        ["sudo mount -t wekafs | awk '{print $1, $2, $3}'"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine WEKA mounts on Host: {host_name}")

    weka_mounts(results)

    INFO("CHECKING NUMBER OF RUNNING PROTOCOLS ON BACKENDS", check_id="backend-protocol-count")
    protocol_host(backend_hosts, s3_enabled, weka_version)

    backend_containers = json.loads(
        subprocess.check_output(["weka", "cluster", "container", "-b", "-J"])
    )
    backend_ips_set = set([ip for entry in backend_containers for ip in entry["ips"]])

    INFO("CHECKING FOR INVALID ENDPOINT IPS ON BACKENDS", check_id="backend-endpoint-ips")
    results = parallel_execution(
        ssh_bk_hosts,
        [
            "container_name=$(weka local ps --no-header -o name| grep -E '(dataserv|drive|compute|frontend)'); for name in $container_name; do echo -en [{container: {$name}, ip: [; sudo weka local resources --stable --container $name -J | grep -w ip | awk '{print $2}' | tr '\n' ' '; echo -e ]}]; done"
        ],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            clear_detail()
            WARN(f"Unable to check for invalid endpoint IPs on Host: {host_name}")
        else:
            invalid_endpoints(host_name, result, backend_ips_set)

    INFO("CHECKING FOR MISSING / INVALID JOIN-SECRETS ON BACKENDS", check_id="backend-join-secrets")
    command = r"""
    container_name=$(weka local ps --no-header -o name | grep -E '(dataserv|drive|compute|frontend)');
    echo -n "{";
    first=true;
    for cname in $container_name; do
        if [ "$first" = true ]; then first=false; else echo -n ","; fi
        echo -n "\"$cname\":";

        # Determine if Python or Python3 is available
        python_cmd=""
        if command -v python &>/dev/null; then
            python_cmd="python"
        elif command -v python3 &>/dev/null; then
            python_cmd="python3"
        else
            echo "[]";
            continue
        fi

        join_secret=$(sudo weka local resources -C "$cname" -J | $python_cmd -c 'import sys, json; resource = sys.stdin.read(); data = json.loads(resource); join_secret = data.get("join_secret", []); print(json.dumps(join_secret))')

        echo -n "$join_secret"
    done;
    echo -n "}"
    """
    results = parallel_execution(
        ssh_bk_hosts,
        [command],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to check for missing / invalid join-secrets on Host: {host_name}")

    container_data, all_secrets = check_join_secrets(results)
    key_secret = find_key_secret(all_secrets)
    if not key_secret:
        GOOD(f"No secret found across all hosts")
    else:
        # The secret is shown on screen only; --json output is meant to be kept and passed around.
        INFO2(f"Global key secret: {key_secret}", as_detail=False)

        missing_secrets = compare_global_secrets(container_data, key_secret)

        if missing_secrets:
            INFO2("Hosts with missing or non-matching secrets:")
            for host_name, container, issue in missing_secrets:
                WARN(f'"Host: {host_name}, Container: {container}, Issue: {issue}')
        else:
            GOOD(f"All containers on all hosts have matching secrets")

    INFO("VERIFYING FREE SPACE FOR WEKA TRACES", check_id="backend-traces-free-space")
    results = parallel_execution(
        ssh_bk_hosts,
        ["df -BK /opt/weka/traces | awk 'NR==2 {print $2}' | sed s/K$//"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            clear_detail()
            WARN(f"Unable to determine Host: {host_name} available trace space")
        else:
            weka_traces_size(host_name, result)

    INFO("VALIDATING CPU INSTRUCTION SET", check_id="backend-cpu-instruction-set")
    results = parallel_execution(
        ssh_bk_hosts,
        [r'grep "\<avx2\>" /proc/cpuinfo'],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            clear_detail()
            WARN(f"Unable to determine Host: {host_name} CPU instruction set")
        else:
            cpu_instruction_set(host_name, result)

    if V("4.3.2") <= V(target_version) < V("4.4.6"):
        INFO("VALIDATING IPV6", check_id="backend-ipv6")
        results = parallel_execution(
            ssh_bk_hosts,
            ["test -f /proc/net/if_inet6"],
            use_check_output=False,
            use_call=True,
            ssh_identity=ssh_identity,
        )
        for host_name, result in per_host(results):
            INFO2(f'{" " * 2}Checking IPv6 status on Host: {host_name}:')
            if result == 0:
                GOOD(f"IPv6 is enabled")
            else:
                BAD(f"Cannot upgrade WEKA - IPv6 is disabled")

    if V("4.2.6") <= V(weka_version) <= V("4.2.10"):
        INFO("VALIDATING OS KERNEL UPGRADE ELIGIBILITY", check_id="backend-kernel-upgrade-eligibility")
        command = r"""
        OS=$(sudo awk -F= '/^ID=/ {gsub(/"/, "", $2); print $2}' /etc/os-release);
        if [[ $OS == rocky ]]; then
            KV=$(sudo uname -r);
            if [[ ! -z $(sudo grep "launder_folio" /usr/src/kernels/"${KV}"/include/linux/fs.h) ]]; then
                echo "P=true";
            else
                echo "P=false";
            fi;
        else
            echo "P=not_rocky";
        fi
        """
        results = parallel_execution(
            ssh_bk_hosts,
            [command],
            use_check_output=True,
            ssh_identity=ssh_identity,
        )
        for host_name, result in per_host(results):
            if result is None:
                WARN(f"Unable to validate Host: {host_name} kernel version")
            else:
                check_os_kernel(host_name, result)

    INFO("VALIDATING ENDPOINT STATUS", check_id="backend-endpoint-status")
    command = r"""
    if sudo systemctl status falcon-sensor &> /dev/null; then
        echo "P=running"
    elif sudo lsmod | grep -q -m 1 falcon_lsm; then
        echo "P=loaded"
    else
        echo "P=not_running"
    fi
    """
    results = parallel_execution(
        ssh_bk_hosts,
        [command],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to validate Host: {host_name} endpoint status")
        else:
            endpoint_status(host_name, result)

    INFO("VERIFYING BACKEND HOST PORT CONNECTIVITY STATUS", check_id="backend-port-connectivity")
    api_ports = []
    ips = []

    con_status = json.loads(
        subprocess.check_output(["weka", "local", "status", "-J"])
    )

    for container in con_status:
        if con_status[container]["type"] == "weka":
            # 4.x nests these under status/resources; 6.x flattens them (managementIps)
            _c = con_status[container]
            api_ports.append(_jget(_c.get("status") or {}, "APIPort", default=_c.get("APIPort")))
            ip = _jget(_c.get("resources") or {}, "ips", default=_c.get("managementIps"))
            if not ip: continue
            first_ip = ip[0]
            if first_ip not in ips:
                ips.append(first_ip)

    if not ips:
        WARN("Unable to verify backend host port connectivity: no IPs found in weka local status")
    else:
        curl_commands = [
            f"curl -sL --insecure https://[{ips[0]}]:{port} -o /dev/null; echo $? {port}"
            if ":" in ips[0]
            else f"curl -sL --insecure https://{ips[0]}:{port} -o /dev/null; echo $? {port}"
            for port in api_ports
        ]

        results = parallel_execution(
            ssh_bk_hosts,
            curl_commands,
            use_check_output=True,
            ssh_identity=ssh_identity,
        )
        for host_name, result in per_host(results):
            if result is None:
                WARN(f"Unable to determine Host: {host_name} port connectivity")

        host_port_connectivity(results)

    INFO("CHECKING FOR KNOWN PROBLEMATIC KERNEL ARGUMENTS", check_id="backend-kernel-arguments")
    command = r"""
        cat /proc/cmdline
    """
    results = parallel_execution(
        ssh_bk_hosts,
        [command],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to extract kernel arguments from host {host_name}")
        else:
            check_kernel_arguments(host_name, result, target_version)

    INFO("CHECKING FOR SUFFICIENT AVAILABLE MEMORY ON BACKENDS", check_id="backend-available-memory")
    # The upgrade sizes this from backend-mode containers only (verifyAvailableMemory
    # counts initialFilteredHosts, which is filtered by IsBackendMode), so take the
    # count from the cluster container list. `weka local ps` also returns protocol
    # containers and would demand more memory than the upgrade does once a machine
    # runs more than five of them.
    backend_container_count = Counter(host.hostname for host in backend_hosts)
    results = parallel_execution(
        ssh_bk_hosts,
        ['weka local ps --no-header | wc -l; grep -m1 MemAvailable /proc/meminfo'],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            available_memory_check(host_name, result, backend_container_count.get(host_name))
        else:
            WARN(f"Unable to determine available memory on Host: {host_name}")

    check_hugepage_max_map_count(ssh_bk_hosts, ssh_identity, target_version, "BACKENDS")

    INFO("VERIFYING CPU FREQUENCY FOR ASSIGNED WEKA CORES", check_id="backend-cpu-frequency")

    # Map hostnames to their assigned core IDs from the existing backend_hosts list
    host_to_cores = defaultdict(set)
    for bk in backend_hosts:
        if bk.cores_ids:
            host_to_cores[bk.hostname].update(bk.cores_ids)

    # Execute remote command to pull CPU data via parallel_execution
    cpu_results = parallel_execution(
        ssh_bk_hosts,
        ["grep -E 'processor|cpu MHz' /proc/cpuinfo"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )

    if not cpu_results:
        WARN("No CPU frequency data could be retrieved from backend hosts.")
    else:
        for host_name, result in per_host(cpu_results):
            if result:
                # Look up the cores for this specific host
                assigned_cores = host_to_cores.get(host_name)

                if assigned_cores:
                    check_cpu_frequency(host_name, result, assigned_cores)
                else:
                    # DEBUG: This prints if the hostname from SSH doesn't match the WEKA hostname
                    WARN(f"Host: {host_name} found in SSH results but not in WEKA container map. Keys available: {list(host_to_cores.keys())[:3]}...")
            else:
                WARN(f"Unable to retrieve CPU frequency for host: {host_name}")

    # Added 2026-07-01 (WEKAPP-638315)
    # Upgrades to 5.1.0+ must not proceed while a non-empty MIXED entry
    # exists in clusterInfo.acceptedVersionsPerType.
    if V(target_version) >= V("5.1.0"):
        check_mixed_accepted_versions()


    #####################
    #    SMBW Checks    #
    #####################
    # Load SMB cluster host statuses
    output = subprocess.check_output(
        ["weka", "smb", "cluster", "status", "-J"]
    )
    smb_cluster_hosts = json.loads(output)

    if smb_cluster_hosts:
        INFO("CHECKING WEKA SMB CLUSTER HOST HEALTH AND PATCH STATUS", check_id="smb-host-health")
        spinner = Spinner("  Processing Data   ", color=colors.OKCYAN)
        spinner.start()

        all_smb_hosts = []

        # Build SMB host list by matching backend host typed_id
        for smbhost, status in smb_cluster_hosts.items():
            for bkhost in backend_hosts:
                if _typed_id(smbhost, "Host") == bkhost.typed_id:
                    all_smb_hosts.append(
                        {
                            "id": bkhost.typed_id,
                            "hostname": bkhost.hostname,
                            "ip": bkhost.ip,
                            "version": bkhost.sw_version,
                            "mode": bkhost.mode,
                            "status": status
                        }
                    )

        # Run remote command to fetch tsmb-server version
        results = parallel_execution(
            all_smb_hosts,
            [r"weka local exec -C smbw tsmb-server -v | awk 'NR==1 {print $NF}'"],
            use_check_output=True,
            ssh_identity=ssh_identity,
        )

        result_map = dict(results)
        combined = [{**h, "tsmb_version": result_map.get(h["hostname"])} for h in all_smb_hosts]

        for smb_host in combined:
            if not smb_host["status"]:
                WARN(
                    f"SMBW host not active: "
                    f"{smb_host['id']} - {smb_host['hostname']} - "
                    f"{smb_host['ip']} - {smb_host['version']} - {smb_host['mode']} - {smb_host['tsmb_version']}"
                )
            else:
                GOOD(
                    f"SMBW host is active: "
                    f"{smb_host['id']} - {smb_host['hostname']} - "
                    f"{smb_host['ip']} - {smb_host['version']} - {smb_host['mode']} - {smb_host['tsmb_version']}"
                )

            if (
                # WEKAPP-691925
                V(target_version) < V("5.1.60") and smb_host['tsmb_version'] == "3024.3.22.10" 
                or (
                    V(target_version) < V("4.4.20.116")
                    and smb_host['tsmb_version'] in ("3024.3.22.7", "3024.3.22.9")
                )
            ):
                BAD(
                    f"SMBW Host {smb_host['hostname']} is running patched version ({smb_host['tsmb_version']}) "
                    f"of tsmb-server -- please review with WEKA Customer Success"
                )
        spinner.stop()

    # Added 2026-01-21
    # WEKAPP-538765 (WEKA processes in UDP mode in 4.4.9 cannot sync with DPDK processes on a localhost running 4.4.8.76)
    if V(weka_version) == V("4.4.8.76"):
        data = None
        try:
            data = json.loads(
                subprocess.check_output(
                    ["weka", "cluster", "process", "-b", "-J"]
                )
            )
        except subprocess.CalledProcessError as e:
            WARN(f"Error executing command: {e.output.decode('utf-8').strip()}")
        except Exception as ex:
            WARN(f"Unexpected error: {str(ex)}")

        unique_modes = {
            node["network_mode"]
            for node in (data or [])
            # 4.x nests roles under nodeInfo; 6.x has them top-level (no nodeInfo)
            if "MANAGEMENT" not in (
                (node.get("nodeInfo") or {}).get("roles") or node.get("roles") or []
            )
        }

        if len(unique_modes) == 2:
            INFO("CHECKING FOR UDP / DPDK MIXED NETWORKING", check_id="udp-dpdk-mixed-networking")
            BAD("WEKA backend processes are in a mix of UDP and DPDK networking modes. " \
                "This may cause synchronization issues. It is recommended to set the following " \
                "override before the upgrade: " \
                "weka debug override add --key enable_udp_fallback " \
                "Remove the override after the upgrade has completed."
                )


# client checks
def client_hosts_checks(weka_version, ssh_cl_hosts, ssh_identity, target_version=None):
    INFO("CHECKING PASSWORDLESS SSH CONNECTIVITY ON CLIENTS", check_id="client-passwordless-ssh")
    ssh_cl_hosts_dict = [
        host if isinstance(host, dict) else {"name": host} for host in ssh_cl_hosts
    ]
    results = parallel_execution(
        ssh_cl_hosts,
        ["/bin/true"],
        use_check_output=False,
        use_call=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            ssh_cl_hosts_dict = ssh_check(host_name, result, ssh_cl_hosts_dict)
        else:
            WARN(f"Unable to check SSH connectivity on Host: {host_name}")

    # Keep the discovery dicts so later checks reuse the resolved ssh target
    # instead of falling back to the name again on every command.
    ssh_cl_hosts = ssh_cl_hosts_dict
    report_ssh_fallbacks(ssh_cl_hosts)
    if len(ssh_cl_hosts) == 0:
        BAD(f"Unable to proceed, passwordless SSH not configured on any host")
        sys.exit(1)

    INFO("CHECKING IF OS IS SUPPORTED ON CLIENTS", check_id="client-os-supported")
    command = r"""
    echo "WEKA_KERNEL=$(uname -r)";
    echo "WEKA_ARCH=$(uname -m)";
    OS=$(sudo awk -F= '/^ID=/ {gsub(/"/, "", $2); print $2}' /etc/os-release);
    if [[ "$OS" == "centos" ]]; then
        sudo cat /etc/centos-release;
    else
        sudo cat /etc/os-release;
    fi
    """
    results = parallel_execution(
        ssh_cl_hosts,
        [command],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            check_os_release(
                host_name, result, target_version or weka_version, backend=False
            )
        else:
            WARN(f"Unable to determine Host: {host_name} OS version")

    run_dpdk25_rdma_import_check(ssh_cl_hosts, ssh_identity, target_version)

    if V("4.2.6") <= V(weka_version) <= V("4.2.10"):
        INFO("VALIDATING OS KERNEL UPGRADE ELIGIBILITY", check_id="client-kernel-upgrade-eligibility")
        command = r"""
        OS=$(sudo awk -F= '/^ID=/ {gsub(/"/, "", $2); print $2}' /etc/os-release);
        if [[ $OS == rocky ]]; then
            KV=$(sudo uname -r);
            if [[ ! -z $(sudo grep "launder_folio" /usr/src/kernels/"${KV}"/include/linux/fs.h) ]]; then
                echo "P=true";
            else
                echo "P=false";
            fi;
        else
            echo "P=not_rocky";
        fi
        """
        results = parallel_execution(
            ssh_cl_hosts,
            [command],
            use_check_output=True,
            ssh_identity=ssh_identity,
        )
        for host_name, result in per_host(results):
            if result is None:
                WARN(f"Unable to validate Host: {host_name} kernel version")
            else:
                check_os_kernel(host_name, result)

    INFO("RUNNING WEB CONNECTIVITY TEST ON CLIENTS", check_id="client-web-connectivity")
    if len(ssh_cl_hosts) != 0:
        results = parallel_execution(
            ssh_cl_hosts,
            ['curl -sL -w "%{http_code}" "http://get.weka.io" -o /dev/null'],
            use_check_output=True,
            ssh_identity=ssh_identity,
        )
        for host_name, result in per_host(results):
            if result is None:
                WARN(f"Unable to perform web connectivity check on Host: {host_name}")

        client_web_test(results)
    else:
        GOOD(f"Skipping client checks, no online clients found")

    INFO("CHECKING TIME DIFFERENCE ON CLIENTS", check_id="client-time-difference")
    results = parallel_execution(
        ssh_cl_hosts,
        ["date --utc +%s"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            time_check(host_name, result)
        else:
            WARN(f"Unable to determine time on Host: {host_name}")

    INFO("CHECKING WEKA MOUNT POINTS ON CLIENTS", check_id="client-mount-points")
    results = parallel_execution(
        ssh_cl_hosts,
        ["sudo mountpoint -qd /weka/ | wc -l"],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            client_mount_check(host_name, result)
        else:
            WARN(f"Unable to determine wekafs mounts on client: {host_name}")

    INFO("CHECKING WEKA AGENT STATUS ON CLIENTS", check_id="client-agent-status")
    results = parallel_execution(
        ssh_cl_hosts,
        [r"""
        if sudo service weka-agent status > /dev/null 2>&1; then
            echo "running"
        else
            echo "not running"
        fi
        """],
        use_check_output=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is not None:
            weka_agent_check(host_name, result)
        else:
            WARN(f"Unable to determine WEKA agent status on Host: {host_name}")

    INFO("CHECKING WEKA CONTAINER STATUS ON CLIENTS", check_id="client-container-status")
    results = parallel_execution(
        ssh_cl_hosts,
        ["weka local ps -J"],
        use_check_output=False,
        use_json=True,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine Host: {host_name} weka container status")

    if results != []:
        weka_container_status(results, weka_version)

    INFO("CHECKING IOMMU STATUS ON CLIENTS", check_id="client-iommu")
    results = parallel_execution(
        ssh_cl_hosts,
        [
            """
            iommuclass=`ls /sys/class/iommu | wc -l`
            iommugroups=`ls /sys/kernel/iommu_groups | wc -l`
            if [ $iommuclass -eq "0" ] && [ $iommugroups -eq "0" ]; then
                exit 0
            else
                exit 1
            fi
            """
        ],
        use_check_output=False,
        use_json=False,
        ssh_identity=ssh_identity,
    )
    for host_name, result in per_host(results):
        if result is None:
            WARN(f"Unable to determine Host: {host_name} IOMMU status")
        elif result.returncode == 0:
            GOOD(f"IOMMU is not enabled on host: {host_name}")
        else:
            WARN(f"IOMMU is enabled on host: {host_name}")

    check_hugepage_max_map_count(ssh_cl_hosts, ssh_identity, target_version, "CLIENTS")


def cluster_summary():
    global num_good, num_warn, num_bad
    counts = (num_good, num_warn, num_bad)
    recorded = len(check_results)
    INFO("CLUSTER SUMMARY:", check_id="cluster-summary")
    GOOD(f"Total Checks Passed: {num_good}")
    WARN(f"Total Warnings: {num_warn}")
    BAD(f"Total Checks Failed: {num_bad}")
    # The summary lines are not checks; keep them out of the counts the exit code reads.
    num_good, num_warn, num_bad = counts
    del check_results[recorded:]


def write_json_results(path, target_version):
    # Written to a temporary file and renamed, so a run killed mid-write leaves the previous document, not half of one.
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w") as f:
        json.dump({
            "checker_version": pg_version,
            "completed": run_completed,
            "source_version": source_version,
            "target_version": target_version,
            "summary": {"pass": num_good, "warn": num_warn, "fail": num_bad},
            "checks": check_results,
        }, f, indent=2)
    os.replace(tmp_path, path)


def exit_on_signal(path, target_version):
    """atexit does not run on a signal, so write the results here, then exit as the signal would have."""
    def handler(signum, frame):
        try:
            write_json_results(path, target_version)
        finally:
            os._exit(128 + signum)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        # Keep an inherited SIG_IGN (nohup), or the run dies with its terminal.
        if signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, handler)


def finish():
    global run_completed
    run_completed = True
    create_tar_file(log_file_path, "./weka_upgrade_checker.tar.gz")
    # Warnings alone still exit 0, so a run can gate on the failures.
    sys.exit(1 if num_bad else 0)

def _in_version_ranges(version, ranges):
    """True if version falls in any {min, max} range: [min, max), or min's release line when max is empty."""
    for vrange in ranges:
        vmin = vrange.get("min")
        vmax = vrange.get("max")

        if vmax:
            min_ok = (not vmin) or V(version) >= V(vmin)
            max_ok = V(version) < V(vmax)
        else:
            # An open-ended range covers the rest of the line min names, i.e.
            # min minus its last component: 4.4.30+ means 4.4.x only, 4.0+ means 4.x.
            min_ok = V(version) >= V(vmin)
            line = V(vmin).release[:-1]
            max_ok = V(version).release[:len(line)] == line

        if min_ok and max_ok:
            return True
    return False


def check_known_issues(
    upgrade_hops,
    s3_enabled,
    weka_nfs,
    weka_smb,
    link_type,
    obj_store_enabled,
    multi_org,
):
    """
    Checks each version in the upgrade hops list against known issues,
    considering configured protocols, link type, version_from, and object store status.
    The upgrade map requires upgrade_path.json and the code traverses from bottom to top in the list or oldest to newest from that list.
    Once the upgrade path is determined, we check for any known issues outlined in known_issues.json.
    """
    try:
        with open(known_issues_file, "r") as file:
            known_issues = json.load(file)

        if not isinstance(known_issues, dict):
            WARN(f"Error: Invalid format in {known_issues_file}. Expected a dictionary.")
            return

        # Determine enabled protocols
        enabled_protocols = set()
        if s3_enabled:
            enabled_protocols.add("s3")
        if weka_nfs:
            enabled_protocols.add("nfs")
        if weka_smb:
            enabled_protocols.add("smb")

        for index, version in enumerate(upgrade_hops):
            if index != 0:
                found_issues = []  # reset per hop so reporting is per-version
                for key, issue in known_issues.items():
                    description = issue.get("description", "No description available.")
                    if issue.get("version_from"):
                        if V(version) <= V(issue['version_from']) and V(upgrade_hops[-1]) > V(issue['version_from']):
                            found_issues.append((key, description, issue.get("recommendation")))
                        continue

                    # source_versions ties an issue to the version a hop starts from. The checker runs once,
                    # before the first hop, so an intermediate version has to be matched here too.
                    source_ranges = issue.get("source_versions")
                    if source_ranges and not _in_version_ranges(upgrade_hops[index - 1], source_ranges):
                        continue
                    # A hop that lands on fixed_in's release line at or past it is the recommended route itself.
                    fixed_in = issue.get("fixed_in")
                    if fixed_in and _in_version_ranges(version, [{"min": fixed_in, "max": ""}]):
                        continue
                    if "affected_versions" in issue:
                        if not _in_version_ranges(version, issue["affected_versions"]):
                            continue
                    elif not source_ranges:
                        continue

                    related_protocols = set(issue.get("related_protocols", []))
                    related_link_types = set(issue.get("link_types", []))

                    if related_protocols and not (related_protocols & enabled_protocols):
                        continue
                    if related_link_types and link_type not in related_link_types:
                        continue
                    if issue.get("obj_store", False) and not obj_store_enabled:
                        continue
                    if issue.get("multi_org", False) and not multi_org:
                        continue

                    found_issues.append((key, description, issue.get("recommendation")))

                hop_kind = "target" if index == len(upgrade_hops) - 1 else "intermediate"
                if found_issues:
                    header = f"Known issues for {hop_kind} version {version}:"
                    print(f"\n{colors.WARNING}{header}{colors.ENDC}")
                    logging.warning(header)
                    for key, description, recommendation in found_issues:
                        ECHO(f"{key} {description}")
                        if recommendation:
                            rec_msg = f"Recommendation: {recommendation}"
                            print(f"{colors.OKPURPLE}{' ' * 12}{rec_msg}{colors.ENDC}")
                            logging.info(rec_msg)
                else:
                    no_issues_msg = f"No known issues for {hop_kind} version {version}."
                    print(f"{colors.OKCYAN}{no_issues_msg}{colors.ENDC}")
                    logging.info(no_issues_msg)

    except FileNotFoundError:
        WARN(f"Error: {known_issues_file} not found.")
    except json.JSONDecodeError:
        WARN(f"Error: {known_issues_file} contains invalid JSON.")


def _clean_version(version):
    # Strip hotfix/suffix (e.g. "5.1.0-hcfs") so packaging.version can parse it.
    return version.split("-")[0].strip()


def _is_44x(version):
    """True if version is a 4.4.x release."""
    try:
        return V("4.4.0") <= V(_clean_version(version)) < V("4.5.0")
    except InvalidVersion:
        return False


def _is_51_lt30(version):
    """True if version is a 5.1.x release with x < 30 (5.1.0 - 5.1.29)."""
    try:
        return V("5.1.0") <= V(_clean_version(version)) < V("5.1.30")
    except InvalidVersion:
        return False


def _same_release(a, b):
    """True if two version strings share the same Major.Minor.Patch, ignoring any
    build-number/hotfix metadata (mirrors SWVersion.StripMetadata().Equals())."""
    try:
        return V(_clean_version(str(a))).release[:3] == V(_clean_version(str(b))).release[:3]
    except (InvalidVersion, AttributeError):
        return False


def _fsck_path_applies(upgrade_hops):
    """
    The completed-FSCK check applies whenever the computed upgrade path contains
    both a 4.4.x release and a 5.1.x (x < 30) release -- i.e. the upgrade crosses
    the 4.4.x -> 5.1.x(<30) boundary, before which a clean FSCK must have completed
    since the last upgrade. Because customers may take a multi-hop upgrade
    (e.g. 4.2.x -> 4.4.x -> 5.1.x), we inspect every hop in the computed path, so the
    4.4.x release may be an intermediate hop rather than the current cluster version.
    """
    return any(_is_44x(hop) for hop in upgrade_hops) and any(
        _is_51_lt30(hop) for hop in upgrade_hops
    )


def report_intermediate_fsck_requirement(upgrade_hops, target_version):
    """
    When 4.4.x is an intermediate hop rather than the current cluster version, the
    live FSCK state we can read now belongs to the starting release, not the 4.4.x
    release the upgrade will pass through. The checker is not re-run after the
    intermediate upgrade, so we cannot verify it automatically - emit a failing
    message with the manual steps the customer must perform at the 4.4.x hop.
    """
    INFO("VERIFYING A CLEAN FSCK COMPLETED SINCE THE LAST UPGRADE", check_id="clean-fsck-intermediate-hop")
    intermediate = next((hop for hop in upgrade_hops if _is_44x(hop)), "4.4.x")
    BAD(
        f"This upgrade path reaches the {target_version} target through an intermediate "
        f"{intermediate} hop. The upgrade checker cannot verify the FSCK state of that "
        "intermediate release now and is not re-run automatically after the intermediate "
        f"upgrade. ACTION REQUIRED - after upgrading to {intermediate} and BEFORE upgrading "
        f"to {target_version}, confirm a clean FSCK has completed since that upgrade:\n"
        "    1. weka debug manhole --slot 0 get_completed_fsck_info\n"
        "    2. weka debug config show upgradeInfo.lastUpgradeTime.usecs\n"
        "    Proceed only if issuesCount == 0 AND the FSCK startTime.usecs is later than "
        "lastUpgradeTime.usecs (and lastUpgradeTime.usecs is not -1). Otherwise run a full "
        "FSCK and resolve all issues before continuing the upgrade."
    )


def check_completed_fsck(current_version):
    """
    Before a backend upgrade, confirm a clean FSCK has completed since the last
    upgrade. This mirrors WEKA's own verifyCleanFsckSinceLastUpgrade.

    The check is SKIPPED (PASS) when the cluster has never been through a real
    upgrade, because there is no upgrade boundary to anchor a FSCK against:
      - lastUpgradeTime.usecs == -1 (no prior upgrade recorded), OR
      - clusterInfo.initialSwVersion matches the current release. A fresh install
        still writes lastUpgradeTime (firstLeaderStepUpPostUpgrade fires on the
        first leader step-up), so lastUpgradeTime alone cannot distinguish a
        freshly-deployed cluster from an upgraded one -- initialSwVersion is the
        reliable discriminator. This is the "deployed straight onto 4.4.2x" case.

    Otherwise PASS only if both hold:
      - issuesCount == 0
      - the completed FSCK startTime is AFTER the last upgrade time
    Otherwise FAIL -- the upgrade must not be started until a clean FSCK is run.
    """
    INFO("VERIFYING A CLEAN FSCK COMPLETED SINCE THE LAST UPGRADE", check_id="clean-fsck-since-upgrade")

    try:
        fsck_raw = subprocess.check_output(
            ["weka", "debug", "manhole", "--slot", "0", "get_completed_fsck_info"],
            stderr=subprocess.STDOUT,
        )
        fsck_info = json.loads(fsck_raw.decode("utf-8").strip())
        # 4.x/5.x wrap each field in {"__unaligned_value": ...}; 6.x does not
        def _unwrap(v):
            return v["__unaligned_value"] if isinstance(v, dict) and "__unaligned_value" in v else v
        issues_count = _unwrap(fsck_info["issuesCount"])
        fsck_start_usecs = _unwrap(fsck_info["startTime"])["usecs"]
    except (subprocess.CalledProcessError, ValueError, json.JSONDecodeError, KeyError, TypeError) as e:
        WARN(
            f"Unable to retrieve completed FSCK info ({e}); cannot confirm a clean FSCK "
            "ran since the last upgrade. Verify manually before upgrading."
        )
        return

    try:
        last_upgrade_usecs = json.loads(
            subprocess.check_output(
                ["weka", "debug", "config", "show", "upgradeInfo.lastUpgradeTime.usecs", "-J"]
            )
        )
    except (subprocess.CalledProcessError, ValueError, json.JSONDecodeError) as e:
        WARN(
            f"Unable to retrieve last upgrade time ({e}); verify a clean FSCK ran since "
            "the last upgrade manually before upgrading."
        )
        return

    # PASS: no prior upgrade recorded -- nothing to anchor a FSCK against.
    if last_upgrade_usecs == -1:
        GOOD(
            "Cluster has never been upgraded (lastUpgradeTime == -1); a clean FSCK "
            "since the last upgrade is not required"
        )
        return

    # PASS: fresh install still on its originally-deployed version (e.g. a cluster
    # deployed straight onto 4.4.2x). initialSwVersion is the reliable discriminator
    # because a fresh install still writes lastUpgradeTime.
    try:
        initial_sw_version = json.loads(
            subprocess.check_output(
                ["weka", "debug", "config", "show", "clusterInfo.initialSwVersion", "-J"]
            )
        )
    except (subprocess.CalledProcessError, ValueError, json.JSONDecodeError):
        initial_sw_version = None  # older clusters may lack the key; fall through

    if initial_sw_version and _same_release(initial_sw_version, current_version):
        GOOD(
            f"Cluster was deployed on {current_version} and has never been upgraded "
            f"(initialSwVersion {initial_sw_version} matches the current release); a clean "
            "FSCK since the last upgrade is not required"
        )
        return

    if issues_count == 0 and fsck_start_usecs > last_upgrade_usecs:
        GOOD("A clean FSCK (0 issues) completed after the last upgrade")
    else:
        reasons = []
        if issues_count != 0:
            reasons.append(f"FSCK reported {issues_count} issue(s)")
        if fsck_start_usecs <= last_upgrade_usecs:
            reasons.append("the last completed FSCK predates the last upgrade")
        BAD(
            "A clean FSCK has NOT completed since the last upgrade - DO NOT start the upgrade. "
            f"Reason(s): {'; '.join(reasons)}. Run a full FSCK and resolve all issues before upgrading."
        )


def check_mixed_accepted_versions():
    """
    Before upgrading to 5.1.0+, clusterInfo.acceptedVersionsPerType must not
    carry a non-empty MIXED entry. A populated MIXED list indicates the cluster
    still has mixed-mode containers and must not be upgraded. See WEKAPP-638315.

    PASS when: the config member does not exist (older versions predate it),
    no MIXED key, or MIXED is an empty list.
    FAIL when: MIXED is present and non-empty.
    """
    INFO("VERIFYING NO MIXED ACCEPTED VERSIONS", check_id="mixed-accepted-versions")
    result = subprocess.run(
        ["weka", "debug", "config", "show",
         "clusterInfo.acceptedVersionsPerType", "-J"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace").strip()
        # Older versions predate this config member; its absence is permissible
        # and treated the same as an empty/absent MIXED entry.
        if "does not have a member named acceptedVersionsPerType" in err:
            GOOD("Cluster version predates clusterInfo.acceptedVersionsPerType; "
                 "no MIXED entry possible")
        else:
            WARN(f"Unable to retrieve clusterInfo.acceptedVersionsPerType ({err or result.returncode}); "
                 "verify manually that there is no non-empty MIXED entry before upgrading.")
        return

    try:
        accepted = json.loads(result.stdout)
    except (ValueError, json.JSONDecodeError) as e:
        WARN(f"Unable to parse clusterInfo.acceptedVersionsPerType ({e}); "
             "verify manually that there is no non-empty MIXED entry before upgrading.")
        return

    mixed = accepted.get("MIXED") if isinstance(accepted, dict) else None
    if not mixed:
        GOOD("No MIXED accepted-versions entry (or it is empty)")
    else:
        BAD("clusterInfo.acceptedVersionsPerType has a non-empty MIXED entry "
            f"({', '.join(map(str, mixed))}) - DO NOT start the upgrade. This "
            "indicates the cluster still has mixed-mode containers. Resolve "
            "before upgrading. See WEKAPP-638315.")


def target_version_check(
    weka_version,
    target_version,
    upgrade_path,
    s3_enabled,
    weka_nfs,
    weka_smb,
    link_type,
    obj_store_enabled,
    multi_org,
):
    INFO("VALIDATING UPGRADE PATH AND KNOWN ISSUES", check_id="upgrade-path-known-issues")

    def load_upgrade_map(upgrade_path):
        try:
            with open(upgrade_path, "r") as f:
                upgrade_map = json.load(f)
            # Validate the structure of upgrade_map
            for ver, rule in upgrade_map.items():
                if not isinstance(rule, dict):
                    WARN(f"Invalid entry in upgrade_map for version {ver}: not a dict")
                    continue
                # min is REQUIRED and must be a non-empty list
                if "min" not in rule or not isinstance(rule["min"], list) or not rule["min"]:
                    WARN(f"Invalid entry in upgrade_map for version {ver}: missing or empty 'min' list")
                    continue
                # Validate each min version is parseable
                for min_str in rule["min"]:
                    if not isinstance(min_str, str) or not min_str.strip():
                        WARN(f"Invalid entry in upgrade_map for version {ver}: empty/non-string in 'min'")
                        continue
                    min_v = parse_version(min_str)
                    if not min_v:
                        WARN(f"Invalid entry in upgrade_map for version {ver}: cannot parse min '{min_str}'")
                # Parse the target version
                ver_v = parse_version(ver)
                if not ver_v:
                    WARN(f"Invalid entry in upgrade_map for version {ver}: cannot parse version key")
                    continue
            return upgrade_map
        except FileNotFoundError:
            WARN(f"Error: Upgrade path file '{upgrade_path}' not found.")
            return {}
        except json.JSONDecodeError:
            WARN(f"Error: Failed to parse JSON file '{upgrade_path}'.")
            return {}
        except ValueError as e:
            WARN(f"Error in upgrade map: {e}")
            return {}

    def parse_version(version):
        if not version or not isinstance(version, str) or version.strip() == "":
            return None
        try:
            return V(version.strip())
        except Exception:
            return None

    def find_upgrade_path(weka_version, target_version, upgrade_map):
        """
        Find a valid upgrade path from weka_version to target_version using upgrade_map.
        Uses cost-based search:
          - Same-major hops cost 1, cross-major hops cost 2.
          - Within equal cost, more same-major hops are preferred.
          - Within equal cost and same-major hops, higher intermediates are preferred, hop by hop.
        Min/max rules are filtered to only compare versions matching the current version's major.
        """
        weka_version = weka_version.strip()
        target_version = target_version.strip()

        # Pre-parse upgrade_map keys for efficiency
        parsed_versions = {}
        for pver in upgrade_map:
            try:
                parsed_versions[pver] = parse_version(pver)
            except Exception:
                WARN(f"Cannot parse version key '{pver}' in upgrade_map")
                parsed_versions[pver] = None

        def same_major(v1, v2):
            try:
                return v1.split(".")[0] == v2.split(".")[0]
            except Exception:
                return False

        def version_sort_key(ver):
            """Return a fixed-length 4-tuple of ints for a version string."""
            v = parsed_versions.get(ver)
            if v is None:
                return (0, 0, 0, 0)
            parts = list(v.release)
            while len(parts) < 4:
                parts.append(0)
            return tuple(parts[:4])

        heap = [(0, 0, (), [weka_version])]  # (cost, neg_same_major, neg_intermediates, path)
        visited = set()

        while heap:
            cost, neg_same, neg_max, path = heapq.heappop(heap)
            current = path[-1]

            if current == target_version:
                return path

            if current in visited:
                continue
            visited.add(current)

            current_v = parse_version(current)
            current_major = current.split(".")[0]

            for ver, rule in upgrade_map.items():
                if ver in visited:
                    continue
                ver_v = parsed_versions.get(ver)
                if ver_v is None:
                    continue
                if ver_v <= current_v:
                    continue
                # Filter min entries to only those matching current version's major
                min_list = rule.get("min", [])
                min_list_parsed = [(m, parsed_versions.get(m) or parse_version(m)) for m in min_list]
                min_list_parsed = [v for m, v in min_list_parsed if m.split(".")[0] == current_major and v is not None]
                if not min_list_parsed:
                    continue
                if not any(current_v >= m for m in min_list_parsed):
                    continue
                # Filter max entries to only those matching current version's major
                max_list = rule.get("max", [])
                max_list_parsed = [(m, parsed_versions.get(m) or parse_version(m)) for m in max_list]
                max_list_parsed = [v for m, v in max_list_parsed if m.split(".")[0] == current_major and v is not None]
                if max_list_parsed and any(current_v > m for m in max_list_parsed):
                    continue
                hop_cost = 1 if same_major(ver, current) else 2
                new_cost = cost + hop_cost
                new_neg_same = neg_same - (1 if same_major(ver, current) else 0)
                # Tiebreak on every intermediate (any major), hop by hop, preferring the highest;
                # otherwise ties fall through to a string compare of the path and pick the lowest.
                if ver == target_version:
                    new_neg_max = neg_max
                else:
                    new_neg_max = neg_max + (tuple(-x for x in version_sort_key(ver)),)
                heapq.heappush(heap, (new_cost, new_neg_same, new_neg_max, path + [ver]))

        WARN(f"Could not reach target version {target_version} from {weka_version}")
        return []

    try:
        upgrade_map = load_upgrade_map(upgrade_path)
        if not upgrade_map:
            WARN("Invalid or empty upgrade map. Ensure upgrade_path.json exists and is not empty.")
            return
        upgrade_hops = find_upgrade_path(weka_version, target_version, upgrade_map)
        if upgrade_hops:  # Only proceed if a valid path exists
            total_hops = len(upgrade_hops) - 1
            if total_hops == 1:
                total_hops = "Direct path upgrade"
            hops_msg = f"Total upgrade hops: {total_hops}"
            path_msg = f"Upgrade path: {' --> '.join(upgrade_hops)}"
            print(f"{colors.OKCYAN}{hops_msg}{colors.ENDC}")
            print(f"{colors.OKCYAN}{path_msg}{colors.ENDC}\n")
            logging.info(hops_msg)
            logging.info(path_msg)
            ECHO(' --> '.join(upgrade_hops))
            # Check for known issues with protocol filtering
            check_known_issues(
                upgrade_hops,
                s3_enabled,
                weka_nfs,
                weka_smb,
                link_type,
                obj_store_enabled,
                multi_org,
            )

            # Added 2026-06-01
            # Paths crossing the 4.4.x -> 5.1.x(<30) boundary (a 4.4.x and a
            # 5.1.x where x < 30 release both appear in the hops) must confirm a clean
            # FSCK completed since the last upgrade before starting a backend upgrade.
            # The live FSCK state only reflects the current cluster version, so we can
            # verify it directly only when the cluster is already on 4.4.x. When 4.4.x
            # is an intermediate hop, the checker won't be re-run at that point, so we
            # emit a failing message with manual steps instead.
            if _fsck_path_applies(upgrade_hops):
                if _is_44x(weka_version):
                    check_completed_fsck(weka_version)
                else:
                    report_intermediate_fsck_requirement(upgrade_hops, target_version)
    except (FileNotFoundError, ValueError) as e:
        WARN(f"Error: {e}")


def main():
    if "--dude" in sys.argv[1:]:
        print(_paint(_seq(_GLYPHS)))
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description="WEKA Upgrade Checker",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument(
        "-b",
        "--check-specific-backend-hosts",
        dest="check_specific_backend_hosts",
        nargs="+",
        default=False,
        help="Provide one or more IPs or FQDNs of hosts to check, separated by spaces.",
    )
    parser.add_argument(
        "-d",
        "--cluster-checks-only",
        dest="cluster_checks_only",
        action="store_true",
        help="Perform only cluster checks, skipping all other checks.",
    )
    parser.add_argument(
        "-c",
        "--skip-client-checks",
        dest="skip_client_checks",
        action="store_true",
        default=True,
        help="Skip all client checks (default behavior). Use -a to include client checks.",
    )
    parser.add_argument(
        "-a",
        "--run-all-checks",
        dest="run_all_checks",
        action="store_true",
        help="Run checks on the entire cluster, including backend hosts and client hosts.",
    )
    parser.add_argument(
        "-i", "--ssh_identity", default=None, help="Path to identity file for SSH."
    )
    parser.add_argument(
        "-v",
        "--version",
        action="store_true",
        help="Show WEKA Upgrade Checker version info.",
    )
    parser.add_argument(
        "-t",
        "--target-version",
        type=str,
        help="Specify the target version for upgrade path calculation.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        metavar="FILE",
        default=None,
        help="Write the result of every check to FILE as JSON.",
    )
    parser.add_argument("--dude", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.version:
        print("WEKA upgrade checker version: %s" % pg_version)
        sys.exit(0)

    # A usage error leaves an existing --json file as it was, as --version does.
    if not args.target_version:
        parser.error("--target-version is required.")

    global json_output_path
    json_output_path = args.json_output
    if json_output_path:
        # Early failures exit from inside the checks, so the file is written on every exit, not from finish().
        # An incomplete document replaces an old one first, before anything can exit: an earlier run's pass is
        # never read as this one's, and a run killed with SIGKILL still leaves a file that says it did not finish.
        write_json_results(json_output_path, args.target_version)
        atexit.register(write_json_results, json_output_path, args.target_version)
        exit_on_signal(json_output_path, args.target_version)

    check_pg_version()

    ssh_identity = args.ssh_identity or None

    INFO("VALIDATING TARGET VERSION", check_id="target-version")
    try:
        with open(_UPGRADE_PATH_FILE, "r") as f:
            upgrade_map = json.load(f)
        if args.target_version not in upgrade_map:
            BAD(f"Target version {args.target_version} is not a valid upgrade target. Check upgrade_path.json for valid versions.")
            sys.exit(1)
    except FileNotFoundError:
        WARN("upgrade_path.json not found; skipping pre-flight version validation.")
    except json.JSONDecodeError:
        WARN("Failed to parse upgrade_path.json; skipping pre-flight version validation.")

    if args.run_all_checks:
        r = weka_cluster_checks(target_version=args.target_version)
        backend_host_checks(
            r.backend_hosts,
            r.ssh_bk_hosts,
            r.weka_version,
            r.backend_ips,
            ssh_identity,
            r.s3_status,
            args.target_version,
            r.good_nfs_hosts,
            r.multi_org,
        )
        client_hosts_checks(r.weka_version, r.ssh_cl_hosts, ssh_identity, target_version=args.target_version)
        if args.target_version:
            target_version_check(
                r.weka_version,
                args.target_version,
                _UPGRADE_PATH_FILE,
                r.s3_status,
                weka_nfs,
                weka_smb,
                r.link_type,
                r.obj_store_enabled,
                r.multi_org
            )
        cluster_summary()
        INFO(f"Cluster upgrade checks complete!")
        finish()

    elif args.cluster_checks_only:
        weka_cluster_checks(
            target_version=args.target_version
        )
        cluster_summary()
        INFO(f"Cluster upgrade checks complete!")
        finish()

    elif args.check_specific_backend_hosts:
        r = weka_cluster_checks(target_version=args.target_version)
        backend_host_checks(
            r.backend_hosts,
            args.check_specific_backend_hosts,
            r.weka_version,
            r.backend_ips,
            ssh_identity,
            r.s3_status,
            args.target_version,
            r.good_nfs_hosts,
            r.multi_org,
        )
        cluster_summary()
        INFO(f"Cluster upgrade checks complete!")
        finish()

    elif args.skip_client_checks:
        r = weka_cluster_checks(target_version=args.target_version)
        backend_host_checks(
            r.backend_hosts,
            r.ssh_bk_hosts,
            r.weka_version,
            r.backend_ips,
            ssh_identity,
            r.s3_status,
            args.target_version,
            r.good_nfs_hosts,
            r.multi_org,
        )
        if args.target_version:
            target_version_check(
                r.weka_version,
                args.target_version,
                _UPGRADE_PATH_FILE,
                r.s3_status,
                weka_nfs,
                weka_smb,
                r.link_type,
                r.obj_store_enabled,
                r.multi_org
            )
        cluster_summary()
        INFO(f"Cluster upgrade checks complete!")
        finish()


if __name__ == "__main__":
    main()


