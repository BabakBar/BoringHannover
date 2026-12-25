#!/usr/bin/env bash
# Fail on fixable HIGH/CRITICAL vulnerabilities in container images.
#
# Usage: scripts/trivy-scan.sh <name>=<image-ref> [...]
#
# Every image is scanned before failing, so one run reports all findings.
# A finding exits 10, which no crash does (a Go panic exits 2); anything else
# non-zero means Trivy could not scan at all (bad reference, registry auth,
# network). Both fail, but they need different fixes, so they are reported
# separately. TRIVY_USERNAME/TRIVY_PASSWORD are passed through for private
# registry pulls.
#
# SCAN_BASE_<name> names a revision whose <name> image passed this gate. While
# nothing but web/output differs from it, findings only warn: the same code is
# already accepted, and failing would hold back event data without reducing
# exposure. Run from the repository root; without a base, findings fail.
#
# Trivy runs from its image pinned by digest: the trivy-action tags were
# force-pushed in a March 2026 supply-chain attack.
set -uo pipefail

TRIVY_IMAGE="aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"

# Suppressions (with owner and expiry) live in the repository's .trivyignore.
# Trivy runs in a container, so the file only applies when it is mounted.
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ignore_mount=()
ignore_flag=()
if [ -f "${root}/.trivyignore" ]; then
  ignore_mount=(-v "${root}/.trivyignore:/trivyignore:ro")
  ignore_flag=(--ignorefile /trivyignore)
fi

vulnerable=""
errored=""
for arg in "$@"; do
  name="${arg%%=*}"
  ref="${arg#*=}"
  rc=0
  # The default Google mirror can return blob 404s that prevent fallback.
  # Use the official registries directly, with ECR for transient GHCR failures.
  docker run --rm \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "${HOME}/.cache/trivy:/root/.cache/trivy" \
    ${ignore_mount[@]+"${ignore_mount[@]}"} \
    -e TRIVY_USERNAME -e TRIVY_PASSWORD \
    "${TRIVY_IMAGE}" \
    image --scanners vuln --severity HIGH,CRITICAL \
    --db-repository ghcr.io/aquasecurity/trivy-db:2 \
    --db-repository public.ecr.aws/aquasecurity/trivy-db:2 \
    ${ignore_flag[@]+"${ignore_flag[@]}"} \
    --ignore-unfixed --exit-code 10 --no-progress "${ref}" || rc=$?
  base="SCAN_BASE_${name}"
  base="${!base:-}"
  case "${rc}" in
    0) echo "${name}: clean (${ref})" ;;
    10)
      if [ -n "${base}" ] && bash "${root}/scripts/dependencies-unchanged.sh" \
        "${base}" ':/' ':(top,exclude)web/output'; then
        echo "::warning::HIGH/CRITICAL vulnerabilities in ${name}, not blocking: only web/output differs from ${base}"
      else
        vulnerable="${vulnerable} ${name}"
      fi
      ;;
    *) errored="${errored} ${name}" ;;
  esac
done

if [ -n "${errored}" ]; then
  echo "::error::Trivy could not scan (scanner error, not a finding):${errored}"
fi
if [ -n "${vulnerable}" ]; then
  echo "::error::HIGH/CRITICAL vulnerabilities found:${vulnerable}"
fi
[ -z "${errored}${vulnerable}" ]
