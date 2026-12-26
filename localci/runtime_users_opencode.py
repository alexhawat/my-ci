#!/usr/bin/env python3
"""Route the native review harness through the same loopback bridge as lane fixes."""

import json
import os
import sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    os.execv("/usr/local/bin/opencode", ["opencode", "--version"])

raw = os.environ.get("OPENCODE_CONFIG_CONTENT")
if not raw:
    sys.exit("Isolated review requires mergeCraft to supply OPENCODE_CONFIG_CONTENT")
config = json.loads(raw)
providers = config.setdefault("provider", {})
for name, url in json.loads(Path("/control/endpoints.json").read_text()).items():
    options = providers.setdefault(name, {}).setdefault("options", {})
    options.update(baseURL=url, apiKey="worker-relay")
os.environ["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
os.execv("/usr/local/bin/opencode", ["opencode", *sys.argv[1:]])
