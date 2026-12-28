# Security Policy

## Scope and Threat Model

`truegreen` executes pull request source and test code inside Chainguard Checks
microVMs with no network egress by default and no long-lived credentials.

What it defends against:
- Coding agents or contributors who rewrite test expectations, delete/rename/skip
  tests, poison fixtures (`conftest.py`), or inject runner suppressions
  (`pyproject.toml` `[tool.pytest*]`, `pytest.ini`, `package.json["jest"]`,
  `go.mod` `replace`).
- Two-PR test-weakening attacks (weakening or deleting existing base tests in a
  test-only PR before changing source code).
- Rubber-stamp new tests that already pass on unpatched base code, and runtime
  bypass patterns added to `src/` (constant-true `__eq__`/`__ne__`/`__bool__`,
  `sys._getframe`/`inspect.stack`, CI env checks, peeking into `tests/` or `.git`).

Known boundaries (explicitly not defended in-band):
- **Same-UID orchestration:** Inside a single Checks VM running as `root`, an
  actively malicious PR could inspect `/var/tmp/truegreen-*` or monkeypatch
  globally installed Python modules. `truegreen` targets shortcut-taking agents
  and regressions, not kernel escapes or hostile root-level adversaries.
- **Check script body modification:** Chainguard Checks natively prevents PRs
  from deleting checks, making them advisory or on-request, or loosening
  `when`/`trigger`. It does not stop a PR from replacing the script body inside
  `.chainguard/ci/truegreen.yaml` (Chainguard reads config from the test merge).
  `truegreen` refuses to downgrade `.chainguard/**` edits with `spec-change`,
  but in-band checks still require branch ruleset enforcement.
  - **Team repositories:** define `.github/CODEOWNERS` **and** enable
    `pull_request` review with `required_approving_review_count: 1` and
    `require_code_owner_review: true` in your branch ruleset. A `CODEOWNERS`
    file alone does not enforce approval.
  - **Solo repositories (including this one):** GitHub prevents PR authors from
    approving their own PRs, so `protect-main` (`id: 30705740`) enforces
    `deletion`, `non_fast_forward`, and `Chainguard Checks (presubmit)` without
    self-approval lock. Do **not** treat this solo repo's `.chainguard/**` as
    protected against a malicious PR author with push rights.
- **Label override trust:** A PR author with write/triage permissions (including
  an agent using a maintainer token) can apply the `spec-change` override label.
  Treat it as an audit-visible workflow override, not cryptographic attestation.

## Reporting a Vulnerability

Please report security issues privately through GitHub Security Advisories on
this repository (do not open a public issue with exploit details).
