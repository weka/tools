#!/usr/bin/env python3
import sys

# Copies of the old checker read this line from here to decide whether they are the latest
# version; any value above theirs makes them report that they are out of date.
pg_version = "1.15.0"

sys.exit(
    "The WEKA upgrade checker moved to https://github.com/weka/weka_upgrade_checker\n"
    "and ships in the wekatools binary, which needs no Python on the host:\n\n"
    "  curl -LO https://github.com/weka/wekatools/releases/latest/download/wekatools-linux-x86_64\n"
    "  chmod +x wekatools-linux-x86_64\n"
    "  ./wekatools-linux-x86_64 upgrade-checker --help\n"
)
