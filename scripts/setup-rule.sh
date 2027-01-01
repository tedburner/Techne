#!/usr/bin/env bash
# Install a standalone Techne rule into Claude Code, Antigravity, or Codex.
#
# Usage:
#   scripts/setup-rule.sh <rule-name> [claude-code|antigravity|codex]
#
# Examples:
#   scripts/setup-rule.sh anti-patterns claude-code
#   scripts/setup-rule.sh skill-routing antigravity
#   scripts/setup-rule.sh anti-patterns codex
set -euo pipefail

RULE="${1:-}"
TARGET="${2:-claude-code}"
LEGACY=my-skills-routing
if [ "$RULE" = "$LEGACY" ]; then RULE=skill-routing; fi
MY_SKILLS_REF="${MY_SKILLS_REF:-main}"
REPO_RAW="https://raw.githubusercontent.com/tedburner/techne/${MY_SKILLS_REF}/rules/${RULE}.md"

if [ -z "$RULE" ]; then
  echo "Usage: setup-rule.sh <rule-name> [claude-code|antigravity|codex]" >&2
  exit 1
fi

case "$RULE" in
  *[!a-z0-9-]* | -* | *- | "")
    echo "Error: rule-name must match [a-z0-9][a-z0-9-]*[a-z0-9]." >&2
    exit 1
    ;;
esac

case "$TARGET" in
  claude-code|antigravity|codex) ;;
  *)
    echo "Error: target must be one of claude-code, antigravity, codex." >&2
    exit 1
    ;;
esac

if [ "$RULE" = skill-routing ] && [ -f "$HOME/.techne/manifest.json" ] &&
   grep -Eq "\"${TARGET%-code}/rule/(my-skills-routing|skill-routing)\"" "$HOME/.techne/manifest.json"; then
  echo "Use the Techne installer to update managed rules: --update --rules skill-routing" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL_RULE="${SCRIPT_DIR}/../rules/${RULE}.md"

STAGED="$(mktemp -t my-skills-rule.XXXXXX)"
cleanup() {
  rm -f "$STAGED"
}
trap cleanup EXIT

if [ -f "$LOCAL_RULE" ]; then
  cp "$LOCAL_RULE" "$STAGED"
else
  if ! command -v curl >/dev/null 2>&1; then
    echo "Error: curl is required when installing outside a local checkout." >&2
    exit 1
  fi
  if ! curl -fsSL "$REPO_RAW" -o "$STAGED"; then
    echo "Error: failed to fetch $REPO_RAW; existing rules left untouched." >&2
    exit 1
  fi
fi

# Standalone installs have no manifest. Match the two shipped LF-normalized
# versions (0d46ae1 and 09620fa) before retiring any legacy content.
verify_legacy() {
  local checksum
  local -a hash=(sha256sum)
  if ! command -v sha256sum >/dev/null; then hash=(shasum -a 256); fi
  checksum=$(awk '{ sub(/\r$/, ""); print }' | "${hash[@]}")
  case "${checksum%% *}" in
    098023687331ceccd7fa97414349dbe7d3cda87a49274fde8eb9402837374831|\
    50e66ab75bea22462c2da298c36b5f3e6013350bc66654ddb5b09f5d4f5da606) ;;
    *) echo "Legacy routing rule differs from the original. No migration performed." >&2; return 1 ;;
  esac
}

install_file_rule() {
  local dest="$1"
  local old="${dest%/*}/$LEGACY.md" migrate=no
  if [ "$RULE" = skill-routing ] && { [ -e "$old" ] || [ -L "$old" ]; }; then
    if [ -L "$old" ] || [ ! -f "$old" ] || [ -e "$dest" ] || [ -L "$dest" ]; then
      echo "Cannot migrate $old safely. Check both rule paths." >&2
      return 1
    fi
    verify_legacy < "$old"
    migrate=yes
  fi
  mkdir -p "$(dirname "$dest")"
  local tmp="${dest}.tmp.$$"
  cp "$STAGED" "$tmp"
  mv "$tmp" "$dest"
  if [ "$migrate" = yes ]; then rm "$old"; fi
  echo "[OK] Installed rule '${RULE}' -> ${dest}"
}

install_codex_block() {
  local dest="${HOME}/.codex/AGENTS.md"
  mkdir -p "$(dirname "$dest")"
  [ -f "$dest" ] || : > "$dest"

  local start_marker="<!-- my-skills:rule:${RULE}:start -->"
  local end_marker="<!-- my-skills:rule:${RULE}:end -->"
  local tmp="${dest}.tmp.$$"

  if [ "$RULE" = skill-routing ] && grep -Fq "my-skills:rule:$LEGACY:" "$dest"; then
    local left="<!-- my-skills:rule:$LEGACY:start -->"
    local right="<!-- my-skills:rule:$LEGACY:end -->"
    if [ -L "$dest" ] || grep -Fq "my-skills:rule:$RULE:" "$dest"; then
      echo "Cannot migrate routing block safely in $dest." >&2
      return 1
    fi
    # The old script inserted one blank line before the end marker.
    awk -v s="$left" -v e="$right" '
      { sub(/\r$/, "") }
      $0 == s { if (seen++) exit 1; inside = 1; next }
      $0 == e { if (!inside || last != "") exit 1; inside = 0; next }
      inside { if (lines++) print last; last = $0 }
      END { if (!seen || inside) exit 1 }
    ' "$dest" | verify_legacy
    awk -v s="$left" -v e="$right" -v ns="$start_marker" -v ne="$end_marker" -v src="$STAGED" '
      { line = $0; sub(/\r$/, "", line) }
      line == s { skip = 1; print ns; while ((getline row < src) > 0) print row; print ne; next }
      line == e { skip = 0; next }
      !skip { print }
    ' "$dest" > "$tmp"
    mv "$tmp" "$dest"
    echo "[OK] Migrated $LEGACY to $RULE in $dest"
    return
  fi

  # Validate the entire existing block before publishing the temporary file.
  if ! awk -v BINMODE=3 -v s="$start_marker" -v e="$end_marker" -v src="$STAGED" '
    function emit(    row, rc) {
      print s cr
      while ((rc = getline row < src) > 0) { sub(/\r$/, "", row); print row cr }
      if (rc < 0) exit 1
      print cr
      print e cr
    }
    NR == 1 && /\r$/ { cr = "\r" }
    { line = $0; sub(/\r$/, "", line) }
    line == s { if (seen++) exit 1; inside = 1; next }
    line == e { if (!inside) exit 1; inside = 0; emit(); next }
    index(line, s) || index(line, e) { exit 1 }
    inside && /<!-- my-skills:rule:/ { exit 1 }
    !inside { print }
    END {
      if (inside) exit 1
      if (!seen) { if (NR) print cr; emit() }
    }
  ' "$dest" > "$tmp"; then
    rm -f "$tmp"
    echo "Cannot safely update rule markers in $dest." >&2
    return 1
  fi

  mv "$tmp" "$dest"
  echo "[OK] Updated marked block '${RULE}' in ${dest}"
}

case "$TARGET" in
  claude-code) install_file_rule "${HOME}/.claude/rules/${RULE}.md" ;;
  antigravity) install_file_rule "${HOME}/.gemini/config/rules/${RULE}.md" ;;
  codex) install_codex_block ;;
esac
