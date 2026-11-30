import os, tomllib
from pathlib import Path
p = tomllib.loads(Path("pyproject.toml").read_text())["project"]
expected = os.environ["EXPECTED_VERSION"]
if p["name"] != "umanaged-agents-py" or p["version"] != expected:
    raise SystemExit(f"Package/version mismatch: {p['name']} {p['version']}; expected {expected}")
print(f"Building {p['name']}=={p['version']}")
