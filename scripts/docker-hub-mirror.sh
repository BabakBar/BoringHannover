#!/usr/bin/env bash
# Pull Docker Hub images through Google's public mirror on a CI runner.
#
# The daemon tries mirror.gcr.io first and falls back to Docker Hub, so a
# Docker Hub outage or anonymous rate limit no longer fails CI, and a mirror
# miss costs one extra request. Image content is unchanged: references by
# digest (Trivy) resolve to the same digest through the mirror.
set -euo pipefail

mirror="https://mirror.gcr.io"
config=/etc/docker/daemon.json

current='{}'
if sudo test -s "${config}"; then
  current="$(sudo cat "${config}")"
fi
jq --arg mirror "${mirror}" '.["registry-mirrors"] = [$mirror]' <<< "${current}" \
  | sudo tee "${config}" > /dev/null
sudo systemctl restart docker

docker info --format '{{json .RegistryConfig.Mirrors}}' | jq -e --arg mirror "${mirror}/" 'index($mirror) != null' > /dev/null \
  || { echo "::error::Docker did not pick up the ${mirror} registry mirror" >&2; exit 1; }
echo "Docker Hub pulls go through ${mirror}"
