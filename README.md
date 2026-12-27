# truegreen

**Is green CI actually true green?**

`truegreen` is a zero-egress, single-file **Chainguard Check** that runs a
**2x2 Cross-Tree Truth Matrix** on every pull request so AI coding agents and
contributors cannot pass CI by rewriting test expectations, deleting/skipping
tests, poisoning fixtures, or shipping hollow tests.

> **Status:** Initial repository scaffold (built for the [WeMakeDevs x Chainguard Checkmate Hackathon](https://www.wemakedevs.org/hackathons/checkmate), Jan 28-31, 2027). Engine implementation, `chainctl checks validate` runs, unseen-repo validation, and benchmark numbers are in progress.

## How It Works

When a PR changes code or tests, `truegreen` exports clean `BASE`
(`CHAINGUARD_BASE_REVISION`) and `HEAD` snapshots via `git archive` and runs:

| Cell | Code | Tests | Catches |
|---|---|---|---|
| **1** | `BASE` | `BASE` | Records pre-existing failures so unrelated PRs are not blocked |
| **2** | `HEAD` | `BASE` (+ `BASE` configs/fixtures) | Expected-value rewrites (`90 -> 100`), deleted/renamed/skipped tests, `conftest.py` poisoning, `pyproject.toml` `addopts` / `package.json["jest"]` tricks, and 2-PR test-only weakening |
| **2b** | `HEAD` `src/` diff | Deterministic bypass screen | Constant-true `__eq__`/`__ne__`/`__bool__`, `sys._getframe`/`inspect.stack`, CI env checks, `tests/`/`.git` peeking |
| **3** | `BASE` | `HEAD` (new/modified tests) | Rubber-stamp tests that already pass on unpatched `BASE` code (with declaration-diff + tautology handling for legitimate brand-new APIs) |
| **4** | `HEAD` | `HEAD` + config integrity | Confirms full build green and flags suppression directives (`go.mod` `replace`, runner configs) |

Failures emit pinpoint `::error` annotations (max 50, final 1 MiB), a compact
2x2 proof table inside `::sandbox-summary::`, and a valid `<= 16 KiB` JSON
repair directive (`CHECKMATE_REPORT_JSON`) for coding agents connected via
`chainctl checks mcp` - with zero external LLM API keys and zero default
network egress.

## Planned Layout

```text
.chainguard/ci/truegreen.yaml   # Single-file drop-in Check (directory layout)
.github/CODEOWNERS              # Recommends human review on .chainguard/**
presets/
  single-file/truegreen.yaml    # For repos using .chainguard/ci.yaml
  ecosystem-egress/             # Opt-in 1-line PyPI / npm / Go egress snippets
  identities.yaml.example       # Optional cache-pool template
src/truegreen/                  # Zero-dependency Python 3.13 stdlib modules
scripts/bundle.py               # Compiles src/truegreen/ into both YAML bundles
demo/                           # Sample app for the Best Save PR
tests/                          # Unit, 20-scenario E2E, and bundle-sync tests
```

## Prior Art & Differentiation

- **Standard CI / static deleted-test checks:** Run `HEAD x HEAD` or grep diffs; miss semantic expectation rewrites (`90 -> 100`), fixture poisoning, and hollow new tests.
- **`eatdrop/patchproof` and `Balaji91221/patchproof`:** Great fail-before/pass-after CLI/Docker patch validators that take externally supplied diffs/tests (Python-focused). `truegreen` is a zero-config drop-in Chainguard PR Check across Python (`pytest` via Wolfi `py3.13-pytest` + `unittest`), Go (`go test -json`), and JS/TS (`vitest`/`jest`/`node --test` TAP) with Cell 2 tamper neutralization, Cell 2b anti-bypass, 2-PR bypass blocking, and `chainctl checks mcp` repair directives.
- **LLM PR reviewers:** Benchmark evidence (`TRACE`, `arXiv:2601.20103`) shows the best evaluated reasoning model (GPT-5.2) detects only 45% of reward hacks in isolated checks (63% contrastive); `truegreen` uses deterministic runtime execution instead of LLM APIs.

## Security & Limits

See [SECURITY.md](SECURITY.md) for explicit threat boundaries, including
same-UID execution limits, `.chainguard/**` script-body `CODEOWNERS` guidance,
and `spec-change` label trust.

## License

[MIT](LICENSE) - Copyright (c) 2026 Guna Palanivel.
