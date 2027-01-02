# Security policy

## Execution and isolation

The supplied Chainguard presets run PR code and tests in a Checks microVM with no network access by default. The checker exports Git snapshots to a temporary directory. The runner and the test processes share the guest UID. The checker is designed to catch misleading tests and accidental regressions. Use the platform's isolation and credential controls when running untrusted PR code.

Keep test credentials out of the check. If you enable dependency downloads, limit egress to the registries the project needs. When running the CLI locally, use a disposable environment for code you do not trust.

For browser rehearsals, expose only a sample app with synthetic data and no payment connection. Keep the checker and its credentials outside the tunnel. Close the tunnel after the run and redact private URLs and account details before sharing reports.

## Protect the check

A PR can propose changes to the check script the platform runs. truegreen reports edits to `.chainguard/` when its own integrity check runs. The `spec-change` label leaves those findings blocking.

Require `Chainguard Checks (presubmit)` in the branch ruleset. On a team repo, assign owners to `.chainguard/` in `.github/CODEOWNERS` and enable required code-owner approval. Confirm that someone other than the PR author can review changes to the checker and its policy.

This repository's [main ruleset](https://github.com/GunaPalanivel/truegreen/rules/30705740) requires the Chainguard status and restricts branch deletion and non-fast-forward changes. It has one code owner. GitHub requires a different person for PR approval, so the repository does not enforce code-owner approval. The rule and owner setup is visible in [CODEOWNERS](.github/CODEOWNERS).

## Reviewer policy coverage

The integrity guard blocks changes to `REVIEW.md`, `.coderabbit.yaml` and `.coderabbit.yml`, `.github/copilot-instructions.md`, and `.github/instructions/**/*.instructions.md`. A path-specific Copilot file is exempt only when both versions have a simple, unambiguous frontmatter declaration excluding `code-review`. Ambiguous frontmatter stays protected. [GitHub instruction scopes](https://docs.github.com/en/copilot/how-tos/copilot-on-github/customize-copilot/add-custom-instructions/add-repository-instructions)

For tracked `.claude/settings.json` and `.claude/settings.local.json`, the guard compares hooks, hook-disable controls, and project MCP enable/disable and allow/deny fields. It compares `mcpServers` in `.mcp.json`. Unrelated settings and MCP metadata can change. Malformed policy JSON and invalid text encoding block. A script under `.claude/hooks/` is protected when the base or candidate settings explicitly reference that repository path in hook configuration. Renaming a protected policy out of its directory does not remove protection. [Claude hook configuration](https://code.claude.com/docs/en/hooks), [project MCP configuration](https://code.claude.com/docs/en/mcp)

This is a static guard for those repository files. It does not establish that an external reviewer is installed or enforce its web settings, user-level configuration, plugins, dynamically constructed hook paths, or runtime server approvals. Ordinary `AGENTS.md`, `CLAUDE.md`, and `SKILL.md` edits remain outside blocking reviewer policy. Required GitHub review and ownership protections must be verified separately.

## Approve a contract change

The following approval policy applies to [v2 presets](presets/v2). This repository's installed checker and the unversioned presets still accept label-only overrides. Restrict label permissions until you have installed v2. Review the installation separately from changes to the generated distribution.

Treat `spec-change` as a request. The checker reads `.chainguard/truegreen-approval.json` from the resolved base commit before candidate execution. The record must name the exact candidate:

```json
{
  "version": 1,
  "candidate_rev": "<full candidate commit ID>",
  "reviewer": "<GitHub reviewer login>",
  "review_url": "https://github.com/OWNER/REPO/pull/NUMBER#pullrequestreview-ID"
}
```

An eligible reviewer must review that commit, then land the record through a separately protected setup path. Protect this file through `.chainguard/` ownership and required independent approval. Read back the GitHub review, approved commit, and effective rules. The record is an authorization made by the protected-base maintainers; its reviewer fields are provenance, not authenticated proof of a GitHub review inside the guest. The checker uses no GitHub token and does not contact GitHub to verify those fields.

The hosted preset binds the PR number. For a PR run, the tested commit must have exactly two parents and its first parent must equal the resolved base. Approval matches its second parent, the PR's candidate commit. A new push makes the old approval stale. Local direct comparisons use the selected candidate itself and leave `CHECKMATE_PR_NUMBER` unset. A candidate-only record has no effect. Missing, malformed, oversized, duplicate-field, or stale records grant no override.

To replay an approved PR locally, merge its candidate into the base containing the approval record in a disposable checkout. Set the real PR number, select that merge as `CHECKMATE_HEAD_REF`, and select its first parent as `CHAINGUARD_BASE_REVISION`. Comparing the newer approval base directly to the older candidate would delete the protected record, so that direct comparison remains blocked. Keep the record in the tested tree; approval never exempts its deletion.

### Separate approval record PRs

By default, TrueGreen blocks edits to the approval record. Leave this default in place on a solo repository.

Teams can delegate a record-only PR to GitHub review. **Enable this only after verifying that GitHub blocks unreviewed merges.** The guest cannot query rules or authenticate a review. If review enforcement is disabled, a contributor who can land a record could authorize a later contract change.

1. Require PRs, independent [code-owner review](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners), stale-review dismissal and the required Check. Protect the application paths, `/.chainguard/` and CODEOWNERS itself. Verify the effective rules, bypass permissions and a blocked attempt without approval.
2. During trusted setup, put one line such as `example/proof @reviewer` in `.chainguard/truegreen-record-review` on the protected base. Use the exact repository and reviewer spelling, one space and a final LF. The marker is a protected Check file. A candidate cannot enable the exception for itself.
3. After the owner reviews the application commit, open a different PR that only adds or replaces the regular, non-executable approval JSON file. Leave off the request label. The record must name the configured reviewer and link to another PR in the configured repository.
4. Expect `SKIPPED` with a warning on the record PR. The checker delegates this decision to GitHub. It grants no override. Before merging, independently verify the linked review, reviewer eligibility and exact application SHA. Require GitHub to block the record PR until its own review is complete.
5. Require a fresh application presubmit against the updated base. [Verify the live merge](VERIFICATION.md#preview-a-pr-summary) before relying on a rerun. Check both merge parents and the current GitHub review state. A new candidate commit requires a new record.

The independent GitHub review and mergeability sequence remains unverified on the proof fork.

## Report a vulnerability

Use [GitHub Security Advisories](https://github.com/GunaPalanivel/truegreen/security/advisories/new) to report a suspected vulnerability privately. Include the affected revision, the check result, and steps to reproduce.
