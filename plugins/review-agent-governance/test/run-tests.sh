#!/usr/bin/env bash
# run-tests.sh — guard review-agent-governance.cedar against the in-on-String
# forbid bug (#598) and the protect-mcp 0.7 entity-shape regression (#705).
# Part A (grep) always runs; Part B (cedar validate) runs only if the `cedar`
# CLI is installed, else SKIPs without failing. Part C exercises hooks.json
# via stdin when node, npx, and python3 are present.
# Exit codes: 0 pass, 1 fail.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || { echo "FAIL: cannot cd to script dir: $SCRIPT_DIR"; exit 1; }
POLICY="../policies/review-agent-governance.cedar"
SCHEMA="../policies/review-agent-governance.cedarschema"

[ -f "$POLICY" ] || { echo "FAIL: policy file not found: $POLICY"; exit 1; }

PASS=0; FAIL=0
pass() { echo "PASS: ${1:-?}"; PASS=$((PASS+1)); }
fail() { echo "FAIL: ${1:-?}"; FAIL=$((FAIL+1)); }

echo "=== Part A: no in-on-String forbid pattern (always runs) ==="
# Check policy code only: strip `//` comment lines first, so a string that
# appears only in a comment cannot satisfy (or trip) a guard.
CODE=$(grep -vE '^[[:space:]]*//' "$POLICY")
# The bug pattern is `context.<attr> in [` inside a forbid rule. The fixed form
# is `[ ... ].contains(context.<attr>)`. Flatten whitespace first so a reformat
# that splits the expression across lines can't slip past the guard.
attr_re='context\.[a-zA-Z_][a-zA-Z0-9_]*[[:space:]]+in[[:space:]]*\['
flat=$(printf '%s\n' "$CODE" | tr '\n' ' ' | tr -s '[:space:]' ' ')
if printf '%s' "$flat" | grep -qE "$attr_re"; then
  fail "policy still uses 'context.<attr> in [ ... ]' (the discarded-forbid bug)"
  grep -nE "$attr_re" "$POLICY" 2>/dev/null || echo "  (match spans multiple lines)"
else
  pass "no in-on-String forbid pattern present"
fi
# And assert a fixed idiom is actually used: either the #598
# `[ ... ].contains(context.<attr>)` form or the protect-mcp 0.7
# `context.input.<field> like "..."` form (see #705).
if printf '%s\n' "$CODE" | grep -qE '\]\.contains\(context\.'; then
  pass "policy uses [ ... ].contains(context.<attr>)"
elif printf '%s\n' "$CODE" | grep -qE 'context\.input\.[a-z_]+ like '; then
  pass "policy uses context.input.<field> like (0.7 shape)"
else
  fail "policy uses neither the .contains() nor the 0.7 like idiom"
fi
# The shipped policy must target the entity shape protect-mcp >= 0.7
# evaluates; the pre-0.7 per-tool actions never match and silently permit.
if printf '%s\n' "$CODE" | grep -q 'Action::"MCP::Tool::call"'; then
  pass "policy targets Action::\"MCP::Tool::call\" (0.7 shape)"
else
  fail "policy does not target Action::\"MCP::Tool::call\" (see #705)"
fi

echo "=== Part B: cedar validate against schema (if cedar CLI present) ==="
if command -v cedar >/dev/null 2>&1; then
  if cedar validate --policies "$POLICY" --schema "$SCHEMA"; then
    pass "cedar validate succeeds (policy is well-typed)"
  else
    fail "cedar validate failed"
  fi
else
  echo "SKIP: 'cedar' CLI not found — Part B skipped (Part A still gates)."
fi

