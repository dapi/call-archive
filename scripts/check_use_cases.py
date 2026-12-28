"""Match the published use-case index to actual, successful pytest results."""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

root = Path("memory-bank/use-cases")
index = (root / "README.md").read_text()
cases = {}
for path in root.glob("UC-*.md"):
    _, number, slug = path.stem.split("-", 2)
    if not re.fullmatch(r"[0-9]{3}", number) or number in cases:
        raise SystemExit(f"Duplicate or invalid ID: {path}")
    name = f"test_uc_{number}_{slug.replace('-', '_')}"
    if f"]({path.name})" not in index or f"`{name}`" not in path.read_text():
        raise SystemExit(f"Missing index entry or test reference: {path}")
    cases[number] = name

tests = set()
for case in ET.parse(sys.argv[1]).iter("testcase"):
    if not case.get("classname", "").endswith("test_use_cases"):
        continue
    if any(case.find(status) is not None for status in ("skipped", "failure", "error")):
        raise SystemExit(f"Use case did not pass: {case.attrib['name']}")
    tests.add(case.attrib["name"])

mismatch = set(cases.values()) ^ tests
if not cases or mismatch:
    raise SystemExit(f"Expected matching, nonempty scenario and test sets. Difference: {mismatch}")
print(f"{len(tests)} documented use cases passed")
