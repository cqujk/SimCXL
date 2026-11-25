#!/usr/bin/env bash
# Build and execute the C++ unit tests enabled by the X86 configuration.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p output/validation
scons build/X86/unittests.opt --linker=lld -j"${JOBS:-3}" 2>&1 \
    | tee output/validation/cpp-units.log
python3 - <<'PY'
import json
from pathlib import Path
import xml.etree.ElementTree as ET

reports = sorted(Path('build/X86/unittests.opt').rglob('*.xml'))
if not reports:
    raise SystemExit('No C++ unit test reports were generated')
totals = dict(tests=0, failures=0, errors=0, disabled=0)
skipped = 0
executed = 0
passed = 0
for path in reports:
    root = ET.parse(path).getroot()
    for key in totals:
        totals[key] += int(root.get(key, 0))
    skipped += len(root.findall('.//testcase/skipped'))
    for case in root.findall('.//testcase'):
        executed += case.get('status') == 'run'
        passed += (
            case.get('status') == 'run'
            and case.get('result') == 'completed'
            and case.find('failure') is None
            and case.find('error') is None
        )
result = dict(reports=len(reports), executed=executed, passed=passed, skipped=skipped, **totals)
Path('output/validation/cpp-units.json').write_text(
    json.dumps(result, indent=2) + '\n'
)
print(json.dumps(result, sort_keys=True))
if totals['tests'] == 0 or totals['failures'] or totals['errors']:
    raise SystemExit('C++ unit test validation failed')
print('PASS: X86 C++ unit tests')
PY