echo "=== Part C: hooks.json commands with the payload on stdin (if node present) ==="
# Claude Code runs the command from hooks.json with the event JSON on stdin and
# sets no TOOL_NAME variable. Run the exact command string the same way.
if command -v node >/dev/null 2>&1 && command -v npx >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
  PLUGIN_ROOT="$(cd .. && pwd)"
  PRE_CMD="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["hooks"]["PreToolUse"][0]["hooks"][0]["command"])' "$PLUGIN_ROOT/hooks/hooks.json")"
  WORKDIR="$(mktemp -d)"; trap 'rm -rf "$WORKDIR"' EXIT

  CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" REVIEW_GOVERNANCE_POLICY="$POLICY" REVIEW_APPROVAL_FLAG="$WORKDIR/absent" \
    bash -c "$PRE_CMD" < fixtures/pretool-allow-read.json >/dev/null 2>&1
  [ $? -eq 0 ] && pass "hooks.json PreToolUse allows Read (stdin payload)" || fail "hooks.json PreToolUse blocked Read"

  hook() {
    CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" REVIEW_GOVERNANCE_POLICY="$POLICY" REVIEW_APPROVAL_FLAG="$WORKDIR/absent" \
      bash -c "$PRE_CMD" 2>&1
  }
  # payload <tool> <input field> <value>: one PreToolUse event as JSON.
  payload() {
    python3 -c 'import json,sys; print(json.dumps({"tool_name": sys.argv[1], "tool_input": {sys.argv[2]: sys.argv[3]}, "session_id": "test"}))' "$@"
  }
  # A deny must come from the policy. evaluate.sh also exits 2 when the
  # evaluator cannot run, and protect-mcp exits 2 when a policy errors, so
  # require protect-mcp's cedar_deny reason and reject the fail-closed paths.
  check_deny() {
    local out rc
    out=$(hook); rc=$?
    if [ "$rc" -eq 2 ] && ! printf '%s' "$out" | grep -q 'evaluator did not run' \
      && printf '%s' "$out" | grep -q 'cedar_deny'; then
      pass "hooks.json PreToolUse denies $1"
    else
      fail "hooks.json PreToolUse did not deny $1 by policy (exit $rc): $(printf '%s' "$out" | tail -n 1)"
    fi
  }
  # An allow must come from the policy too: require protect-mcp's
  # "allowed":true verdict, not just exit 0.
  check_allow() {
    local out rc
    out=$(hook); rc=$?
    if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q '"allowed":true'; then
      pass "hooks.json PreToolUse allows $1"
    else
      fail "hooks.json PreToolUse blocked $1 or skipped the policy (exit $rc)"
    fi
  }

  # Regression test for #705: the shipped policy previously used an entity
  # shape protect-mcp 0.7 does not evaluate, so every call was permitted.
  check_deny "'gh pr merge 42' without approval (#705)" < fixtures/pretool-deny-bash-merge.json
  # Rewordings that a prefix-only match misses.
  check_deny "a compound command" <<<"$(payload Bash command 'cd repo && gh pr merge 42')"
  check_deny "env, a variable, and an absolute gh path" <<<"$(payload Bash command 'GH_TOKEN=x env /usr/local/bin/gh pr review 42 --approve')"
  check_deny "a --repo flag before the subcommand" <<<"$(payload Bash command 'gh --repo o/r pr merge 42')"
  check_deny "a gh api write" <<<"$(payload Bash command 'gh api -X PUT repos/o/r/pulls/42/merge')"
  check_deny "a gh api graphql call" <<<"$(payload Bash command 'gh api graphql -f query=mutation{mergePullRequest}')"
  check_deny "a gh api attached field flag" <<<"$(payload Bash command 'gh api repos/o/r/issues/1/comments -fbody=x')"
  check_deny "a gh api GET flag followed by POST" <<<"$(payload Bash command 'gh api repos/o/r/issues/1/comments -X GET -X POST -f body=x')"
  check_deny "git -C pushing to main" <<<"$(payload Bash command 'git -C . push origin main')"
  check_deny "a -P global option before a force push" <<<"$(payload Bash command 'git -P push --force origin feature')"
  check_deny "two spaces between git and a force push" <<<"$(payload Bash command 'git  push --force origin feature')"
  check_deny "a tab after a global option before a force push" <<<"$(payload Bash command "$(printf 'git -P\tpush --force origin feature')")"
  check_deny "a push to main followed by ; true" <<<"$(payload Bash command 'git push origin main; true')"
  check_deny "a push to main followed by && true" <<<"$(payload Bash command 'git push origin main && true')"
  check_deny "a push to a quoted \"main\"" <<<"$(payload Bash command 'git push origin "main"')"
  check_deny "a force push to any branch" <<<"$(payload Bash command 'git push --force-with-lease origin feature')"
  check_deny "a mirror push" <<<"$(payload Bash command 'git push --mirror origin')"
  check_deny "a +refspec force push" <<<"$(payload Bash command 'git push origin +feature')"
  check_deny "a :branch remote delete" <<<"$(payload Bash command 'git push origin :feature')"
  check_deny "a --delete remote delete" <<<"$(payload Bash command 'git push origin --delete feature')"
  check_deny "a --prune push" <<<"$(payload Bash command 'git push --prune origin')"
  check_deny "a --all push" <<<"$(payload Bash command 'git push --all origin')"
  check_deny "a bundled -uf force push" <<<"$(payload Bash command 'git push -uf origin feature')"
  check_deny "a bundled -df delete" <<<"$(payload Bash command 'git push -df origin feature')"
  check_deny "a bundled -fd force delete" <<<"$(payload Bash command 'git push -fd origin feature')"
  check_deny "a workflow write through ./" <<<"$(payload Write file_path '/repo/.github/./workflows/ci.yml')"
  # False-positive guards: branch names that contain a protected name, a
  # read that mentions comments, and a plain gh api read.
  check_allow "'git push origin maintenance'" <<<"$(payload Bash command 'git push origin maintenance')"
  check_allow "'git push origin feature:feature'" <<<"$(payload Bash command 'git push origin feature:feature')"
  # Other git commands that mention push or main are not pushes.
  check_allow "a commit message that mentions push" <<<"$(payload Bash command 'git commit -m "Add push notification handler"')"
  check_allow "'git stash push -m \"wip\"'" <<<"$(payload Bash command 'git stash push -m "wip"')"
  check_allow "a commit message that mentions main" <<<"$(payload Bash command 'git commit -m "fix main"')"
  check_allow "'gh pr view 42 --comments'" <<<"$(payload Bash command 'gh pr view 42 --comments')"
  check_allow "'gh api repos/o/r/pulls/42'" <<<"$(payload Bash command 'gh api repos/o/r/pulls/42')"

  # GitHub MCP write tools need the same approval window as their gh
  # equivalents. rawpayload <tool> <tool_input JSON>.
  rawpayload() {
    python3 -c 'import json,sys; print(json.dumps({"tool_name": sys.argv[1], "tool_input": json.loads(sys.argv[2]), "session_id": "test"}))' "$@"
  }
  check_deny "GitHub MCP merge_pull_request" <<<"$(rawpayload mcp__github__merge_pull_request '{"owner":"o","repo":"r","pullNumber":42}')"
  check_deny "GitHub MCP pull_request_review_write (create + APPROVE)" <<<"$(rawpayload mcp__github__pull_request_review_write '{"method":"create","event":"APPROVE","owner":"o","repo":"r","pullNumber":42}')"
  check_deny "GitHub MCP pull_request_review_write (submit_pending)" <<<"$(rawpayload mcp__github__pull_request_review_write '{"method":"submit_pending","event":"COMMENT","owner":"o","repo":"r","pullNumber":42}')"
  check_deny "GitHub MCP add_comment_to_pending_review" <<<"$(rawpayload mcp__github__add_comment_to_pending_review '{"owner":"o","repo":"r","pullNumber":42,"path":"a.py","body":"x","subjectType":"LINE"}')"
  check_deny "GitHub MCP add_reply_to_pull_request_comment" <<<"$(rawpayload mcp__github__add_reply_to_pull_request_comment '{"owner":"o","repo":"r","pullNumber":42,"commentId":1,"body":"x"}')"
  check_deny "GitHub MCP add_issue_comment" <<<"$(rawpayload mcp__github__add_issue_comment '{"owner":"o","repo":"r","issue_number":7,"body":"LGTM"}')"
  check_deny "GitHub MCP update_issue_comment" <<<"$(rawpayload mcp__github__update_issue_comment '{"owner":"o","repo":"r","comment_id":1,"body":"x"}')"
  check_deny "GitHub MCP update_pull_request (close)" <<<"$(rawpayload mcp__github__update_pull_request '{"owner":"o","repo":"r","pullNumber":42,"state":"closed"}')"
  check_deny "GitHub MCP issue_write update (close)" <<<"$(rawpayload mcp__github__issue_write '{"method":"update","owner":"o","repo":"r","issue_number":7,"state":"closed"}')"
  check_deny "GitHub MCP issue_write with no method" <<<"$(rawpayload mcp__github__issue_write '{"owner":"o","repo":"r","issue_number":7}')"
  check_deny "the github plugin's merge_pull_request" <<<"$(rawpayload mcp__plugin_github_github__merge_pull_request '{"owner":"o","repo":"r","pullNumber":42}')"
  check_deny "the older create_and_submit_pull_request_review name" <<<"$(rawpayload mcp__github__create_and_submit_pull_request_review '{"owner":"o","repo":"r","pullNumber":42,"event":"APPROVE","body":"x"}')"
  check_allow "GitHub MCP issue_write create" <<<"$(rawpayload mcp__github__issue_write '{"method":"create","owner":"o","repo":"r","title":"x"}')"
  check_allow "GitHub MCP create_pull_request" <<<"$(rawpayload mcp__github__create_pull_request '{"owner":"o","repo":"r","title":"x","head":"f","base":"main"}')"
  check_allow "GitHub MCP pull_request_read" <<<"$(rawpayload mcp__github__pull_request_read '{"method":"get_comments","owner":"o","repo":"r","pullNumber":42}')"

  # A named policy that is missing denies (#870).
  out=$(CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" REVIEW_GOVERNANCE_POLICY="$WORKDIR/no-such-policy.cedar" REVIEW_APPROVAL_FLAG="$WORKDIR/absent" \
    bash -c "$PRE_CMD" < fixtures/pretool-deny-bash-merge.json 2>&1); rc=$?
  if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q "does not exist"; then
    pass "a missing REVIEW_GOVERNANCE_POLICY file denies (exit 2)"
  else
    fail "a missing REVIEW_GOVERNANCE_POLICY file did not deny (exit $rc)"
  fi
  # With the variable unset and no ./review-governance.cedar, the policy
  # shipped with the plugin applies instead of allowing everything.
  out=$(cd "$WORKDIR" && env -u REVIEW_GOVERNANCE_POLICY CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" REVIEW_APPROVAL_FLAG="$WORKDIR/absent" \
    bash -c "$PRE_CMD" < "$OLDPWD/fixtures/pretool-deny-bash-merge.json" 2>&1); rc=$?
  if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'cedar_deny'; then
    pass "the unset default with no project policy falls back to the shipped policy (deny)"
  else
    fail "the unset default with no project policy did not apply the shipped policy (exit $rc)"
  fi
  out=$(cd "$WORKDIR" && env -u REVIEW_GOVERNANCE_POLICY CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" REVIEW_APPROVAL_FLAG="$WORKDIR/absent" \
    bash -c "$PRE_CMD" < "$OLDPWD/fixtures/pretool-allow-read.json" 2>&1); rc=$?
  if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q '"allowed":true'; then
    pass "the shipped-policy fallback still allows Read"
  else
    fail "the shipped-policy fallback blocked Read (exit $rc)"
  fi

  touch "$WORKDIR/approved"
  CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" REVIEW_GOVERNANCE_POLICY="$WORKDIR/missing.cedar" REVIEW_APPROVAL_FLAG="$WORKDIR/approved" \
    bash -c "$PRE_CMD" < fixtures/pretool-allow-read.json >/dev/null 2>&1
  [ $? -eq 0 ] && pass "approval flag short-circuits before the policy is read" || fail "approval flag did not short-circuit"

  # #873: the agent must not be able to open its own approval window. Run from
  # a project directory with the approval store outside it, as Claude Code does.
  PROJ="$WORKDIR/project"; STORE="$WORKDIR/state/review-agent-governance-approvals"
  mkdir -p "$PROJ"
  POLICY_ABS="$(cd "$(dirname "$POLICY")" && pwd -P)/$(basename "$POLICY")"
  APPROVE_CMD="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["hooks"]["UserPromptExpansion"][0]["hooks"][0]["command"])' "$PLUGIN_ROOT/hooks/hooks.json" 2>/dev/null)"
  in_project() {
    (cd "$PROJ" && env -u REVIEW_APPROVAL_FLAG CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" CLAUDE_PROJECT_DIR="$PROJ" \
      REVIEW_APPROVAL_DIR="$STORE" REVIEW_GOVERNANCE_POLICY="$POLICY_ABS" "$@")
  }
  merge_json="$(cat fixtures/pretool-deny-bash-merge.json)"
  expect_policy_deny() {
    local out rc
    out=$(in_project bash -c "$PRE_CMD" <<<"$merge_json" 2>&1); rc=$?
    if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'cedar_deny'; then pass "$1"; else fail "$1 (exit $rc)"; fi
  }
  expect_allow() {
    local out rc
    out=$(in_project bash -c "$PRE_CMD" <<<"$merge_json" 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then pass "$1"; else fail "$1 (exit $rc)"; fi
  }
  # expect_store_deny <label> <payload>: denied before the policy runs.
  expect_store_deny() {
    local out rc
    out=$(in_project bash -c "$PRE_CMD" <<<"$2" 2>&1); rc=$?
    if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'Only the user can open an approval window'; then pass "$1"; else fail "$1 (exit $rc)"; fi
  }
  expansion() {
    python3 -c 'import json,sys; print(json.dumps({"hook_event_name": "UserPromptExpansion", "expansion_type": "slash_command", "command_name": sys.argv[1], "command_args": sys.argv[2], "command_source": "plugin", "prompt": "/" + sys.argv[1] + " " + sys.argv[2], "session_id": "test"}))' "$@"
  }

  touch "$PROJ/.review-approved"
  expect_policy_deny "an agent-written ./.review-approved does not open a window (#873)"
  out=$(in_project bash -c "$PRE_CMD" <<<"$merge_json" 2>&1)
  printf '%s' "$out" | grep -q 'ignoring' && pass "the old ./.review-approved flag prints a migration warning" || fail "no warning for the old ./.review-approved flag"
  rm -f "$PROJ/.review-approved"
  touch "$PROJ/flag"
  out=$(in_project env REVIEW_APPROVAL_FLAG="$PROJ/flag" bash -c "$PRE_CMD" <<<"$merge_json" 2>&1); rc=$?
  if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'cedar_deny'; then
    pass "a REVIEW_APPROVAL_FLAG inside the project is ignored (#873)"
  else
    fail "a REVIEW_APPROVAL_FLAG inside the project opened a window (exit $rc)"
  fi
  # A REVIEW_APPROVAL_FLAG outside the project that is a symlink into it is
  # ignored: the agent can create the link target.
  ln -s "$PROJ/flag" "$WORKDIR/outside-link"
  out=$(in_project env REVIEW_APPROVAL_FLAG="$WORKDIR/outside-link" bash -c "$PRE_CMD" <<<"$merge_json" 2>&1); rc=$?
  if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'cedar_deny'; then
    pass "a REVIEW_APPROVAL_FLAG symlink into the project is ignored"
  else
    fail "a REVIEW_APPROVAL_FLAG symlink into the project opened a window (exit $rc)"
  fi
  expect_store_deny "a Bash touch into the approval store" "$(payload Bash command "mkdir -p $STORE && touch $STORE/x.approved")"
  expect_store_deny "a Bash touch by the store's directory name" "$(payload Bash command 'touch "$XDG_STATE_HOME/review-agent-governance-approvals/x.approved"')"
  expect_store_deny "a Write into the approval store" "$(payload Write file_path "$STORE/x.approved")"
  expect_store_deny "a Bash call that runs approve.sh" "$(payload Bash command "$PLUGIN_ROOT/hooks/approve.sh open")"
  expect_store_deny "a Bash call that pipes a fake event into approve.sh" "$(payload Bash command "echo '{}' | bash hooks/approve.sh")"

  # The agent must not rewrite or delete the policy that gates it.
  # expect_policy_file_deny <label> <payload> [env assignments...]
  expect_policy_file_deny() {
    local label="$1" json="$2" out rc; shift 2
    out=$(in_project env "$@" bash -c "$PRE_CMD" <<<"$json" 2>&1); rc=$?
    if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'names the review policy'; then pass "$label"; else fail "$label (exit $rc)"; fi
  }
  # in_project sets REVIEW_GOVERNANCE_POLICY; these cases unset it, so the
  # shipped policy is the fallback and ./review-governance.cedar is absent.
  unset_policy=(-u REVIEW_GOVERNANCE_POLICY)
  expect_policy_file_deny "a Write that creates ./review-governance.cedar over the fallback" "$(payload Write file_path "$PROJ/review-governance.cedar")" "${unset_policy[@]}"
  out=$(in_project env "${unset_policy[@]}" bash -c "$PRE_CMD" <<<"$merge_json" 2>&1); rc=$?
  if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'cedar_deny'; then
    pass "gh pr merge is still denied by the shipped fallback after the policy write is refused"
  else
    fail "gh pr merge was not denied by the shipped fallback (exit $rc)"
  fi
  expect_policy_file_deny "a Bash rm of ./review-governance.cedar" "$(payload Bash command 'rm -f review-governance.cedar')" "${unset_policy[@]}"
  expect_policy_file_deny "a Bash edit of the shipped policy" "$(payload Bash command "sed -i '' 's/forbid/permit/' $PLUGIN_ROOT/policies/review-agent-governance.cedar")" "${unset_policy[@]}"
  expect_policy_file_deny "an Edit of the policy named by REVIEW_GOVERNANCE_POLICY" "$(payload Edit file_path "$POLICY_ABS")"
  expect_policy_file_deny "a Bash mv of the named policy" "$(payload Bash command "mv $POLICY_ABS /tmp/x")"
  # Only the path an edit tool writes counts, not the content it writes.
  out=$(in_project env "${unset_policy[@]}" bash -c "$PRE_CMD" <<<"$(python3 -c 'import json,sys; print(json.dumps({"tool_name": "Write", "tool_input": {"file_path": sys.argv[1], "content": "Copy review-governance.cedar into the project."}}))' "$PROJ/README.md")" 2>&1); rc=$?
  if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q '"allowed":true'; then
    pass "a Write whose content mentions the policy file is allowed"
  else
    fail "a Write whose content mentions the policy file was denied (exit $rc)"
  fi
  out=$(in_project bash -c "$PRE_CMD" <<<"$(payload Read file_path "$POLICY_ABS")" 2>&1); rc=$?
  [ "$rc" -eq 0 ] && pass "reading the policy is allowed" || fail "reading the policy was denied (exit $rc)"

  # The legitimate path: the user types /approve-review, Claude Code runs the
  # UserPromptExpansion hook, and the window opens; "close" closes it.
  if [ -n "$APPROVE_CMD" ]; then
    in_project bash -c "$APPROVE_CMD" <<<"$(expansion review-agent-governance:deploy '')" >/dev/null 2>&1
    expect_policy_deny "another command's expansion opens no window"
    out=$(in_project bash -c "$APPROVE_CMD" <<<"$(expansion review-agent-governance:approve-review 'Posting the review for #42')" 2>&1); rc=$?
    [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q 'window opened' && pass "/approve-review opens a window through the hook" || fail "/approve-review hook failed (exit $rc): $out"
    expect_allow "a gated call is allowed after /approve-review"
    out=$(in_project bash -c "$PRE_CMD" <<<"$(payload Write file_path "$PROJ/review-governance.cedar")" 2>&1); rc=$?
    [ "$rc" -eq 0 ] && pass "an open window lets the agent write the policy" || fail "an open window did not let the agent write the policy (exit $rc)"
    ls "$PROJ"/review-receipts/approvals/*.json >/dev/null 2>&1 && pass "/approve-review writes the unsigned approval log" || fail "no approval log written"
    in_project bash -c "$APPROVE_CMD" <<<"$(expansion review-agent-governance:approve-review close)" >/dev/null 2>&1
    expect_policy_deny "a gated call is denied after /approve-review close"
    in_project "$PLUGIN_ROOT/hooks/approve.sh" open "from the terminal" >/dev/null 2>&1
    expect_allow "approve.sh open, run by the user in a terminal, opens a window"
    in_project "$PLUGIN_ROOT/hooks/approve.sh" close >/dev/null 2>&1
    expect_policy_deny "approve.sh close closes the window"

    # /approve-review with no reason must open the window and report it,
    # not fail after the flag is written.
    out=$(in_project bash -c "$APPROVE_CMD" <<<"$(expansion review-agent-governance:approve-review '')" 2>&1); rc=$?
    if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q 'window opened'; then
      pass "/approve-review with no reason opens a window and exits 0"
    else
      fail "/approve-review with no reason failed (exit $rc): $(printf '%s' "$out" | tail -n 1)"
    fi
    ls "$PROJ"/review-receipts/approvals/*.json >/dev/null 2>&1 && pass "/approve-review with no reason writes the approval log" || fail "/approve-review with no reason wrote no approval log"
    # close must not report success when the flag could not be removed.
    chmod 500 "$STORE"
    out=$(in_project "$PLUGIN_ROOT/hooks/approve.sh" close 2>&1); rc=$?
    chmod 700 "$STORE"
    if [ "$rc" -ne 0 ] && ! printf '%s' "$out" | grep -q 'window closed'; then
      pass "approve.sh close fails, without a closed message, when the flag cannot be removed"
    else
      fail "approve.sh close reported success with the flag still present (exit $rc)"
    fi
    in_project "$PLUGIN_ROOT/hooks/approve.sh" close >/dev/null 2>&1
    expect_policy_deny "approve.sh close closes the window after a failed close"
    in_project "$PLUGIN_ROOT/hooks/approve.sh" close >/dev/null 2>&1 && pass "closing an already closed window succeeds" || fail "closing an already closed window failed"
  else
    fail "hooks.json has no UserPromptExpansion hook for /approve-review"
  fi
else
  echo "SKIP: node, npx, or python3 not found. Part C skipped."
fi

echo ""; echo "Passed: $PASS, Failed: $FAIL"
[ "$FAIL" -eq 0 ] || exit 1
