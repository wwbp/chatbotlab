#!/usr/bin/env bash
# Install apt packages, with retries: apt-install.sh <packages...>
#
# `apt-get update` sometimes gets a half-synced mirror and still exits 0.
# The install then fails with "Unable to locate package". So each attempt
# runs the update and the install together.
# Check: bash .github/scripts/test-apt-install.sh
set -u
attempts=4
for attempt in $(seq 1 "$attempts"); do
  if sudo apt-get update -q && sudo apt-get install -y "$@"; then
    exit 0
  fi
  echo "apt-install: attempt $attempt of $attempts failed" >&2
  [ "$attempt" -lt "$attempts" ] && sleep "${APT_RETRY_SLEEP:-15}"
done
exit 1
