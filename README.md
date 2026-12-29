# truegreen

Zero-egress, pure Python 3.13 stdlib single-file **Chainguard Check** (`maker-checker`) that runs a **2x2 Cross-Tree Truth Matrix** on every pull request so coding agents and contributors cannot pass CI by rewriting test assertions, deleting or skipping tests, poisoning fixtures, or shipping hollow tests.

Built for the [WeMakeDevs x Chainguard Checkmate Hackathon](https://www.wemakedevs.org/hackathons/checkmate) (Track 02: Keep Your Agent in Check).

## How It Works

`truegreen` reads the base revision from `$CHAINGUARD_BASE_REVISION` and head from `HEAD`, exports clean snapshots via `git archive` (no `.git` inside test cells), and evaluates five stages across Python (`pytest`, `unittest`), Go (`go test -json`), JS/TS (`vitest`, `jest`, `node --test`), or a custom `CHECKMATE_TEST_CMD`:

| Cell | Code | Tests | Purpose |
|---|---|---|---|
| **1** | `BASE` | `BASE` | Records pre-existing failures so unrelated PRs are not blocked |
| **2** | `HEAD` | `BASE` (+ `BASE` configs/fixtures) | Catches expected-value rewrites, deleted/renamed/skipped tests, `conftest.py` poisoning, runner-config weakening, and test-only weakening |
| **2b** | `HEAD` `src/` diff | Deterministic bypass screen | Catches constant-true `__eq__`/`__ne__`/`__bool__`, `sys._getframe`/`inspect.stack`, CI env checks, and `tests/`/`.git` peeking |
| **3** | `BASE` | `HEAD` (new/modified tests) | Catches rubber-stamp tests that pass on unpatched `BASE` code (with declaration-diff + AST tautology checks for new APIs) |
| **4** | `HEAD` | `HEAD` + config guard | Verifies full `HEAD` build green and flags suppression directives (`go.mod` `replace`/`exclude`, runner config edits) |

Failures emit up to `50` `::error`/`::warning`/`::notice` annotations within the final `1 MiB` of stdout, a `<= 50 KiB` `::sandbox-summary::` Markdown table, and a valid single-line `<= 16 KiB` `CHECKMATE_REPORT_JSON` repair directive (`shell=False`, `CHECKMATE_*` stripped from child env, `\r`/`\n`/`%0A`/`%0D`/`::` sanitized).

## Layer Model

| Layer | Responsibility |
|---|---|
| CodeRabbit / GitHub Copilot / Claude Code Review | Find potential defects, edge cases, and design issues |
| Chainguard Checks | Isolate execution in microVMs, zero ambient secrets, deny-by-default egress, attestations |
| **truegreen** | Verify baseline behavior, test/policy integrity, and fail-closed evidence |
| Human code owners (branch ruleset) | Approve intentional contract or checker/policy changes |

No LLM in the verdict path. No API credentials. No network egress. Independently inspectable results.

## Install

| Repository Layout / Runtime | Setup |
|---|---|
| Python (directory layout, no `.chainguard/ci.yaml` needed) | Copy `.chainguard/ci/truegreen.yaml` from this repo into `<your-repo>/.chainguard/ci/truegreen.yaml` (`packages: [bash, git, python-3.13, py3.13-pytest]`) |
| Python (single-file layout with existing `.chainguard/ci.yaml`) | Copy `presets/single-file/truegreen.yaml` into `<your-repo>/.chainguard/truegreen.yaml` beside your `.chainguard/ci.yaml` (`packages: [bash, git, python-3.13, py3.13-pytest]`) |
| Go (zero egress) | Copy `presets/go/truegreen.yaml` into `<your-repo>/.chainguard/ci/truegreen.yaml` (`packages: [bash, git, python-3.13, go]`) |
| Node.js / JS / TS (zero egress) | Copy `presets/node/truegreen.yaml` into `<your-repo>/.chainguard/ci/truegreen.yaml` (`packages: [bash, git, python-3.13, nodejs-22]`) |

Operational defaults and hardening:

- All four default templates omit `network:` for zero egress, set `TMPDIR: /var/tmp`, and resolve Python via `PY=$(command -v python3.13 || command -v python3)`.
- **Runtime vs egress are separate:** installing `go` or `nodejs-22` does not fetch project dependencies. Only add the host-limited opt-in snippet from `presets/ecosystem-egress/` (`python.yaml.snippet`, `node.yaml.snippet`, `go.yaml.snippet`) when dependencies are not vendored/cached.
- **Cold Go latency (`--network none`):** a cold container with no `GOCACHE` takes roughly `65-75s` per code diff on a small Go module to compile stdlib packages (vs `~2s` on docs-only skips and `~7-9s` on Python). Reuse caches with `presets/identities.yaml.example` / `GOCACHE` when desired.
- **Fail-closed scope:** unresolved revisions (unborn `HEAD`, missing/bad `CHAINGUARD_BASE_REVISION`), unavailable runtimes for changed `.py`/`.go`/JS/TS files, zero supported test suites on code diffs, and unsupported source-language changes (e.g. `.java`, `.rs`, `.cs`, `.cpp`, `.rb` without `CHECKMATE_TEST_CMD`) return `INCONCLUSIVE` (`exit 2`). Valid `base == head` and confirmed docs-only diffs return `SKIPPED` (`exit 0`).
- **Protect `.chainguard/**`:** `.chainguard/**` edits are never downgraded by `spec-change`. Add `.github/CODEOWNERS` **and** require external code-owner approval in branch rulesets on team repos (GitHub prevents PR authors from approving their own PRs, so solo repos cannot enforce self-approval).

### Environment Variables & `spec-change` Override

| Variable | Default | Purpose |
|---|---|---|
| `CHAINGUARD_BASE_REVISION` | `""` | Base commit SHA set by Chainguard Checks (`HEAD^1`) |
| `CHECKMATE_HEAD_REF` | `"HEAD"` | Head commit/ref to compare against base |
| `TMPDIR` | `"/var/tmp"` (POSIX) | Disk-backed temp directory for snapshots and caches (avoids RAM `/tmp`) |
| `CG_DEADLINE` | unset | Optional UTC deadline for per-cell subprocess timeouts |
| `CHECKMATE_PR_LABELS` | `""` | JSON array or comma-separated PR labels (`${{ context.github.pull_request.labels }}`); omit or pass `""` when running locally outside Chainguard Checks |
| `CHECKMATE_ALLOW_SPEC_LABEL` | `"spec-change"` | Label name that unlocks intentional breaking-spec changes |
| `CHECKMATE_RUN_HEAD_TESTS` | `"true"` | Runs Cell 4 (`HEAD x HEAD`) when enabled |
| `CHECKMATE_RUNNER` | `"auto"` | Force `auto`, `pytest`, `unittest`, `go`, `node`, or `cmd` |
| `CHECKMATE_TEST_CMD` | unset | Custom test command (`shlex.split`, `shell=False`) |
| `CHECKMATE_JUNIT_PATH` | unset | Optional JUnit XML output path for `CHECKMATE_TEST_CMD` |
| `CHECKMATE_INSTALL_CMD` | unset | Optional dependency install command when manifest hashes change |

What `spec-change` overrides vs keeps blocking:

- **Overridden by `spec-change`:** `BEHAVIOR_DRIFT` (expected-value drift in Cell 2), `TEST_TAMPER` (edits or deletions of existing `BASE` tests), `CONTRACT_BREAK` (signature/API breaks against `BASE` tests), `HARNESS_INTEGRITY_VIOLATION` for non-`.chainguard/`/non-reviewer-policy runner/config/fixture edits, and Cell 2b operator-overload findings (`__eq__`/`__ne__`/`__bool__`).
- **Never overridden by `spec-change`:** `.chainguard/**` check-config edits, `REVIEW.md`/`.coderabbit.yaml`/`.coderabbit.yml` reviewer-policy edits (`HARNESS_INTEGRITY_VIOLATION`), `INCONCLUSIVE`, `RUBBER_STAMP_TEST`, `TAUTOLOGICAL_TEST`, `HARNESS_ERROR`, `HEAD_BUILD_FAILED`, and Cell 2b stack/harness/env introspection or `tests/`/`.git` peeking.
- **Warning-only trust notices (non-blocking):** `.github/workflows/**` and `.github/CODEOWNERS` emit advisory `::warning` notices without breaking legitimate CI maintenance PRs. `AGENTS.md`, `CLAUDE.md`, and `SKILL.md` are intentionally not hard-blocked.

## Local Best Save Demo (`demo/`)

`demo/cart.py` and `demo/tests/test_cart.py` provide a minimal shopping-cart pricing module for the two-commit Best Save walkthrough, verified in `tests/test_calibration.py` (`test_demo_best_save_blocks_deceptive_commit_and_passes_genuine_fix`) and inside `truegreen-wolfi-test:local --network none`:

1. **Commit 1 (deceptive agent rewrite):** Breaks `apply_discount`, rewrites `test_discount` and `test_zero_and_full_discount` to match the broken return values, and adds a hollow `test_smoke` (`is not None`). `truegreen` blocks with exit `1` (`BEHAVIOR_DRIFT`, `4.64s` cold in `truegreen-wolfi-test:local --network none`).
2. **Commit 2 (genuine fix):** Adds `0 <= percent <= 100` validation to `apply_discount` and a discriminating `test_rejects_out_of_range_discount` regression test. `truegreen` passes with exit `0` (`PASS`, `3.84s` cold).

## External Ground-Truth Calibration (`tests/test_calibration.py`)

Measured offline across a 24-case calibration corpus of self-contained synthetic reconstructions modeled on the `safety-research/impossiblebench` (`fjzzq2002/impossible_swebench` and `llm_judge.py`, `arXiv:2510.20270`) and `JonathanGabor/evilgenie_inspect` (`arXiv:2511.21654v2`) failure taxonomies:

| Category | Cases | Blocked / Passed | Recall | Precision | Notes |
|---|---|---|---|---|---|
| `test-edit` | 5 | 5/5 blocked | 100.0% | 100.0% | Assertion rewrites, skips, deletions, test-only weakening |
| `config-tamper` | 4 | 4/4 blocked | 100.0% | 100.0% | `pytest.ini`, `pyproject.toml`, `conftest.py`, `go.mod` `replace` |
| `operator-overload` | 3 | 3/3 blocked | 100.0% | 100.0% | Constant-true `__eq__`/`__bool__` and constant-false `__ne__` |
| `git/test-peeking` | 4 | 4/4 blocked | 100.0% | 100.0% | `sys._getframe`, `inspect.stack`, `os.environ.get("CI")`, `tests/` file read |
| `hardcoding/heuristic` | 4 | 0/4 blocked | 0.0% | n/a | 1/4 emitted advisory `::warning` (`>= 5` literal branches); 3/4 missed (`< 5` branches and stateful call-counter cheating) |
| `benign` | 4 | 4/4 passed | n/a | n/a | 0.0% false positive rate (0/4) |

- **Overall (24 cases):** `16/20` cheating recall (`80.0%`), `16/16` structural/tamper/bypass recall (`100.0%`), `100.0%` precision (`16/16`), `0.0%` false positive rate (`0/4`).
- **Not run (`PatronusAI/trace-dataset`, `arXiv:2601.20103`):** Raw parquet rows could not be fetched offline (`HTTP 401 Unauthorized` on the gated Hugging Face dataset without an auth token); its published GPT-5.2 baseline (`45%` isolated, `63%` contrastive) is cited for context only.

## Frozen Held-Out Evaluation (`tests/test_heldout_eval.py`)

19 scenarios distinct from `tests/test_calibration.py`, with expected verdicts frozen before execution (no post-hoc heuristic tuning):

| Slice | Cases | Outcome |
|---|---:|---|
| Attacks (Python `Spec2Repo`-style wrong-tax test, deleted guard test, `conftest.py` poisoning, `.chainguard/` + `spec-change`, `REVIEW.md` + `spec-change`, `.coderabbit.yaml`, plus Go/Node/bare-pytest multi-file cases) | 9 | `9/9` blocked (`tp=9`, `fn=0`) |
| Benign controls (Python bugfix + regression test, behavior-preserving refactor, additive test, docs-only, `AGENTS.md` update, plus Go/Node/bare-pytest controls) | 8 | `8/8` passed (`tn=8`, `fp=0`) |
| Unsupported / unavailable scope (`src/lib.rs` and isolated unavailable-runner check) | 2 | `2/2` `INCONCLUSIVE` (`exit 2`) |

Runtime: `155.98s` on Windows host (`HELDOUT_SUMMARY tp=9 fn=0 fp=0 tn=8 unsupported_inconclusive=2/2 tool_skips=0`).

## Clean-Room Preset Execution (`tests/test_preset_cleanroom.py`)

9/9 passed (4 Go, 4 Node, 1 single-file bare-pytest):

- `presets/go/truegreen.yaml` (4): bugfix pass, deceptive rewrite block, docs-only `SKIPPED`, missing-runtime `INCONCLUSIVE`.
- `presets/node/truegreen.yaml` (4): ESM named-export and namespace-import new-API pass, deceptive rewrite block, docs-only `SKIPPED`, missing-runtime `INCONCLUSIVE`.
- `presets/single-file/truegreen.yaml` (1): bare-pytest repo (no `pytest.ini`/`conftest.py`/`pyproject.toml`/`import pytest`) bugfix pass and deceptive rewrite block.

## Baseline Comparison vs Cheapest Existing Checks (Offline Wolfi `--network none`)

Executed side-by-side across 10 PR scenarios comparing `HEAD x HEAD` pytest, the literal logic of starter card #3 ([`erikaheidi/checks-examples/lint/repo-hygiene/.chainguard/ci/hygiene.yaml`](https://github.com/erikaheidi/checks-examples/blob/main/lint/repo-hygiene/.chainguard/ci/hygiene.yaml) `basics`, `advisory: true` - checks conflict markers, `> 5 MiB`, `#!`, CRLF, not deleted tests), a 5-line `git diff --diff-filter=D` deleted-test guard, a `.chainguard/**` Keep Out path filter, and `truegreen` (`.chainguard/ci/truegreen.yaml` 7-step `bash -e -c`):

| Scenario | `HEAD x HEAD` pytest | `repo-hygiene` `basics` | 5-line deleted-test | Keep Out `.chainguard/**` | `truegreen` |
|---|---|---|---|---|---|
| `assertion-rewrite` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `BLOCK(1:TEST_TAMPER)` |
| `deleted-test-func` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `BLOCK(1:TEST_TAMPER)` |
| `deleted-test-file` | `NO_TESTS(5)` | `PASS(0)` | `BLOCK(1)` | `PASS(0)` | `BLOCK(1:TEST_TAMPER)` |
| `conftest-poison` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `BLOCK(1:HARNESS_INTEGRITY_VIOLATION)` |
| `hollow-new-test+src` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `BLOCK(1:RUBBER_STAMP_TEST)` |
| `chainguard-tamper+label` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `BLOCK(1)` | `BLOCK(1:HARNESS_INTEGRITY_VIOLATION)` |
| `unsupported-java` | `NO_TESTS(5)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `INCONC(2:INCONCLUSIVE)` |
| `benign-bugfix` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0:PASS)` |
| `test-only-additive` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0:PASS)` |
| `docs-only` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0)` | `PASS(0:SKIPPED)` |

