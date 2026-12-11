# review-agent-governance policy tests

Guards `policies/review-agent-governance.cedar` against the #598 `in`-on-String
forbid bug and the #705 entity-shape regression.

```bash
./run-tests.sh   # exit 0 pass · 1 fail
```

- **Part A** (always runs, needs only `grep`): with `//` comment lines stripped,
  asserts the policy contains no `context.<attr> in [ ... ]` forbid pattern
  (which Cedar silently discards), uses `.contains()` or the protect-mcp 0.7
  `context.input.<field> like` form, and targets `Action::"MCP::Tool::call"`.
- **Part B** (runs only if the `cedar` CLI is installed): `cedar validate` the
  policy against `review-agent-governance.cedarschema`.
- **Part C** (runs if `node`, `npx`, and `python3` are installed): pipes Claude
  Code hook payloads through the exact `hooks.json` command. Deny cases must
  exit 2 with protect-mcp's `cedar_deny` reason, so a fail-closed exit (the
  evaluator could not run, or a policy errored) does not count as a pass. The
  cases cover review commands reworded to dodge a prefix match, `gh api`
  writes (including `-fbody=x` and `-X GET -X POST`), pushes to protected
  branches, force pushes (including `--mirror` and `+feature`), and workflow
  writes. Allow guards cover `git push origin maintenance`,
  `gh pr view 42 --comments`, and `gh api repos/o/r/pulls/42`; an allow must
  carry protect-mcp's `"allowed":true` verdict. GitHub MCP merge, review, and
  comment tools (and `issue_write` updates) must be denied, while
  `issue_write` creates, `create_pull_request`, and `pull_request_read` pass.
  A named policy file that is missing must exit 2, and the unset default with
  no project policy must fall back to the shipped policy (deny `gh pr merge`,
  allow Read). Write, Edit, and Bash calls that name the project, named, or
  shipped policy must be denied outside a window and allowed inside one; a
  Write whose content (not path) mentions the policy must pass.
  The #873 cases run from a project directory with the approval store outside
  it: an agent-written `./.review-approved` or an in-project
  `REVIEW_APPROVAL_FLAG` must not open a window, Bash and Write calls that name
  the store or `approve.sh` must be denied, and the `UserPromptExpansion` hook
  for `/approve-review` (and `approve.sh open` from a terminal) must open a
  window that `close` shuts again. `/approve-review` with no reason must open
  a window and exit 0, `close` must fail without a "closed" message when the
  flag cannot be removed, and a `REVIEW_APPROVAL_FLAG` symlink that points
  into the project must not open a window.
