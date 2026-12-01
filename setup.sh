#!/bin/bash
# Run after clone or submodule update
cd "$(dirname "$0")"
git config core.hooksPath .githooks
git submodule sync --recursive -q  # pick up .gitmodules URL changes (e.g. a switch to a fork)
git submodule update --init --recursive
git submodule foreach 'git fetch --quiet'
# Reattach submodules to their configured branch (avoid detached HEAD)
# Only reattaches if the branch tip matches the checked-out commit
# (Third-party code under mcp/ stays on the reviewed, pinned commit.)
git submodule foreach '
  case $sm_path in mcp/*) exit 0;; esac
  branch=$(git config -f $toplevel/.gitmodules submodule.$name.branch || echo main)
  pinned=$(git rev-parse HEAD)
  local_ref=$(git rev-parse --verify -q "refs/heads/$branch" || echo none)
  if [ "$local_ref" = "none" ]; then
    # No local branch yet — create it at the pinned commit
    git switch -c $branch 2>/dev/null
  elif [ "$local_ref" = "$pinned" ]; then
    # Already matches — just switch
    git switch $branch 2>/dev/null
  elif git merge-base --is-ancestor $pinned $local_ref 2>/dev/null; then
    # Local branch is ahead of pinned (has unpushed commits) — keep it, just switch
    git switch $branch 2>/dev/null
  elif git merge-base --is-ancestor $local_ref $pinned 2>/dev/null; then
    # Local branch is behind pinned — fast-forward to pinned commit
    git switch $branch 2>/dev/null
    git merge --ff-only $pinned 2>/dev/null
  else
    echo "WARNING: $name local $branch (${local_ref:0:12}) has diverged from pinned (${pinned:0:12}) — staying detached"
  fi
'
(cd packages/pi-amplike && npm install)
(cd packages/chrome-cdp-skill && npm install)
(cd packages/pi-sub && npm ci)
# Alza MCP (mcp.json, behind mcp/lazy-mcp.py): no install scripts; build + curl_cffi sidecar venv by hand.
# Chromium headless-shell is fetched by the server on first browser-backed call.
if [ "$(git -C mcp/alza-mcp-community rev-parse HEAD)" != "$(git rev-parse HEAD:mcp/alza-mcp-community)" ]; then
  echo "ERROR: mcp/alza-mcp-community is not at the pinned commit; not building it" >&2
else
(cd mcp/alza-mcp-community && npm ci --ignore-scripts && npm run build &&
  { [ -x .venv-cf/bin/python ] || uv venv .venv-cf; } &&
  uv pip install --python .venv-cf/bin/python 'curl_cffi>=0.16,<0.17')
fi
