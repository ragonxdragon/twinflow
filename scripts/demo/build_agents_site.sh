#!/bin/sh
# Build the shift desk, the open agentic website next to the hosted replay.
#
#   just agents-site            writes site/agents
#   sh scripts/demo/build_agents_site.sh OUT
#
# The page's own files live in web/agents. The browser runtime and the build
# script come from the Open Agentic Web reference repository at one pinned
# commit, fetched here rather than committed, so this repository's gates read
# only what this repository wrote. A different commit is a reviewed change to
# AGENTIC_WEB_COMMIT, never a moving branch.
#
# The build writes the network file, the bridge files, and the discovery files
# from the HOCON and the manifest, then runs the page's Node tests. Nothing it
# writes is committed.
set -eu

AGENTIC_WEB_REPO="https://github.com/cognizant-ai-labs/agentic-web"
AGENTIC_WEB_COMMIT="4eff5fcebd44f65deb901a2056e8b8ba9fbe1385"
SKILL="skills/agentify-website"

out="${1:-site/agents}"
root=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

git -C "$work" init --quiet upstream
git -C "$work/upstream" fetch --quiet --depth 1 "$AGENTIC_WEB_REPO" "$AGENTIC_WEB_COMMIT"
git -C "$work/upstream" -c advice.detachedHead=false checkout --quiet FETCH_HEAD
fetched=$(git -C "$work/upstream" rev-parse HEAD)
if [ "$fetched" != "$AGENTIC_WEB_COMMIT" ]; then
    echo "fetched $fetched, not the pinned $AGENTIC_WEB_COMMIT" >&2
    exit 1
fi
skill="$work/upstream/$SKILL"

if [ -e "$out" ] && [ -n "$(ls -A "$out")" ]; then
    echo "$out is not empty; remove it or name another directory" >&2
    exit 1
fi
mkdir -p "$out"
cp -R "$root/web/agents/." "$out/"
cp -R "$skill/runtime" "$out/runtime"

node "$skill/scripts/build_network.mjs" "$out/twinflow_shift_desk.hocon" --manifest "$out/agent-manifest.json"
node "$skill/scripts/build_network.mjs" "$out/twinflow_shift_desk.hocon" --manifest "$out/agent-manifest.json" --check
node --test "$out/tests/*.test.mjs"

# The tests are not part of the published site.
rm -r "$out/tests"
