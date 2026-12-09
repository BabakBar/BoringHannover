"""Decide whether a dependency refresh needs review before it merges.

Review is required for a Python major, prerelease or downgrade, and in either
lockfile for a package that is new or now comes from a different source.
Prints true or false; the reasons go to stderr for the workflow log.
"""

import json
import re
import sys
import tomllib
from pathlib import Path

from packaging.version import InvalidVersion, Version


def _python_version_reason(name: str, old: set[str], version: object) -> str | None:
    if len(old) != 1 or not isinstance(version, str):
        return f"{name}: several versions locked"
    previous = next(iter(old))
    try:
        start, end = Version(previous), Version(version)
    except InvalidVersion:
        return f"{name}: unparseable version {previous} -> {version}"
    if end.is_prerelease or end.is_devrelease:
        return f"{name}: prerelease {version}"
    if end < start:
        return f"{name}: downgrade {previous} -> {version}"
    if end.epoch != start.epoch or end.major != start.major:
        return f"{name}: major {previous} -> {version}"
    if start.major == 0 and end.minor != start.minor:
        return f"{name}: 0.x minor {previous} -> {version}"
    return None


def python_review_reasons(before: str, after: str) -> list[str]:
    versions: dict[str, set[str]] = {}
    sources: dict[str, set[str]] = {}
    for package in tomllib.loads(before).get("package", []):
        name = package["name"]
        sources.setdefault(name, set()).add(json.dumps(package.get("source")))
        if "version" in package:
            versions.setdefault(name, set()).add(package["version"])
    reasons = []
    for package in tomllib.loads(after).get("package", []):
        name, version = package["name"], package.get("version")
        if name not in sources:
            reasons.append(f"{name}: new Python package")
            continue
        if json.dumps(package.get("source")) not in sources[name]:
            reasons.append(f"{name}: Python source changed")
            continue
        if name not in versions or version in versions[name]:
            continue
        reason = _python_version_reason(name, versions[name], version)
        if reason:
            reasons.append(reason)
    return reasons


def _bun_packages(text: str) -> dict[str, set[str]]:
    # bun.lock is JSON with trailing commas.
    lock = json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
    packages: dict[str, set[str]] = {}
    for entry in lock.get("packages", {}).values():
        ident = entry[0]
        name, spec = ident[: ident.index("@", 1)], ident[ident.index("@", 1) + 1 :]
        # A registry release is identified by its registry; anything else
        # (git, tarball, file) by its resolution without the commit or version.
        source = f"npm {entry[1]}" if spec[:1].isdigit() else spec.split("#")[0]
        packages.setdefault(name, set()).add(source)
    return packages


def bun_review_reasons(before: str, after: str) -> list[str]:
    old = _bun_packages(before)
    reasons = []
    for name, sources in sorted(_bun_packages(after).items()):
        if name not in old:
            reasons.append(f"{name}: new frontend package")
        elif not sources <= old[name]:
            reasons.append(f"{name}: frontend source changed")
    return reasons


if __name__ == "__main__":
    uv_before, uv_after, bun_before, bun_after = (
        Path(path).read_text() for path in sys.argv[1:5]
    )
    found = python_review_reasons(uv_before, uv_after) + bun_review_reasons(
        bun_before, bun_after
    )
    for line in found:
        print(f"needs review: {line}", file=sys.stderr)
    print(str(bool(found)).lower())
