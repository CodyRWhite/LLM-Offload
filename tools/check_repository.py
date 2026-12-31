#!/usr/bin/env python3
"""Checks the files that git tracks: nothing private, and nothing broken. Prints each problem; exits 1 if there is one."""
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

PRIVATE = (".env", ".env.*", "*.pem", "*.pfx", "*.key", "*.local.*", "*.tfstate", "*.tfstate.*")
ALLOWED_NAMES = (".env.example",)
LINK = re.compile(r"\]\(([^)\s]+)\)|(?:src|href)=\"([^\"]+)\"")
CODE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)


def tracked(root):
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    return [name for name in listed.decode().split("\0") if name]


def problems(root, names):
    root = Path(root)
    for name in names:
        path = root / name
        if path.name not in ALLOWED_NAMES and any(fnmatch.fnmatch(path.name.lower(), p) for p in PRIVATE):
            yield f"{name}: files of this kind hold secrets, state or local settings"
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text("utf-8-sig")
        except UnicodeDecodeError:
            continue
        if path.suffix == ".json":
            try:
                json.loads(text)
            except ValueError as error:
                yield f"{name}: not valid JSON ({error})"
        if path.suffix == ".md":
            for match in LINK.finditer(CODE.sub("", text)):
                target = (match[1] or match[2]).split("#")[0]
                if target and not re.match(r"[a-z][a-z0-9+.-]*:", target) and not (path.parent / target).exists():
                    yield f"{name}: the link to {target} leads nowhere"


def main():
    root = Path(__file__).resolve().parent.parent
    names = tracked(root)
    found = list(problems(root, names))
    print("\n".join(found) if found else f"{len(names)} files checked, no problems")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
