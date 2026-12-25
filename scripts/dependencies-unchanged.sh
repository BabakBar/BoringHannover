#!/usr/bin/env bash
# Exits 0 only when the given paths provably match the base revision. Every
# other outcome (no base, a base that cannot be fetched, a diff, an error)
# means the caller's gate applies.
#
# An advisory against unchanged dependencies is already live, so failing this
# revision would hold back data and fixes without reducing exposure. The weekly
# Security Audit owns those findings; CI audits the revisions that change them.
# trivy-scan.sh asks the same about everything but the event data.
set -euo pipefail

base="${1:?Usage: dependencies-unchanged.sh <base-sha> <path>...}"
shift
[ "$#" -gt 0 ] || exit 1
[[ "${base}" =~ ^[0-9a-f]{40}$ && "${base}" =~ [1-9a-f] ]] || exit 1
git cat-file -e "${base}^{commit}" 2>/dev/null \
  || git fetch --quiet --no-tags --depth=1 origin "${base}" \
  || exit 1
git diff --quiet "${base}" HEAD -- "$@"
