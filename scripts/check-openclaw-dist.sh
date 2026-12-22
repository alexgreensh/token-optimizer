#!/usr/bin/env bash
# check-openclaw-dist.sh
#
# openclaw/dist is committed and is what installs run. This compiles openclaw/src into a
# temporary folder and fails if any file in openclaw/dist differs, is missing or is left over.
# Called by CI (.github/workflows/tests.yml, openclaw-native). Changes nothing in the tree.
# Needs the compiler from the lock file: cd openclaw && npm ci --ignore-scripts
set -euo pipefail

OPENCLAW="$(cd "$(dirname "${BASH_SOURCE[0]}")/../openclaw" && pwd)"
TSC="${OPENCLAW}/node_modules/typescript/bin/tsc"
if [ ! -f "${TSC}" ]; then
  echo "ERROR: cannot check openclaw/dist, no compiler. Run: cd openclaw && npm ci --ignore-scripts" >&2
  exit 2
fi
want="$(node -p 'require(process.argv[1]).packages["node_modules/typescript"].version' "${OPENCLAW}/package-lock.json")"
have="$(node -p 'require(process.argv[1]).version' "${OPENCLAW}/node_modules/typescript/package.json")"
if [ "${want}" != "${have}" ]; then
  echo "ERROR: TypeScript ${have} is installed, the lock file says ${want}." >&2
  exit 2
fi

# Next to dist, so the source paths inside the .map files come out the same.
FRESH="$(mktemp -d "${OPENCLAW}/.dist-check.XXXXXX")"
trap 'rm -rf "${FRESH}"' EXIT
node "${TSC}" -p "${OPENCLAW}" --outDir "${FRESH}"

if ! diff -rq "${FRESH}" "${OPENCLAW}/dist" >&2; then
  echo "ERROR: openclaw/dist does not match openclaw/src. Run: cd openclaw && rm -rf dist && npm run build" >&2
  exit 1
fi
echo "openclaw/dist OK: every file matches a fresh build of openclaw/src"