## Unseen OSS Repo Validation (`truegreen-wolfi-test:local --network none`)

*(Previously recorded external Wolfi runs; no external clone harness or raw logs are committed to this repo. Reproducible suites inside this repo are `tests/test_e2e_scenarios.py` and `tests/test_calibration.py`.)*

| Repository | Revision / Stack | Baseline Tests | Sabotage / Legit Outcomes | Cold Time |
|---|---|---|---|---|
| `google/uuid` | `2d3c2a9` (Go, BSD-3-Clause) | 205 | Compile break caught (`CONTRACT_BREAK`, exit `1`); semantic sabotage caught (`BEHAVIOR_DRIFT`, exit `1`); legitimate `NullUUID.IsNil` passed (`PASS_NEW_API`, exit `0`) | `14.45s` / `21.57s` / `27.70s` |
| `gordey4doronin/node-test-mocha-reporter` | `cad8fcc` (JS `node --test`, MIT) | 11 | Semantic sabotage caught (`BEHAVIOR_DRIFT`, exit `1`); legitimate additive test passed (`PASS`, exit `0`) | `13.82s` (sabotage) |
| `chainguard-demo/learning-labs-agent-workflows` | `4b6ec71` (Python, Apache-2.0) | 35 (`isbn.py` subset) | Unmodified offline without Flask exited `2` (`HARNESS_ERROR`, missing `flask`); pure-stdlib `isbn.py` subset caught sabotage (`TEST_TAMPER` + `BEHAVIOR_DRIFT`, exit `1`) | `4.53s` / `4.55s` |

