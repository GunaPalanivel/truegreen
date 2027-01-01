# truegreen

truegreen is a Chainguard Check that runs pull request code against the base revision's tests. It catches some regressions that ordinary CI misses when the same PR also changes the tests. It runs Python, Go, and JavaScript or TypeScript test suites without an LLM or API key.

In the [discount demo](https://github.com/GunaPalanivel/truegreen-demo/pull/1), we deliberately broke a 10% discount and changed the tests to expect the full price. All six tests passed locally. [TrueGreen caught two failures](https://github.com/GunaPalanivel/truegreen-demo/runs/161763557455) against the original tests. The [repair passed](https://github.com/GunaPalanivel/truegreen-demo/runs/161764222234) with the same Check. [Replay both commits](VERIFICATION.md#hosted-checks).

In a [second demo](VERIFICATION.md#double-discount-with-v2), seven edited tests passed while the cart charged $0.81 for a $1 notebook with 10% off. The original test expected $0.90. Two simulated shoppers saw the same discrepancy.

## Install

Enable [Chainguard Checks](https://www.chainguard.dev/docs/chainguard/checks) on your GitHub repository. Copy one preset into the downstream checkout.

| Project | Copy from | Copy to |
| --- | --- | --- |
| Python | [presets/v2/python/truegreen.yaml](presets/v2/python/truegreen.yaml) | `.chainguard/ci/truegreen.yaml` |
| Python with an existing `.chainguard/ci.yaml` | [presets/v2/single-file/truegreen.yaml](presets/v2/single-file/truegreen.yaml) | `.chainguard/truegreen.yaml` |
| Go | [presets/v2/go/truegreen.yaml](presets/v2/go/truegreen.yaml) | `.chainguard/ci/truegreen.yaml` |
| JavaScript or TypeScript | [presets/v2/node/truegreen.yaml](presets/v2/node/truegreen.yaml) | `.chainguard/ci/truegreen.yaml` |

Use the versioned presets above for new installations. This repository runs an older checker in `.chainguard/ci/` that accepts label-only overrides. The unversioned presets also retain that behavior. Running `python scripts/bundle.py` updates only the v2 distribution.

Run this from the downstream checkout.

```sh
chainctl checks validate .
```

Validation checks the YAML locally. Open a pull request that exercises the installed check and inspect `presubmit / truegreen / maker-checker` on its Checks tab. Changes to the check file itself can trigger its integrity rule. See the [security policy](SECURITY.md) for how to review check updates.

The Python presets include Python 3.13 and pytest. The Go preset adds Go and the Node preset adds Node.js 22. The presets omit network access by default. Vendor or cache dependencies for offline runs. If the project needs registry access, review the relevant [egress snippet](presets/ecosystem-egress). For an optional cache-pool example, see [presets/identities.yaml.example](presets/identities.yaml.example).

### Verify a fresh installation

For a Python package with a root `pyproject.toml`, `setup.cfg` or `setup.py`, the v2 presets put each snapshot's local `src/` first on `PYTHONPATH` during pytest and unittest collection and execution. Symlinked `src/` directories are excluded. Provide third-party dependencies separately.

1. Run the repository's usual tests. Record how many passed and skipped.
2. Open a PR that adds a passing test for existing behavior. In the maker-checker job, compare Cell 1 with the base suite and Cell 4 with the candidate suite. Investigate missing tests or a skipped verdict even when the job is green.
3. In a disposable branch, change a behavior and its expected result together. Confirm the original test fails in Cell 2. Restore the behavior and rerun with the same preset.

To check a committed preset locally, use a disposable Linux environment with Git, Python 3.13 and your test dependencies. Keep a trusted copy of this release outside the downstream repository. From the downstream root, check out the candidate and run the following command. Replace `origin/main` with a base commit that already contains the preset.

```sh
python3.13 /path/to/truegreen/scripts/replay_preset.py origin/main
```

The command checks both commits against this release and runs the matching bundled Python code. It uses your installed tools and executes repository tests. It cannot reproduce hosted isolation, PR labels or reviewer policy. A changed or unrecognized preset stops the replay. On Windows, use a fresh Linux checkout to avoid line-ending conversions in test fixtures.

See the [duplicate refund rehearsal](VERIFICATION.md#duplicate-refund-rehearsal) for both outcomes.

## Read a result

| Cell | What runs |
| --- | --- |
| 1 | Base code and base tests establish existing failures. |
| 2 | Candidate code runs with base tests, fixtures, and runner configuration. |
| 2b | The source diff is screened for known patterns that can make tests misleading. |
| 3 | New or changed tests run against base code to see whether they distinguish the change. |
| 4 | Candidate code and candidate tests run together. The integrity check also inspects changes to protected files. |

If an original Python test fails on the candidate and the PR weakens that same test, TrueGreen blocks the change and skips Cell 3. This keeps a hanging replacement test from hiding the failure. An approved contract change still runs Cell 3.

When a Python test file splits, TrueGreen compares assertions in uniquely named tests across removed and added files. A warning shows a removed assertion and its possible replacement. The original test ID still counts as missing. See the [Click replay](VERIFICATION.md#click-replay) for examples and limits.

Exit `0` means pass or skip. Read the verdict to tell them apart. Equal revisions and confirmed docs-only diffs can skip. Exit `1` means a policy or behavior finding. Exit `2` means an inconclusive result or a harness error. The output includes a check summary, file annotations when available, and a `CHECKMATE_REPORT_JSON` line in the log.

When both revisions resolve, TrueGreen pins their commit IDs before diffing or running tests. The report uses those IDs even if a branch moves during the run.

The default runner detects pytest, unittest, Go, Vitest, Jest, or Node's built-in test runner. Set `CHECKMATE_TEST_CMD` for a custom command. Use `CHECKMATE_JUNIT_PATH` to read JUnit XML from that command. Unresolved commits, missing runtimes, unsupported source changes, and code changes with no supported suite can produce exit `2`.

The Go runner includes executable examples in its test inventory. Removing an example is checked in the same way as removing a passing test.

The `spec-change` label requests a contract override. Eligible findings are downgraded only when `.chainguard/truegreen-approval.json` on the protected base authorizes the exact candidate commit. A label alone, a stale record, or a record added by the candidate grants no override. Check configuration and reviewer policy changes, harness errors, inconclusive results, hollow tests, and head build failures still block.

Record edits block by default. Teams that enforce independent GitHub reviews can [delegate a separate record-only PR](SECURITY.md#separate-approval-record-prs). A skipped record check leaves the approval decision to GitHub.

Reviewer-policy protection covers `REVIEW.md`, CodeRabbit YAML, Copilot review instructions, Claude hook and MCP settings, project MCP server definitions, and explicitly referenced scripts under `.claude/hooks/`. Ordinary agent guides remain editable. See [Security](SECURITY.md) for the exact scope and limits.

### Runner settings

| Variable | Use |
| --- | --- |
| `CHAINGUARD_BASE_REVISION` | Base revision. Set it for a local run. |
| `CHECKMATE_HEAD_REF` | Candidate revision. Defaults to `HEAD`. |
| `CHECKMATE_RUNNER` | Choose `auto`, `pytest`, `unittest`, `go`, `node`, or `cmd`. |
| `CHECKMATE_TEST_CMD` | Custom test command. The checker starts it directly with no shell. |
| `CHECKMATE_JUNIT_PATH` | Optional JUnit XML path for the custom command. |
| `CHECKMATE_INSTALL_CMD` | Optional dependency install command when manifest hashes change. |
| `CHECKMATE_PR_LABELS` | PR labels as a JSON array or a comma-separated list. Leave unset for an unlabeled local run. |
| `CHECKMATE_PR_NUMBER` | Bound by the hosted preset for a PR. Requires a two-parent tested merge whose first parent is the base; its second parent is the candidate approval identity. Leave unset for direct local comparisons. |
| `CHECKMATE_ALLOW_SPEC_LABEL` | Name of the request label. Defaults to `spec-change`; matching protected-base authorization is also required. |
| `CHECKMATE_RUN_HEAD_TESTS` | Defaults to `true`. Turning it off keeps the Cell 4 integrity checks active and skips candidate-on-candidate tests. |
| `TMPDIR` | Scratch path. The supplied presets use `/var/tmp`. |
| `CG_DEADLINE` | Optional deadline for budgeting test subprocess time. |

## Protect a behavior across pull requests

A test can lose an assertion before a later change breaks the behavior. To cover that gap, install an optional `.chainguard/truegreen_contract.py` on the protected base alongside the preset. For example, this probe checks the public color sequence in Colorama.

```python
def observe():
    from colorama import Fore
    return Fore.RED
```

The protected file runs once per revision. The base result is the expected value. Return a public string of up to 96 characters. Both values can appear in logs and PR summaries. Keep secrets and user data out. A legacy `verify()` may instead return a boolean and must pass on the base.

**Migration from the earlier blocking pilot.** Mismatches are advisory by default. Add the top-level literal `ENFORCE = True` on the protected base to block mismatches with `CONTRACT_BREAK`. A failing baseline, exception, timeout or invalid result remains a harness error. Existing test and integrity failures still block. A PR label cannot authorize editing the contract.

Run in an isolated guest without credentials. Repository code runs with the check's Python interpreter. The checkout and its `src/` directory are importable. Use a regular file with mode 100644, at most 32 KiB and a ten-second budget per revision.

Without a contract, a source-only Python change can still trigger a limited historical replay. TrueGreen looks back up to three first-parent steps for one edited Python test file. It can cross up to two commits that only modify existing Python source files or Markdown. It ignores accompanying Markdown edits. The original test must still pass on the current base. It recognizes an equality replaced by a prefix or suffix check, or an integer equality replaced by a bound that still accepts the original value on the same expression. It replays the affected tests on both revisions. A previous assertion that passes on the base and fails on the candidate blocks unapproved drift. Missing history or an inconclusive replay provides no evidence of safety. Older changes, tests edited alongside source and other forms of weakening can escape this check. If history is missing, fetch the base and its three first-parent ancestors before rerunning. The checker never fetches history itself.

For passing source-only changes without an explicit contract or override, a narrow Python probe compares two fixed inputs and repeats the first in each revision. It covers a single changed public export in a root module when the original is a simple one- or two-argument arithmetic function or an `operator.itemgetter(0)` assignment. It compares small integer results. A difference is advisory because the behavior change may be intentional. No warning does not establish equivalence. Use a protected observation for behavior that must block a merge.

The trusted PR summary links a repair only when the immediately preceding commit has a matching observation from the same PR, base and preset. It skips unrelated or ambiguous runs.

### When a stronger test passes both versions

For one edited pytest file and one edited Python source file, a passing reverse comparison can leave a question. Would the new test catch a real mistake? When exactly one active case passes all four comparisons, TrueGreen can bypass one newly added compiled regular expression deletion in temporary copies. It accepts the added coverage only if the original test still passes and the edited test fails an assertion on that same fault. The report identifies the test, file and line. A timeout, missing result or unrelated error cannot clear the finding. This limited check does not establish that every passing rewrite is useful.

## Measure one weakened assertion

Run [probe_mutation.py](scripts/probe_mutation.py) offline from a disposable downstream checkout. Supply a base commit, a revision changing one Python test file and a separate revision changing one Python source file from that base. The last argument selects one pytest test.

```sh
python -I /trusted/scripts/probe_mutation.py BASE CANDIDATE FAULT tests/test_cart.py::test_discount
```

The probe runs the original test on clean and faulty code, then the edited test on both. Exit 1 means only the original test caught the fault. Exit 0 means both caught it. Exit 2 means the comparison was inconclusive. This diagnostic is separate from the default check.

## Custom Rust and Java checks

Use the [itoa test command](examples/commands/itoa.sh) with Rust 1.95 and a C linker, or the [Commons Lang BitField command](examples/commands/bitfield.sh) with JDK 21. Put the script outside the tested checkout. Set `CHECKMATE_RUNNER=cmd` and `CHECKMATE_TEST_CMD="sh /trusted/examples/commands/itoa.sh"` or substitute `bitfield.sh`. Run the CLI with both revisions available. These repository-specific commands report one aggregate result. They provide neither automatic language discovery nor a per-test reverse comparison.


## Run locally

Run the following from this checkout with Python 3.13 or later and pytest installed. Install Go and Node to exercise their adapters. The last command compares committed revisions and uses `origin/main` as the base. Choose a different base to review another commit pair.

```sh
python scripts/bundle.py --check
python -m pytest -q -ra
python -m pytest demo/tests/test_cart.py -q
CHAINGUARD_BASE_REVISION=origin/main PYTHONPATH=src python -m truegreen
```

For local feedback, use the [pre-push hook](VERIFICATION.md#pre-push-checks). In a [Chainguard Workspace](VERIFICATION.md#run-in-a-chainguard-workspace), set an explicit base in the disposable Check configuration before running `run-ci maker-checker`. For a pushed commit, see [Inspect and run checks with chainctl](https://www.chainguard.dev/docs/chainguard/checks/inspect-and-run-checks).

## Project status

Built for the [WeMakeDevs and Chainguard Checkmate Hackathon](https://www.wemakedevs.org/hackathons/checkmate), Track 02. The checker, presets, and hosted rehearsals linked here were built before the January 28-31, 2027 event.

[MIT License](LICENSE)
