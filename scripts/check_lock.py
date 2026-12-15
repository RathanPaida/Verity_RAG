"""Fail when requirements.txt asks for something requirements.lock does not pin (someone forgot `make lock`)."""
import re
import sys
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    pinned = {canonicalize_name(n): v for n, v in re.findall(r"^([A-Za-z0-9._-]+)==([^\s\\;]+)", lock, re.M)}
    problems = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if not (line := line.split("#")[0].strip()):
            continue
        req = Requirement(line)
        version = pinned.get(canonicalize_name(req.name))
        if version is None:
            problems.append(f"{req.name} is not locked")
        elif not req.specifier.contains(version, prereleases=True):
            problems.append(f"{req.name}=={version} does not satisfy {req.specifier}")
    if problems:
        sys.exit("requirements.lock is out of date, run `make lock`:\n  " + "\n  ".join(problems))
    print(f"requirements.lock covers requirements.txt ({len(pinned)} packages pinned)")


if __name__ == "__main__":
    main()
