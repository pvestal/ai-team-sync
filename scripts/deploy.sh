#!/usr/bin/env bash
# Deploy ATS: stamp the commit into the package, install it, restart REST.
#
# The stamp is the point. pipx copies the source tree, so whatever is in
# _build_stamp.json at install time is what the installed copy will report
# forever after — which is how a client can ask "what revision are you" instead
# of inferring it from file timestamps.
set -euo pipefail
cd "$(dirname "$0")/.."

COMMIT="$(git rev-parse --short HEAD)"
# Deployment identity describes tracked source. Local worktree directories and
# other untracked operator files are not part of the installed package and must
# not make an exact committed build report itself as dirty.
DIRTY=false; [ -n "$(git status --porcelain --untracked-files=no)" ] && DIRTY=true
cat > src/ai_team_sync/_build_stamp.py <<PY
"""Generated at deploy time. Not source; see .gitignore."""
COMMIT = "${COMMIT}"
DIRTY = ${DIRTY^}
BUILT_AT = "$(date -Is)"
PY
echo "stamped ${COMMIT} (dirty=${DIRTY})"

# The operator command is part of this deployment, so install its optional
# Textual runtime as well as the core ATS package. Snapshot mode deliberately
# does not import Textual and therefore cannot prove the interactive TUI works.
pipx install --force '.[console]' >/dev/null

# The git hooks of governed repositories are part of this deployment too
# (#3913). Their runners exec whichever interpreter `ats hooks install` wrote
# into them, and where other OS accounts commit (the Echo service account
# cannot traverse ~/.local) that is a SHARED venv, a second install of this
# package. Until this step existed nothing refreshed it: on 2026-12-10 the
# commit guard in /opt/anime-studio and /opt/tower-echo-brain was a 2026-11-07
# build, a month behind the server, without the rules released in between.
# Every such install is brought to this commit and must report it.
# Which install a runner uses is decided by that interpreter's own sys.prefix
# (git_hook_install.runtime_kind), not by its resolved executable: every venv's
# bin/python resolves to the same base interpreter. Every runtime, the pipx one
# included, must then report this commit.
PIPX_PYTHON="${HOME}/.local/share/pipx/venvs/ai-team-sync/bin/python"
# The pipx install is checked on its own, whether or not any hook runner uses
# it: the hooks may all be on a shared venv, and then the list below never
# names it (confirmation bfb28337).
PIPX_GOT="$("${PIPX_PYTHON}" -c 'from ai_team_sync import build_info; print(build_info.identity("pipx")["commit"])')"
if [ "${PIPX_GOT}" != "${COMMIT}" ]; then
  echo "ERROR: the pipx install ${PIPX_PYTHON} reports build ${PIPX_GOT}, expected ${COMMIT}." >&2
  exit 1
fi
echo "pipx install -> ${PIPX_GOT}"
"${PIPX_PYTHON}" -m ai_team_sync.git_hook_install --runtimes | while IFS=$'\t' read -r HOOK_PYTHON USED_BY KIND; do
  [ -n "${HOOK_PYTHON}" ] || continue
  case "${KIND}" in
    same)
      echo "git-hook runtime ${HOOK_PYTHON} is the pipx install (${USED_BY})" ;;
    separate)
      "${HOOK_PYTHON}" -m pip install --quiet . >/dev/null
      "${HOOK_PYTHON}" -m pip install --quiet --force-reinstall --no-deps . >/dev/null ;;
    *)
      echo "ERROR: git hooks of ${USED_BY} run ${HOOK_PYTHON}, which cannot be executed (${KIND})." >&2
      echo "       Repair with: ats hooks install <repo> --python <interpreter>" >&2
      exit 1 ;;
  esac
  GOT="$("${HOOK_PYTHON}" -c 'from ai_team_sync import build_info; print(build_info.identity("git-hook")["commit"])')"
  if [ "${GOT}" != "${COMMIT}" ]; then
    echo "ERROR: git-hook runtime ${HOOK_PYTHON} reports build ${GOT}, expected ${COMMIT} (${USED_BY})." >&2
    exit 1
  fi
  echo "git-hook runtime ${HOOK_PYTHON} -> ${GOT} (${USED_BY})"
done

# Harness behavior is part of this deployment, not an optional README step.
# Order is load-bearing: ATS resolves governed context before the Echo ambient
# hook contributes supplemental memory.
ATS_HOOK_PYTHON="${ATS_HOOK_PYTHON:-${HOME}/.local/share/pipx/venvs/ai-team-sync/bin/python}"
python3 scripts/install-claude-hooks.py \
  --settings "${ATS_CLAUDE_SETTINGS:-${HOME}/.claude/settings.json}" \
  --python "${ATS_HOOK_PYTHON}"
python3 scripts/install-codex-hooks.py \
  --hooks "${ATS_CODEX_HOOKS:-${HOME}/.codex/hooks.json}" \
  --config "${ATS_CODEX_CONFIG:-${HOME}/.codex/config.toml}" \
  --python "${ATS_HOOK_PYTHON}"
systemctl --user restart ats-server
sleep 2
curl -s http://localhost:8400/api/version | python3 -m json.tool

# The read-only remote MCP (the Tower connector's endpoint) is a long-running
# process of this same package (#3800). It reports the build it LOADED, so
# until it is restarted it keeps answering as the build of its last start: on
# 2026-12-10 it still ran the 2026-12-06 build (f16e0dc) beside a ceede6a
# server, because no deploy restarted it. It is restarted here when this
# machine runs it, and the deploy stops if it does not come back.
# ATS_DEPLOY_SKIP_REMOTE_MCP=1 leaves it alone (say why in the release record).
REMOTE_MCP_UNIT="${ATS_REMOTE_MCP_UNIT:-ats-mcp-remote}"
if [ "${ATS_DEPLOY_SKIP_REMOTE_MCP:-0}" = "1" ]; then
  echo "remote MCP: ${REMOTE_MCP_UNIT} NOT restarted (ATS_DEPLOY_SKIP_REMOTE_MCP=1); it keeps the build it loaded"
elif systemctl --user is-active --quiet "${REMOTE_MCP_UNIT}" 2>/dev/null; then
  systemctl --user restart "${REMOTE_MCP_UNIT}"
  REMOTE_OK=0
  for _ in $(seq 1 30); do
    if systemctl --user is-active --quiet "${REMOTE_MCP_UNIT}"; then REMOTE_OK=1; break; fi
    sleep 0.5
  done
  if [ "${REMOTE_OK}" != "1" ]; then
    echo "ERROR: ${REMOTE_MCP_UNIT} did not come back after the restart (systemctl --user status ${REMOTE_MCP_UNIT})." >&2
    exit 1
  fi
  echo "remote MCP: ${REMOTE_MCP_UNIT} restarted, loads ${COMMIT} from the pipx install"
else
  echo "remote MCP: ${REMOTE_MCP_UNIT} is not active on this machine; nothing to restart"
fi

echo
echo "NOTE: a running client's stdio MCP keeps the catalog it started with."
echo "Restart Codex / Claude Code sessions to pick this up."
.venv/bin/python scripts/check_mcp_parity.py
