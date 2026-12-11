#!/usr/bin/env bash
# Check apt-install.sh with a fake apt-get whose install fails $FAILS times.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
fake=$(mktemp -d)
trap 'rm -rf "$fake"' EXIT
printf '#!/bin/sh\nexec "$@"\n' > "$fake/sudo"
cat > "$fake/apt-get" <<'FAKE'
#!/bin/sh
echo "$1" >> "$CALLS"
[ "$1" = install ] || exit 0
[ "$(grep -c install "$CALLS")" -gt "$FAILS" ]
FAKE
chmod +x "$fake/sudo" "$fake/apt-get"
export PATH="$fake:$PATH" CALLS="$fake/calls" APT_RETRY_SLEEP=0

# Two bad installs, then a good one: exit 0, and an update before each install.
FAILS=2 bash "$here/apt-install.sh" some-package
[ "$(tr '\n' ' ' < "$CALLS")" = "update install update install update install " ]

# Always bad: must exit non-zero.
: > "$CALLS"
if FAILS=99 bash "$here/apt-install.sh" some-package; then
  echo "FAIL: apt-install.sh exited 0 though every install failed" >&2
  exit 1
fi
echo "apt-install checks passed"
