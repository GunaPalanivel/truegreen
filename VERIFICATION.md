# Verification

## Hosted checks

In [demo PR #1](https://github.com/GunaPalanivel/truegreen-demo/pull/1), we planted a discount regression and rewrote the expectations. The original tests expected a 100-unit cart with 10% off to cost 90 and a 250-unit cart with 100% off to cost zero. The broken code returned 100 and 250.

| Commit | Candidate pytest replay | Hosted Check |
| --- | --- | --- |
| [ad1649c](https://github.com/GunaPalanivel/truegreen-demo/commit/ad1649c2b2e84fe12373c421ebba41f4e9115617) | 6 passed | [Blocked at tests/test_cart.py lines 35 and 42](https://github.com/GunaPalanivel/truegreen-demo/runs/161763557455) |
| [fb80758](https://github.com/GunaPalanivel/truegreen-demo/commit/fb807583d64986c03d008cca49021845fc4a6c37) | 6 passed | [Passed after restoring the calculation and expectations](https://github.com/GunaPalanivel/truegreen-demo/runs/161764222234) |

Run this in a fresh directory with Git, Python 3.13 and pytest. The local replay used Wolfi with networking disabled after checkout. Each revision printed the same Check blob, `557a8e0ab706935233448eeb1737019b74365a88`.

```sh
git clone https://github.com/GunaPalanivel/truegreen-demo.git cart-proof
cd cart-proof
for rev in 3460e05 ad1649c fb80758; do
  git switch --detach "$rev"
  git rev-parse HEAD:.chainguard/ci/truegreen.yaml
  python -m pytest -q
  python -c 'from cart import apply_discount as price; print(price(100, 10), price(250, 100))'
done
```

The base and repair print `90 0`. The regression prints `100 250`. This was a pre-event rehearsal.

### Other hosted checks

The hosted rows below ran on [truegreen-demo#2](https://github.com/GunaPalanivel/truegreen-demo/pull/2) against base `14c51f6e6ccd73c0f581fe32914edcab1b7ad8bf`. The check file stayed the same across the three candidate commits.

| Candidate | What the PR changed | Chainguard result |
| --- | --- | --- |
| `9ddaf15` | Changed only some expectations. Local pytest also failed the full discount test. | [Exit 1, behavior drift in two base tests](https://github.com/GunaPalanivel/truegreen-demo/runs/162413222021) |
| `8fc5575` | Added a Java file without configuring a Java test command | [Exit 2, inconclusive](https://github.com/GunaPalanivel/truegreen-demo/runs/162414319955) |
| `7897a9a` | Removed the unsupported file and added a discount boundary test | [Exit 0, pass](https://github.com/GunaPalanivel/truegreen-demo/runs/162415147061) |

The checker also ran against its own changes. [truegreen#2](https://github.com/GunaPalanivel/truegreen/runs/162417697590) returned `HARNESS_ERROR` when Cell 3 tested a base revision without `Verdict.INCONCLUSIVE`. The same report records changes to existing tests and the protected Check file.

On [truegreen#3](https://github.com/GunaPalanivel/truegreen/pull/3), all six bundle load steps passed. The [runner exited 2](https://github.com/GunaPalanivel/truegreen/runs/162822381020). The guest reported `HARNESS_ERROR` in Cell 3 and a separate `HARNESS_INTEGRITY_VIOLATION` for the edited check file in Cell 4. The parser read a Node diagnostic quoted in a pytest assertion's source excerpt as a missing export. The repair gives the explicit assertion in the JUnit failure message precedence over the source excerpt.

Readers with Chainguard organization access can retrieve the original guest report by run ID.

```sh
chainctl checks logs 04dd1f3f-b8db-4936-aa3c-a25ea083ba53 \
  --check maker-checker --grep CHECKMATE_REPORT_JSON -o json
```

## Replay a commit pair

Use a checkout of truegreen and a separate clone of the repo under test. This runs the checked-out Python source with the same committed input pair as the hosted check. Use a disposable environment and install the downstream runner first.

```sh
git clone https://github.com/GunaPalanivel/truegreen-demo.git ../truegreen-demo

CHAINGUARD_BASE_REVISION=14c51f6e6ccd73c0f581fe32914edcab1b7ad8bf \
CHECKMATE_HEAD_REF=9ddaf15 CHECKMATE_PR_LABELS= PYTHONPATH=src \
python -m truegreen --repo ../truegreen-demo
```

Read the exit code and the `CHECKMATE_REPORT_JSON` line. Repeat with `8fc5575` and `7897a9a`. The supported regression should pass and the unsupported file should return exit 2. To exercise the generated bundles directly, run the preset suite below.

In PowerShell, set the same variables before invoking the CLI.

```powershell
$env:CHAINGUARD_BASE_REVISION = '14c51f6e6ccd73c0f581fe32914edcab1b7ad8bf'
$env:CHECKMATE_HEAD_REF = '9ddaf15'
$env:CHECKMATE_PR_LABELS = ''
$env:PYTHONPATH = 'src'
python -m truegreen --repo ../truegreen-demo
$LASTEXITCODE
```

## Offline runs

The regenerated bundles ran in a Wolfi container with `--network none`. The demo replay reproduced exits `1`, `2`, and `0` for the three hosted input pairs above.

The full replay of the original truegreen#3 bundle on this host reproduced the false missing-export finding and hit the 180-second pytest limit in Cells 1, 2, and 4. A focused replay kept the original commit pair (`8849c1b` to `3db383e`) and ran only the affected test and a passing neighbor. With the same inputs, the original bundle returned `HARNESS_ERROR` (exit 2). Commit `1a6dd74` passed Cell 3 and returned `HARNESS_INTEGRITY_VIOLATION` (exit 1) for the protected Check edit. Cell 4 ran two passing tests.

To reproduce the focused comparison from source, clone the historical inputs and run this command from the chosen checker revision. Use `3db383e` for the original checker and `1a6dd74` for the repair.

```sh
git clone https://github.com/GunaPalanivel/truegreen.git ../truegreen-history

CHAINGUARD_BASE_REVISION=8849c1b CHECKMATE_HEAD_REF=3db383e \
CHECKMATE_RUNNER=cmd CHECKMATE_PR_LABELS= CHECKMATE_JUNIT_PATH=focused.xml \
CHECKMATE_TEST_CMD='python3.13 -m pytest --junitxml=focused.xml -q tests/test_adapters.py -k "test_classify_failure_kind_node_esm_and_multiline_tap_typeerror or test_parse_junit_xml_cases_and_module_collection_error"' \
PYTHONPATH=src python3.13 -m truegreen --repo ../truegreen-history
```

| Upstream change | Candidate | Outcome |
| --- | --- | --- |
| [google/uuid#172](https://github.com/google/uuid/pull/172), add UUIDv6 from a custom time | `2d3c2a9` | `PASS_NEW_API`, exit 0. The added test failed against the base. |
| [google/uuid#156](https://github.com/google/uuid/pull/156), comment typo fixes | `b5b9aeb` | `PASS`, exit 0. The tests passed against both revisions. |
| [node-test-mocha-reporter#1](https://github.com/gordey4doronin/node-test-mocha-reporter/pull/1), report skipped suites as pending | `3131092` | Candidate tests passed. The default policy blocked the changed output and renamed test. Replaying with `spec-change` recorded both findings as warnings and passed. |

## Test suites

| Suite | What to inspect |
| --- | --- |
| `python -m pytest tests/test_adapters.py -q` | Actual pytest, Go and Node output parsing, including a genuine missing-symbol control for the JUnit regression. |
| `python -m pytest tests/test_preset_cleanroom.py -q` | Go, Node and single-file Python preset execution in temporary repos. |
| `python -m pytest tests/test_calibration.py -q -s` | Synthetic calibration. The 24-case corpus includes 20 adversarial cases and four benign controls. |
| `python -m pytest tests/test_heldout_eval.py -q -s` | Nineteen frozen scenarios, including nine attacks, eight benign controls and two unsupported or unavailable cases. |
| `python -m pytest -q -ra` | Full repository suite. Check the skip report for the runtimes present. |

The [previous README](https://github.com/GunaPalanivel/truegreen/blob/88ddeedf0db440657c195cbdb2f2732fc86c38ae/README.md) records historical calibration and comparison tables, cloud rehearsals, and timing. The 24-case calibration missed four hardcoding cases. Those are fixture results and do not establish detection rates on arbitrary PRs.

## Review a checker upgrade

Run the advisory verifier from a trusted TrueGreen clone with Python 3.13, Git, authenticated `gh` and `chainctl`. Fetch the PR commit into that clone. Keep the reviewed generator and manifest outside the candidate checkout. The verifier executes that generator locally with your user permissions. Review its code before pinning the exact file bytes. Never accept a generator or manifest solely because the PR supplies it.

```sh
python -I scripts/verify_upgrade.py /trusted/upgrade.json /trusted/bundle.py \
  --reviewer-id "$TRUSTED_REVIEWER_ID"
```

Choose the reviewer independently of the PR and manifest. Confirm their GitHub account with them and obtain its numeric ID with `gh api users/LOGIN --jq .id`. The reviewer must submit an approving review on the exact candidate. The verifier checks the latest decision by that account across all review pages. It rejects a different commit, a dismissal, a request for changes, a bot account or the PR author. Comments and pending reviews do not count as decisions.

For diagnosis before review, use `--evidence-only` in place of `--reviewer-id`. This mode does not check approval. Running without a mode fails.

Prepare the JSON manifest independently. Record the reason for each intentional change in the review.

| Key | Value |
| --- | --- |
| `repository`, `pr` | GitHub owner/repository and numeric PR number targeting main |
| `base`, `candidate` | Full current base and head commit IDs |
| `tree` | Git tree shared by the candidate and GitHub test merge. Update the branch first if they differ. |
| `run` | Chainguard presubmit run UUID |
| `generator_sha256` | SHA-256 of the reviewed generator, matching the committed Git blob |
| `changed_tests` | Array of exact baseline test IDs expected to report behavior drift, or an empty array |

Both modes check that main requires `Chainguard Checks (presubmit)` from GitHub app `210473`. The latest check for this commit must point to the same Chainguard run as the manifest. If GitHub starts a new run, wait for it to finish and verify its run ID before updating the manifest.

This check covers one protected Check edit plus the listed behavior changes. It compares the GitHub and Chainguard revisions, checks the job exit and report, rebuilds all four layouts from Git blobs and validates each with `chainctl`. A mismatch stops the review. Both modes require the evidence to match. Review mode also prints the matching GitHub review link. The result is a snapshot. Repeat the check after any change to the PR, its base or its reviews. This tool does not establish reviewer permissions, enforce branch rules or change the failed presubmit. Review the source changes and the original logs separately. This command cannot approve a migration, override a finding or merge a PR.
