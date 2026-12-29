# Security policy

## Execution and isolation

The supplied Chainguard presets run PR code and tests in a Checks microVM with no network access by default. The checker exports Git snapshots to a temporary directory. The runner and the test processes share the guest UID. The checker is designed to catch misleading tests and accidental regressions. Use the platform's isolation and credential controls when running untrusted PR code.

Keep test credentials out of the check. If you enable dependency downloads, limit egress to the registries the project needs. When running the CLI locally, use a disposable environment for code you do not trust.

## Protect the check

A PR can propose changes to the check script the platform runs. truegreen reports edits to `.chainguard/` when its own integrity check runs. The `spec-change` label leaves those findings blocking.

Require `Chainguard Checks (presubmit)` in the branch ruleset. On a team repo, assign owners to `.chainguard/` in `.github/CODEOWNERS` and enable required code-owner approval. Confirm that someone other than the PR author can review changes to the checker and its policy.

This repository's [main ruleset](https://github.com/GunaPalanivel/truegreen/rules/30705740) requires the Chainguard status and restricts branch deletion and non-fast-forward changes. It has one code owner. GitHub requires a different person for PR approval, so the repository does not enforce code-owner approval. The rule and owner setup is visible in [CODEOWNERS](.github/CODEOWNERS).

Treat `spec-change` as a review decision. Anyone with permission to apply the label can request the documented overrides. Review the changed contract and the downgraded findings before merging.

## Report a vulnerability

Use [GitHub Security Advisories](https://github.com/GunaPalanivel/truegreen/security/advisories/new) to report a suspected vulnerability privately. Include the affected revision, the check result, and steps to reproduce.
