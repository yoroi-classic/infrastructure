#!/usr/bin/env python3
"""Validate gateway proxy configuration without printing pod environment values."""
import argparse
import json
import sys
from helmfile_config import validate_gateway

parser = argparse.ArgumentParser()
parser.add_argument("--require-labels", help="comma-separated key=value labels every pod must carry")
options = parser.parse_args()
try:
    required = None
    if options.require_labels is not None:
        required = dict(item.split("=", 1) for item in options.require_labels.split(",") if item)
        if not required:
            raise ValueError("--require-labels needs at least one key=value label")
    validate_gateway(json.load(sys.stdin), required)
except (ValueError, KeyError, TypeError) as error:
    raise SystemExit("Kong prerequisite failed: " + str(error)) from error
print("Kong gateway proxy prerequisites verified")
