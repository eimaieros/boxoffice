"""Hold the README to the number of tests that actually ran.

The README states the count three times: in the badge's alt text, in the
badge's URL, and in the Tests section. A number typed into prose is a
measurement with no instrument behind it, and in the other repositories those
numbers drifted within weeks. This reads the count pytest printed, so the
number in the README is the one a run produced, not one recounted here.

    pytest -q | tee /tmp/pytest.txt
    python tools/contagem.py /tmp/pytest.txt          # fails if they differ
    python tools/contagem.py /tmp/pytest.txt --fix    # rewrites the README
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

README = Path(__file__).resolve().parents[1] / "README.md"

CLAIMS = [
    ("badge alt text", re.compile(r"!\[(\d+) tests\]")),
    ("badge URL", re.compile(r"badge/tests-(\d+)-")),
    ("Tests section", re.compile(r"^(\d+) tests, all against PostgreSQL", re.MULTILINE)),
]


def ran(pytest_output: str) -> int:
    # Strip colour codes first: if the runner decides to colour its output, the
    # escape sequences land in the middle of the number.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", pytest_output)
    if re.search(r"\d+ (failed|error)", plain):
        raise SystemExit("contagem: the run had failures; fix those before counting.")
    found = re.findall(r"(\d+) passed", plain)
    if not found:
        raise SystemExit("contagem: no 'N passed' line in the pytest output.")
    return int(found[-1])


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    fix = "--fix" in argv
    if len(args) != 1:
        print(__doc__)
        return 2
    real = ran(Path(args[0]).read_text(encoding="utf-8"))
    text = README.read_text(encoding="utf-8")

    wrong = []
    for name, pattern in CLAIMS:
        match = pattern.search(text)
        if match is None:
            raise SystemExit(f"contagem: the README no longer has the {name}.")
        if int(match.group(1)) != real:
            wrong.append((name, match))

    if not wrong:
        print(f"contagem: {real} tests, and the README says the same in {len(CLAIMS)} places.")
        return 0
    if not fix:
        for name, match in wrong:
            print(f"contagem: the {name} says {match.group(1)}; {real} ran.")
        print("contagem: python tools/contagem.py <pytest output> --fix")
        return 1
    # Back to front, so each replacement leaves the earlier offsets valid.
    for name, match in sorted(wrong, key=lambda w: w[1].start(1), reverse=True):
        text = text[: match.start(1)] + str(real) + text[match.end(1) :]
        print(f"contagem: {name}: {match.group(1)} -> {real}")
    README.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
