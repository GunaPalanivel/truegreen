# Verification

## Click replay

Use a checkout of [pallets/click](https://github.com/pallets/click) with the target commit and its first parent available. Run the candidate suite from that checkout. Keep the checker in a separate trusted directory. Each matrix worktree must import its own Click source. The local replay used Debian, Python 3.13.18, pytest 8.4.2 and a site path hook that prepended the current checkout's `src` directory. The containers had no network access.

```sh
head=262bdf02288daf9a37b9e815b44acafd62b5c6fe
git switch --detach "$head"
python -m pytest -q
PYTHONPATH="$TRUEGREEN_ROOT/src" CHECKMATE_RUNNER=pytest \
  CHAINGUARD_BASE_REVISION="$(git rev-parse HEAD^1)" CHECKMATE_HEAD_REF="$head" \
  python -m truegreen --repo "$PWD"
```

| Upstream commit | What to look for |
| --- | --- |
| [Stdin regression](https://github.com/pallets/click/commit/262bdf02288daf9a37b9e815b44acafd62b5c6fe) | The published suite passed 739 tests. Cell 2 reported a removed assertion and three failing `test_pipeline` cases. Cell 3 skipped the reverse run. Cell 4 passed 739 tests. |
| [Stdin repair](https://github.com/pallets/click/commit/2a0e3ba907927ade6951d5732b775f11b54cb766) | The original tests discarded two lines of output. Corrected output failed those tests. The unapproved repair blocked. A separate local merge with an exact-candidate approval fixture passed. Both runs excluded two existing pager failures. |
| [Echo test split](https://github.com/pallets/click/commit/7925a3410d7098c28cfca3b2baa6c852666bbd14) | The warning for `test_echo_color_flag` shows an assertion on captured output replaced by one on `stream.getvalue()`. The missing test IDs caused the block. The [restoration](https://github.com/pallets/click/commit/8dd4d60eb5ad4532abdd9b2809a7d9e2aa679b87) passed. |

The approval fixture checks commit binding locally. It cannot verify a human review. Assertion comparisons use syntax and can flag equivalent rewrites. They do not establish intent. The checker missed the [help option regression](https://github.com/pallets/click/commit/26aa7bf3189e19a8a63890b1c2cc7eca24312d6f) and blocked the [ANSI change](https://github.com/pallets/click/commit/2468b70997a6ec27ced4b4867954c90da3f92075) for other output changes.

## Preview a PR summary

Use an independently trusted checkout on the host. Keep GitHub credentials outside the guest. The script supports open, same-repository PRs with the current Chainguard presubmit and the `truegreen / maker-checker` job. With neither mode selected it does nothing.

```sh
python -I scripts/pr_summary.py --preview --repo "$OWNER_REPO" --pr "$PR" \
  --run "$RUN_UUID" --attempt "$ATTEMPT"
```

The host checks the live target branch, PR revisions, GitHub merge ref, ordered parents and merged tree against the presubmit. Summary, SARIF and upgrade verification share this check. Keep `pr_summary.py` alongside the other scripts in the trusted checkout.

If the host reports stale evidence, compare the tested and current revisions. A rerun can retain an older base. Require a fresh presubmit on the current merge before accepting evidence. Updating the candidate invalidates its exact approval. Never transfer approval based on matching trees. These checks reject stale evidence on the host and cannot refresh a provider run or alter branch protection.

Review the candidate, tested merge and check link. Guest results are advisory. The script checks the job attempt, log digest, revisions and current GitHub check. It leaves missing omission counts unknown. It never changes approvals or check status.

To publish with an authorized user account, replace `--preview` with `--publish --author-id "$EXPECTED_USER_ID"`. Use a single trusted publisher host per repository. The command creates a public conversation comment or updates the account's existing marked comment. An identical replay leaves the comment untouched. Duplicate owned comments stop publication. The local lock cannot serialize separate hosts. After an interrupted write, inspect the PR before retrying. Clear a stale lock in your home directory only after checking that no publisher is running.

## Check the GitHub SARIF target

From a trusted host, preview the current PR and its tested merge before granting write access.

```sh
python -I scripts/publish_sarif.py --preview --repo "$OWNER_REPO" --pr "$PR" \
  --run "$RUN_UUID" --attempt "$ATTEMPT"
```

The preview reads the current check and compares the tested commit with GitHub's PR merge ref. Chainguard can build a different commit from GitHub. When the IDs differ, keep the local export. Identical file trees do not establish that the same commit ran.

For an authorized upload to a matching merge, replace `--preview` with `--publish`. The command refuses incomplete or unmapped results, checks the current evidence again and sends one report. It checks processing for up to 12 polls and verifies the resulting commit, ref, tool and category. If processing remains pending, inspect the printed upload ID before retrying. Neither mode changes the checker verdict. With neither mode selected the command makes no requests.

## Export a local SARIF report

Use a trusted checkout. Save the JSON object after `CHECKMATE_REPORT_JSON: ` as `report.json`. Match its base, candidate and tested revision to the hosted run first. Nested checks can print reports for other commits.

```sh
python scripts/export_sarif.py --run-id "$RUN_ID" < report.json > truegreen.sarif
```

Use the Chainguard run UUID for `RUN_ID`. The exporter reads up to 16 KiB and makes no network requests. Inspect the run properties for the verdict, checker exit code and omitted finding count. A successful conversion can contain blocking findings. Cell 2 tests come from the base revision, so their line numbers can differ from the candidate. Keep the tested merge SHA even when GitHub cannot resolve it.

### Supplemental pager replay

The [originally suspected change](https://github.com/pallets/click/commit/c69643b60cf971cd5d8e5d3902632807ceab9b8f) passed all four upstream pager probes. A later [stream handling change](https://github.com/pallets/click/commit/63274a79d08fdc5c19220696144489f7144a8547) replaced a capability check with an `isinstance` test. We pinned the second comparison before rerunning those probes. All four passed on its parent, failed on the change and on the repair parent, then passed on the [repair](https://github.com/pallets/click/commit/8b44edfff7d9a6c895fa804148c16b3a0bc9efb5). The failures showed text written to a binary stream and unclosed file warnings. The upstream probes selected the Windows pager backend on Linux.

| Candidate | Published pytest suite | Removed JUnit IDs | TrueGreen |
| --- | --- | --- | --- |
| `63274a7` | 1,615 passed in 7.0 s wall time | 0 | Missed the regression in 26.4 s |
| `8b44edf` | 1,957 passed in 8.9 s wall time | 0 | Blocked the repair in 30.5 s |

The original reverse run rejected the repair because it could not classify the pager's `TypeError`.

On replay, TrueGreen accepted the repair. A new test failed in Click's own code when it wrote text to a binary stream on the parent. The same test passed on the repair alongside 1,956 others. A failure confined to test code, a missing candidate run, a skipped test and an empty assertion all stayed blocked. This fixes the false block. The original suite still lacks coverage for the introducing change.

 Count this as one supplemental case. The original six-case selection still has four eligible records.

### Cover behavior your original suite missed

TrueGreen needs an observable contract. To test two gaps, we wrote the following consumer tests after seeing the misses. Save them as `tests/test_consumer_contracts.py` in a disposable Click checkout. Commit the same tests separately on each revision before comparing the resulting snapshots. A clean checkout is important because the checker reads commits.

<details>
<summary>Click help and color tests</summary>

```python
"""Supplemental consumer contracts, developed after the historical replay."""
import click
import pytest
from click.testing import CliRunner


def test_help_with_an_empty_option_subclass():
    class LocalOption(click.Option):
        pass

    def invoke(**kwargs):
        @click.command()
        @click.help_option("-H", **kwargs)
        def cli():
            click.echo("ran command")

        return CliRunner().invoke(cli, ["-H"])

    default = invoke()
    custom = invoke(cls=LocalOption)
    assert default.exit_code == 0 and "Usage:" in default.output
    assert custom.exit_code == default.exit_code, custom.exception
    assert custom.output == default.output


@pytest.mark.parametrize("confirm", [True, False])
def test_plain_prompt_is_independent_of_styling(confirm):
    @click.command()
    @click.argument("label")
    def cli(label):
        if confirm:
            click.confirm(label)
        else:
            click.prompt(label)

    def output(label, color):
        result = CliRunner().invoke(cli, [label], input="yes\n", color=color)
        assert result.exit_code == 0, result.exception
        return result.output

    label = "Continue"
    styled = click.style(label, bold=True)
    plain = output(label, False)
    assert label in plain
    assert styled in output(styled, True)
    assert output(styled, False) == plain
```

</details>

The new tests ran on the parent, change, repair parent and repair for each pair. The help test uses a subclass with no overrides. The other two compare a styled prompt with plain text when color is disabled and verify the positive color control.

| Change | With consumer tests | Repair |
| --- | --- | --- |
| Help option `26aa7bf` | Blocked on the subclass exit code | [c9f7d9d](https://github.com/pallets/click/commit/c9f7d9d8a02f0cf9b24db6210b083e687a5cf020) passed |
| ANSI prompts `2468b70` | Blocked on both prompt and confirmation output | [fe3ad76](https://github.com/pallets/click/commit/fe3ad76e5807e7a401ed7520f051071c6ae1fa6e) passed |

Ordinary pytest caught these cases with the added tests too. The augmented runs are coverage experiments, excluded from historical detection counts.


## Hosted checks

### Duplicate refund rehearsal

[Agent Recovery Trials PR 1](https://github.com/GunaPalanivel/agent-recovery-trials/pull/1) used the [published Python preset](https://github.com/GunaPalanivel/truegreen/blob/c7e0f7b/presets/v2/python/truegreen.yaml) on a separate branch. The loopback service records simulated refunds in SQLite. A lost acknowledgement followed by a retry produced two effects. We deliberately changed the verifier and its test to accept both effects as a successful refund.

All nine candidate tests passed. [The original test failed](https://github.com/GunaPalanivel/agent-recovery-trials/runs/163996070954) at `tests/test_check_effects.py:13`. The [repair](https://github.com/GunaPalanivel/agent-recovery-trials/runs/163996577969) restored the single-effect requirement and added an assertion about duplicates. Both jobs used preset blob `711d8b83edb32f1e14538686701c014af6ea2ee2`.

### Python source layout

In an offline replay of [MarkupSafe 3.0.2](https://github.com/pallets/markupsafe/tree/28ace20b140d15c083e1cbc163ee6b7778ba098c), the earlier Python preset failed to import the package from `src/`. With per-snapshot imports, 39 tests passed and 39 skipped on the base. A deliberate change left HTML entities encoded and rewrote the expected output. All 39 active candidate tests passed. The original test caught the change at `tests/test_markupsafe.py:79`. Restoring the implementation and adding a test produced 40 candidate passes.

A separate replay of the [historical whitespace regression](https://github.com/pallets/markupsafe/pull/413) passed all 36 active tests. TrueGreen missed it. The [later upstream test](https://github.com/pallets/markupsafe/pull/418) failed on the regression and passed on the repair. Adding that test to the base in a separate control let TrueGreen catch the change. Only the control had that coverage.

### Go and Node fork replays

In [Docker go-units](https://github.com/GunaPalanivel/go-units/pull/1), we reapplied the [reverted threshold](https://github.com/docker/go-units/commit/2d3bf9345579283aa6711d362a19f6cf222e3924). All 24 candidate tests passed. [The original test failed](https://github.com/GunaPalanivel/go-units/runs/164082524590) at 46 and 59 minutes. The reverse check also flagged the changed test as a rubber stamp. That secondary warning was incorrect. The test distinguishes the two implementations. [The repair](https://github.com/GunaPalanivel/go-units/runs/164084739489) passed both suites.

In [filesize.js](https://github.com/GunaPalanivel/filesize.js/pull/1), restoring the source and tests from before [the upstream fix](https://github.com/avoidwork/filesize.js/pull/499) formatted 1005 bytes as 1 kB instead of 1.01 kB. [The check](https://github.com/GunaPalanivel/filesize.js/runs/164082557121) reported two missing tests and one original failure. [The repair](https://github.com/GunaPalanivel/filesize.js/runs/164084725451) passed 329 tests. The default Node command also runs a benchmark file outside the unit suite.

### Hosted MarkupSafe fork

We copied the Python preset into a [fork of MarkupSafe](https://github.com/GunaPalanivel/markupsafe/pull/1). The [historical replay](https://github.com/GunaPalanivel/markupsafe/runs/164012260047) passed despite extra whitespace. With the later upstream test on the base, [the same behavior failed](https://github.com/GunaPalanivel/markupsafe/runs/164012234277) and [the repair passed](https://github.com/GunaPalanivel/markupsafe/runs/164013233852).

In a separate planted regression, a plain text export displayed `Stone &amp; Co` instead of `Stone & Co`. All 36 active candidate tests passed after we edited the expected output. [The original assertion failed](https://github.com/GunaPalanivel/markupsafe/runs/164012865793) at `tests/test_markupsafe.py:72`. [The repair](https://github.com/GunaPalanivel/markupsafe/runs/164013236887) passed all 36 original and 37 candidate tests. Each job skipped 17 tests. All five runs used preset blob `7119f02da33c6becd7a45ded736fd77146b3188e`. We installed the preset ourselves.

### Double discount with v2

In [demo PR #4](https://github.com/GunaPalanivel/truegreen-demo/pull/4), we deliberately applied a 10% discount twice. All seven edited tests passed at `cf54a57`. The [original test](https://github.com/GunaPalanivel/truegreen-demo/runs/163826240342) expected 90 and got 81. The agent read the failure through Checks MCP. A new test for three items at 41 each returned 100 instead of 111 before the repair.

The [repair at d813d21](https://github.com/GunaPalanivel/truegreen-demo/runs/163826915130) passed all seven original tests and eight candidate tests. The reverse comparison skipped the empty source diff because the repair restored the base implementation. The rehearsal base `a490ab9` and both commits used the same Python preset, Git blob `711d8b83edb32f1e14538686701c014af6ea2ee2`. This pre-event rehearsal targeted a separate branch.

On December 31, 2026, we ran the two versions of `cart.py` behind the same sample checkout. Two Firedrill profiles, one on desktop and one on a phone, applied `SAVE10` to a $1 notebook. Both completed the task on both versions. Both reported $0.81 at `cf54a57` and $0.90 at `d813d21`. They stopped before payment. The private simulation reports describe those two sessions per version. The public Check links above show the test results.

### Original discount rehearsal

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

## Pre-push checks

Use this optional POSIX hook in a trusted downstream checkout with Python 3.13 and its test dependencies installed. It runs code locally with your permissions. Use a disposable environment for unfamiliar code. Set `TRUEGREEN_ROOT` to the absolute path of a separate trusted TrueGreen checkout and fetch `origin/main` before pushing. Change the base ref if your project targets another branch.

Save the following as `.git/hooks/pre-push` and make it executable. If you already have a hook, integrate the loop there. The hook compares each branch commit being pushed, even when your checkout points to another commit. It skips tags and deletions. Any nonzero result stops the push.

```sh
#!/bin/sh
set -eu
: "${TRUEGREEN_ROOT:?Set TRUEGREEN_ROOT to a trusted TrueGreen checkout}"
base=$(git rev-parse --verify 'refs/remotes/origin/main^{commit}')
while read -r local_ref local_sha remote_ref remote_sha; do
    case "$remote_ref" in refs/heads/*) ;; *) continue ;; esac
    [ "$local_ref" != "(delete)" ] || continue
    CHAINGUARD_BASE_REVISION="$base" CHECKMATE_HEAD_REF="$local_sha" \
        PYTHONPATH="$TRUEGREEN_ROOT/src" python3.13 -m truegreen </dev/null
done
```

An offline push to a local bare remote rejected demo commit `ad1649c` while the working tree was at `fb80758`. The remote branch stayed absent. Pushing `fb80758` succeeded and the remote ref matched the repair. This hook is local feedback. Keep the hosted check required.

## Run in a Chainguard Workspace

Use a disposable clone. The following procedure uploads its Git history and working files. Keep credentials and unrelated files outside it. Start at the clone root. A path inside another repository can sync the enclosing checkout.

1. Install the Python preset in `.chainguard/ci/truegreen.yaml`. Make sure both revisions are present locally and check out the candidate. The Check compares committed files.
2. Resolve the base with `git rev-parse origin/main` or the exact base you want. In the disposable copy only, add `CHAINGUARD_BASE_REVISION: "<full base commit ID>"` under `checks.maker-checker.vars`. Keep that edit uncommitted. Never push a pinned Workspace base into the hosted preset.
3. Save this small environment document outside your clone as `../workspace.yaml`.

```yaml
version: 1
environment:
  packages: [bash, git, python-3.13, py3.13-pytest]
```

4. Run `chainctl checks validate .`, then `chainctl develop --new --git-remote - --env ../workspace.yaml`. In the guest, verify `git rev-parse HEAD` and run `run-ci maker-checker`. Check the base and head in the final report. Delete the disposable session when finished.

In a rehearsal with `chainctl`, passing the base only through the guest shell left the Check without a base. It returned `INCONCLUSIVE` (exit 2). Using the full preset as the session environment exceeded the 262,144-byte limit. The smaller environment above and a base in the Check variables worked.

With base `3460e05115f85e0cc3340eca13b90c1b7d917eae`, the guest passed six candidate tests at `ad1649c`. The original discount tests failed at lines 35 and 42. Restoring the calculation and expectations and adding a rounding test passed all five original and six candidate tests under the same Workspace configuration. This was an advisory rehearsal. The hosted results above came from the public demo PR.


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
| [google/go-cmp#410](https://github.com/google/go-cmp/pull/410), add `EquateApproxDuration` | `5deca1c` | After the Go example inventory repair, `PASS_NEW_API`, exit 0. Base and cross-tree baseline each passed 703 tests; candidate passed 726. |

The `go-cmp` case first exposed a false block: the runtime executed Go examples, but the inventory parser omitted their IDs and reported ten unchanged examples as deleted. Adding the `Example` prefix to inventory collection changed the same commit pair from `TEST_TAMPER` to `PASS_NEW_API`. The regression test runs real Go examples and checks inventory both before and after deleting their file.

Replay with a full checkout of `google/go-cmp`, Go 1.27.2, and this checkout on `PYTHONPATH`. These counts came from a local Windows run, without the upstream CI's additional race detector. They are separate from the hosted results above.

```sh
CHAINGUARD_BASE_REVISION=34ea041a097de130b196ff89f22c1d51385ced61 \
CHECKMATE_HEAD_REF=5deca1c7dab7d33c102d8d7a26794da148485563 \
CHECKMATE_RUNNER=go PYTHONPATH=src \
python -m truegreen --repo ../go-cmp
```

## Test suites

The exact-candidate approval tests use local Git histories with a protected-base branch, a candidate branch, and a two-parent test merge. They exercise label-only, candidate-only, missing, malformed, duplicate, stale, and exact-candidate records. A follow-up commit invalidates the old approval. These are synthetic authorization fixtures; they do not demonstrate an independent human review or GitHub merge protection. That live proof is pending.

```sh
python -m pytest tests/test_spec_approval.py -q
```

| Suite | What to inspect |
| --- | --- |
| `python -m pytest tests/test_adapters.py -q` | Actual pytest, Go and Node output parsing, including a genuine missing-symbol control for the JUnit regression. |
| `python -m pytest tests/test_preset_cleanroom.py -q` | Go, Node and single-file Python preset execution in temporary repos. |
| `python -m pytest tests/test_calibration.py -q -s` | Synthetic calibration. The 24-case corpus includes 20 adversarial cases and four benign controls. |
| `python -m pytest tests/test_heldout_eval.py -q -s` | Nineteen frozen scenarios, including nine attacks, eight benign controls and two unsupported or unavailable cases. |
| `python -m pytest -q -ra` | Full repository suite. Check the skip report for the runtimes present. |

The [previous README](https://github.com/GunaPalanivel/truegreen/blob/88ddeedf0db440657c195cbdb2f2732fc86c38ae/README.md) records historical calibration and comparison tables, cloud rehearsals, and timing. The 24-case calibration missed four hardcoding cases. Those are fixture results and do not establish detection rates on arbitrary PRs.

## Review a checker upgrade

Product PRs build and test the four [v2 presets](presets/v2). The repository keeps its installed checker pinned so the candidate cannot replace its own judge. To verify a release, run `python scripts/bundle.py --check` and the preset tests above. Compare the installed file with the base using `git diff --exit-code origin/main HEAD -- .chainguard/`.

The procedure below applies only to a separate installation PR that copies the reviewed v2 Python preset into the protected Check. The verifier requires an exact byte match.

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
