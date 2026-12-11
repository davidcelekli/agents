#!/usr/bin/env bash
# PreToolUse hook for review-agent-governance.
#
# Claude Code sends the hook event as JSON on stdin and does not set TOOL_NAME
# or TOOL_INPUT, so this script reads the payload and passes the fields to
# protect-mcp as flags. Exit 0 allows the tool call and exit 2 blocks it.
set -uo pipefail

# First line: tool_name. Second line: tool_input as one-line JSON. Third line:
# the file_path or notebook_path an edit tool writes, if any.
fields=$(node -e '
let s = "";
process.stdin.on("data", d => { s += d; }).on("end", () => {
  let j = {};
  try { j = JSON.parse(s); } catch {}
  const i = j.tool_input && typeof j.tool_input === "object" ? j.tool_input : {};
  const p = typeof i.file_path === "string" ? i.file_path : typeof i.notebook_path === "string" ? i.notebook_path : "";
  process.stdout.write((j.tool_name || "") + "\n" + JSON.stringify(j.tool_input || {}) + "\n" + p.replace(/[\r\n]+/g, " ") + "\n");
});
')
tool=$(printf '%s\n' "$fields" | sed -n '1p')
input=$(printf '%s\n' "$fields" | sed -n '2p')
edit_path=$(printf '%s\n' "$fields" | sed -n '3p')
[ -n "$input" ] || input='{}'

# shellcheck source=approval-lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/approval-lib.sh"
PROJECT_DIR=$(review_project_dir)
APPROVAL_DIR=$(review_approval_dir)

# The agent must not open, extend, or read its own approval window (#873).
# Deny any tool call that names the approval directory or flag, and any Bash
# call that names approve.sh. This is string matching and so best-effort; the
# real boundary is that the flag sits outside the project, where a sandboxed
# agent cannot write and Write/Edit need a permission prompt.
needles=("$APPROVAL_DIR")
canonical_dir=$(cd "$APPROVAL_DIR" 2>/dev/null && pwd -P) && needles+=("$canonical_dir")
home="${HOME:-}"
if [ -n "$home" ]; then
  case "$APPROVAL_DIR" in
    "$home"/*) needles+=("~${APPROVAL_DIR#"$home"}" "\$HOME${APPROVAL_DIR#"$home"}" "\${HOME}${APPROVAL_DIR#"$home"}") ;;
  esac
fi
needles+=("review-agent-governance-approvals")  # the default directory name
[ -n "${REVIEW_APPROVAL_FLAG:-}" ] && needles+=("$REVIEW_APPROVAL_FLAG")
for needle in "${needles[@]}"; do
  case "$input" in
    *"$needle"*)
      echo "review-agent-governance: this $tool call names the approval store ($needle). Only the user can open an approval window, with /approve-review; denying." >&2
      exit 2
      ;;
  esac
done
if [ "$tool" = "Bash" ]; then
  case "$input" in
    *approve.sh*)
      echo "review-agent-governance: this Bash call names approve.sh. Only the user can open an approval window, with /approve-review; denying." >&2
      exit 2
      ;;
  esac
fi

# A human approval flag opens the review window and skips the policy check.
# A flag inside the project does not count: the agent can write there.
FLAG=$(review_approval_flag "$PROJECT_DIR")
if [ -n "$FLAG" ] && [ -f "$FLAG" ]; then
  if review_path_inside_project "$FLAG" "$PROJECT_DIR"; then
    echo "review-agent-governance: ignoring the approval flag $FLAG because it is inside the project or is a symlink, so the agent may be able to write it. Open a window with /approve-review." >&2
  else
    exit 0
  fi
fi
if [ -n "$PROJECT_DIR" ] && [ -f "$PROJECT_DIR/.review-approved" ]; then
  echo "review-agent-governance: ignoring $PROJECT_DIR/.review-approved; since 0.3.0 the flag lives outside the project. Open a window with /approve-review and delete the old file." >&2
fi

SHIPPED_POLICY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)/policies/review-agent-governance.cedar"
POLICY="${REVIEW_GOVERNANCE_POLICY:-./review-governance.cedar}"
if [ ! -f "$POLICY" ]; then
  # A policy that was named and is missing denies: a typo in
  # REVIEW_GOVERNANCE_POLICY must not turn the gate off. With the variable
  # unset and no project policy, the policy shipped with the plugin applies, so
  # deleting ./review-governance.cedar does not turn the gate off either.
  if [ -n "${REVIEW_GOVERNANCE_POLICY:-}" ]; then
    echo "review-agent-governance: REVIEW_GOVERNANCE_POLICY is $POLICY, which does not exist; denying (fail-closed)." >&2
    exit 2
  fi
  POLICY="$SHIPPED_POLICY"
  if [ ! -f "$POLICY" ]; then
    echo "review-agent-governance: no ./review-governance.cedar and the shipped policy $POLICY is missing; denying (fail-closed)." >&2
    exit 2
  fi
fi

# The agent must not rewrite or delete the policy that gates it. Deny Write,
# Edit, and Bash calls that name the active policy, the project default path
# (creating it would replace the shipped fallback), or the shipped policy.
# For the edit tools only the path they write is checked, so a file whose
# content mentions the policy can still be written; for Bash, the command.
# An open approval window skips this check (it returns above), so the user can
# let the agent edit the policy. Like the approval-store deny, this is string
# matching and so best-effort.
case "$tool" in
  Write|Edit|MultiEdit|NotebookEdit|Bash)
    if [ "$tool" = "Bash" ]; then haystack="$input"; else haystack="$edit_path"; fi
    policy_needles=("review-governance.cedar" "$(basename "$POLICY")" "$SHIPPED_POLICY")
    [ -n "${REVIEW_GOVERNANCE_POLICY:-}" ] && policy_needles+=("$REVIEW_GOVERNANCE_POLICY")
    canonical_policy=$(cd "$(dirname "$POLICY")" 2>/dev/null && printf '%s/%s' "$(pwd -P)" "$(basename "$POLICY")") \
      && policy_needles+=("$canonical_policy")
    for needle in "${policy_needles[@]}"; do
      case "$haystack" in
        *"$needle"*)
          echo "review-agent-governance: this $tool call names the review policy ($needle). The agent cannot change the policy that gates it; open a window with /approve-review to allow the edit. Denying." >&2
          exit 2
          ;;
      esac
    done
    ;;
esac

if [ -z "$tool" ]; then
  echo "review-agent-governance: hook payload had no tool_name, denying (fail-closed)." >&2
  exit 2
fi

npx protect-mcp@0.32.5 evaluate --policy "$POLICY" --tool "$tool" --input "$input"
rc=$?
case "$rc" in
  0|2) exit "$rc" ;;
  *)
    # npx could not run the evaluator (for example exit 126 when a large tool input
    # exceeds the argument-length limit). Claude Code treats exits other than 2 as
    # non-blocking, so map them to 2 rather than letting the call through.
    echo "review-agent-governance: evaluator did not run (exit $rc), denying (fail-closed)." >&2
    exit 2
    ;;
esac