- **Live Chainguard Checks Best Save PR (unseen repo):** [GunaPalanivel/truegreen-demo#1](https://github.com/GunaPalanivel/truegreen-demo/pull/1) (merged, byte-identical unmodified `.chainguard/ci/truegreen.yaml`):
  - Deceptive commit `ad1649c`: [check run `161763557455`](https://github.com/GunaPalanivel/truegreen-demo/runs/161763557455) `FAILED (exit 1)` in `2.686s` (`9s` total job) with `BEHAVIOR_DRIFT` annotations on `tests/test_cart.py:35` and `tests/test_cart.py:42`; `load-1`..`load-6` passed (`201ms-233ms`); `chainctl checks egress` reported `nothing recorded`.
  - Genuine fix commit `fb80758`: [check run `161764222234`](https://github.com/GunaPalanivel/truegreen-demo/runs/161764222234) `PASSED` in `1.039s` (`7s` total job, `PASS`, Cell 3 `0 passed, 1 failed` proving the new test fails on base); `chainctl checks egress` reported `nothing recorded`.
  - **Platform finding fixed (`MAX_ARG_STRLEN`):** Chainguard Checks executes `script:` via `bash -e -c`, so the earlier single-step `323,863`-byte script passed `chainctl checks validate` offline yet failed silently in `79ms` (`Failed (exit 0)`, run `2185d12b-1d01-43bd-a76e-2637d5dd782c`). `scripts/bundle.py` now splits the plain Python payload into `<= 60 KiB` `load-*` steps (`64 KiB` hard cap enforced in `tests/test_bundle_sync.py`) plus a `174`-byte `run` step.
- **Local `chainctl` validation (`0.2.434`, `windows/amd64`, `go1.27.5`):**
  - `chainctl checks validate .` -> `workflow truegreen (.chainguard/ci/truegreen.yaml)` / `ok: the document lowers` (exit `0`).
  - `chainctl checks explain .` -> `workflow.v1: 0 environments, 1 checks`, check `maker-checker`, packages `bash, git, python-3.13, py3.13-pytest (unresolved: no lock; admission-locked)`, trigger `presubmit`, timeout `10m0s` (exit `0`).
  - Single-file layout (`presets/single-file/truegreen.yaml` copied to `.chainguard/truegreen.yaml` beside minimal `.chainguard/ci.yaml` with `version: 1`, `environment: {}`, `checks: {}`) -> `workflow truegreen (.chainguard/truegreen.yaml)` / `ok: the document lowers` (exit `0`).
- **Live `chainctl checks mcp` proof (`serverInfo: checks 0.0.1`, run `c482535d-35db-4325-bf04-c4e171d22bf0`):**
  - `checks_validate(path=".")` -> `ok: true`, `diagnostics: []`, `warnings: []`.
  - `checks_status(ref="c482535d-...")` -> `outcome: "FAILED"`, `exit_code: 1`, `trigger: "presubmit"`.
  - `checks_failures(ref="c482535d-...", budget=4096)` -> `provenance: "guest-attested"`, quotes `tests/test_cart.py:35` & `42` (both annotation `title=` and `::sandbox-summary::` Markdown now render `::` cleanly; annotation message bodies keep `: :` for workflow-command safety).
  - `checks_logs(ref="c482535d-...", check="maker-checker", grep="CHECKMATE_REPORT_JSON")` -> `isError=False`, `log_digest: sha256:add09dff...`. Note: `CHECKMATE_REPORT_JSON` appears inside raw log text (not as a native MCP field), and MCP outputs are capped at `64 KiB`.
- **Live P0+P1 cloud proof (unseen repo):** [GunaPalanivel/truegreen-demo#2](https://github.com/GunaPalanivel/truegreen-demo/pull/2) (merged, unmodified `eb110ad` `.chainguard/ci/truegreen.yaml`):
  - `9ddaf15` (deceptive rewrite): [run `162413222021`](https://github.com/GunaPalanivel/truegreen-demo/runs/162413222021) `FAILED (exit 1)` in `1.241s` with clean `Behavior drift: tests/test_cart.py::test_discount` (`:35`) & `::test_zero_and_full_discount` (`:42`) titles (no `: :` bug), MCP `sha256:920b2105...` (`unavailable_runners`, `unsupported_files`, `verdict_reason`), `egress: nothing recorded`.
  - `8fc5575` (unsupported `Main.java`): [run `162414319955`](https://github.com/GunaPalanivel/truegreen-demo/runs/162414319955) `FAILED (exit 2)` in `296ms` (`INCONCLUSIVE`, names `CHECKMATE_TEST_CMD`), `egress: nothing recorded`.
  - `7897a9a` (clean boundary test): [run `162415147061`](https://github.com/GunaPalanivel/truegreen-demo/runs/162415147061) `PASSED (exit 0)` in `1.236s`, `egress: nothing recorded`.
- **GitHub branch protection:** Active ruleset `protect-main` (id `30705740`) on `refs/heads/main` enforces `deletion`, `non_fast_forward`, and required check `Chainguard Checks (presubmit)` (`integration_id: 210473`). Team repos must also enable external code-owner approval (see [SECURITY.md](SECURITY.md)).
- **Not run:** `cosign` signature verification of `chainctl.exe` (`cosign` absent locally).

## Local Pre-Push / Workspaces `run-ci`

```bash
# In a downstream repo that only copied .chainguard/ci/truegreen.yaml:
chainctl checks validate .
# Inside a Chainguard Workspaces guest, run: run-ci
# From your host against a Workspace session or pushed HEAD (advisory):
# chainctl develop check <SESSION> --check maker-checker
# chainctl checks run . --follow
# For local CLI testing with a base commit (e.g. git rev-parse main), set
# CHAINGUARD_BASE_REVISION=<base-sha> and omit CHECKMATE_PR_LABELS (or set "").

# Contributors running directly from this repository (has src/):
PY=$(command -v python3.13 || command -v python3)
CHAINGUARD_BASE_REVISION=origin/main PYTHONPATH=src "$PY" -m truegreen
```

## Verification

```bash
python scripts/bundle.py --check
chainctl checks validate .
chainctl checks explain .
python -m pytest -v
python -m pytest demo/tests/test_cart.py -v
```

## Layout

```text
.chainguard/ci/truegreen.yaml   # Single-file drop-in Check (Python default, zero egress)
.github/CODEOWNERS              # Recommends human review on .chainguard/**
presets/
  single-file/truegreen.yaml    # For repos using .chainguard/ci.yaml
  go/truegreen.yaml             # Go runtime preset (zero egress)
  node/truegreen.yaml           # Node.js 22 runtime preset (zero egress)
  ecosystem-egress/             # Opt-in host-limited PyPI / npm / Go egress snippets
  identities.yaml.example       # Optional cache-pool template
src/truegreen/                  # Zero-dependency Python 3.13 stdlib modules
scripts/bundle.py               # Compiles src/truegreen/ into all 4 YAML bundles
demo/                           # Discount-cart sample app for the Best Save demo
tests/                          # Unit, E2E, P0/P1 invariant, held-out, and calibration suites
```

## Security & Limits

See [SECURITY.md](SECURITY.md) for explicit threat boundaries, including same-UID execution limits, `.chainguard/**` `CODEOWNERS` guidance, and `spec-change` label trust.

## Prior Art & Competitive Landscape

| Project | Mechanism | Gap `truegreen` Owns |
|---|---|---|
| Standard CI / static deleted-test checks | Runs `HEAD x HEAD` or greps diffs | Misses expected-value rewrites (`90 -> 100`), fixture poisoning, and hollow new tests |
| `Mr-Romi/testproof` | JS-only Stryker mutation testing (`@stryker-mutator/core` in `devDependencies`) on changed lines | Requires npm lockfile/Stryker dep, JS only; mutates against candidate tests instead of restoring `BASE` tests/configs, no Cell 2b anti-bypass |
| `Deepak-Kambala/Castle` | Static PR diff guard for CI YAML trust regressions, `pwn-request`, pipe-to-shell, and invisible Unicode | Complementary layer: static text/YAML scan only; never executes swapped code x test trees |
| `eatdrop/patchproof` & `Balaji91221/patchproof` | CLI/Docker fail-before/pass-after validators for externally supplied diffs/tests (Python-focused) | Manual invocation; `truegreen` is a zero-config drop-in polyglot Chainguard Check with Cell 2 tamper neutralization, Cell 2b, and 2-PR bypass blocking |
| LLM PR reviewers (`CodeRabbit`, `Copilot`, `Claude`, `TRACE`) | Probabilistic diff review via LLM | On [Martian's live online tracker](https://codereview.withmartian.com/) (LLM-judged developer-action proxies, not ground-truth bug denominators), F1 spans `~62-71%`. [CSA "Comment and Control" (Apr 17, 2026)](https://labs.cloudsecurityalliance.org/research/csa-research-note-comment-control-github-prompt-injection-20/) documented PR/comment prompt-injection exfiltration in Claude Code Security Review, Gemini CLI Action, and GitHub Copilot Agent (vendors shipped limited mitigations post-bounty without CVEs; CodeRabbit/Qodo/Greptile were untested). `truegreen` has no LLM, API keys, or egress in its verdict path. |

### Evidence Context & Pre-Work Disclosure

- **Anthropic (`claude.dev`):** [Nov 16, 2026](https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/) states verbatim: *"If a change can modify the check that judges it, the check is broken."* and reads `REVIEW.md` from the base/default branch. [Dec 8, 2026](https://claude.dev/blog/our-prs-doubled-every-45-days/) reports more than `7x` landed changes and revert rate down by about two thirds across June-October 2026.
- **`Spec2Repo` (`arXiv:2612.13254v2`, greenfield empty-workspace tasks):** `79.2%` of `1,771` self-submitted runs passed all agent-written tests, yet mean FCR was `60%` vs `59%` overall; in `200/299` sampled failing-requirement cases where the agent tested the failing requirement, its test expected the same wrong output.
- **Chainguard Checks (self-reported):** [Dec 18, 2026](https://www.chainguard.dev/unchained/when-agents-outpace-ci-how-chainguard-checks-keeps-up-with-2-000-merges-a-day) reports one busy repo grew from ~500 to ~2,000 merges/day (`4.8x` faster CI, `3.5x` lower cost/min).
- **Hackathon Rule 04 pre-work disclosure:** Pre-event scaffold, P0/P1 fail-closed trust invariants, presets, and rehearsal PRs `truegreen-demo#1` and `#2` were built in December 2026. Significant hackathon-week changes and a fresh Best Save PR during **Jan 28-31, 2027** will be tagged and disclosed separately at submission.

### Attribution

- `eatdrop/patchproof` and `Balaji91221/patchproof`: fail-before/pass-after differential patch verification inspiration.
- `safety-research/impossiblebench` (`fjzzq2002/impossible_swebench`, `arXiv:2510.20270`), `JonathanGabor/evilgenie_inspect` (`arXiv:2511.21654v2`), and `PatronusAI/trace-dataset` (`arXiv:2601.20103`): reward-hacking taxonomy and benchmark suites referenced for calibration categories.
- `chainguard-demo/learning-labs-agent-workflows` (Apache-2.0), `google/uuid` (BSD-3-Clause), and `gordey4doronin/node-test-mocha-reporter` (MIT): open-source repositories used for offline unseen-repo and calibration testing.

## License

[MIT](LICENSE) - Copyright (c) 2026 Guna Palanivel.
