# Mutation testing

Mutation testing checks that the tests around platecli's safety logic would
actually notice a broken change, not just run the code. It is contributor
tooling: it stays on GitHub and is not shipped in the PyPI packages.

- **Tool:** mutmut 3.6.0 (needs Python 3.10+; CI uses 3.12)
- **Run it:** `./scripts/run_mutation_baseline.sh`
- **CI:** `.github/workflows/mutation.yml`, nightly when `main` has changed and on
  manual dispatch. It does not run on pull requests; a full run takes minutes.

## Scope

Only pure safety logic is mutated (`[tool.mutmut].only_mutate` in `pyproject.toml`):

| Module | What it guards |
|--------|----------------|
| `bambu_cli/download/naming.py` | Filename sanitising, remote names, command-injection characters |
| `bambu_cli/download/validation.py` | URL scheme, host and credentials; download size limits |
| `bambu_cli/netsafety.py` | SSRF `is_global` gating, redirect hop cap, safe opener |
| `bambu_cli/slicer/options.py` | Temperature, infill, copies and wall-type bounds |
| `bambu_cli/slicer/output.py` | Sliced-3MF validation and `_finalize_slice` |
| `bambu_cli/job/payload.py` | Print MQTT payload and AMS mapping |
| `bambu_cli/job/predict.py` | Dry-run remote-name prediction |

Subprocess runners (OrcaSlicer, STEP conversion), live network code
(the downloader), orchestration I/O (`job/orchestrate.py`, `job/steps.py`),
the printer transports, camera and setup wizard are left out: they give no fast
unit-level signal.

The focused test selection is `[tool.mutmut].pytest_add_cli_args_test_selection`
in `pyproject.toml`, including `tests/test_slice_override_safety.py` and
`tests/test_slicer_output_mutants.py`.

## Current score

Measured 2026-12-30 on a clean tree (`FORCE_CLEAN=1 ./scripts/run_mutation_baseline.sh`):
**3021 killed of 3248 mutants, 93.0%** (`15` timeout, `0` suspicious, `0` no_tests; 212 survived).

| Module | Score | Killed / Total | Survived | Timeout |
|--------|------:|---------------:|---------:|--------:|
| `bambu_cli/job/predict.py` | 98.1% | 456 / 465 | 9 | 0 |
| `bambu_cli/job/payload.py` | 95.2% | 236 / 248 | 12 | 0 |
| `bambu_cli/slicer/output.py` | 94.4% | 603 / 639 | 36 | 0 |
| `bambu_cli/slicer/options.py` | 93.4% | 667 / 714 | 47 | 0 |
| `bambu_cli/download/naming.py` | 90.7% | 206 / 227 | 21 | 0 |
| `bambu_cli/download/validation.py` | 89.4% | 445 / 498 | 53 | 0 |
| `bambu_cli/netsafety.py` | 89.3% | 408 / 457 | 34 | 15 |

These rows cover all 3248 mutants (0 unattributed). All but one of the 15 timeouts are in the download
watchdog, where a broken change makes the test hang instead of fail. Quote the overall score, not the rows.

`_finalize_slice` and `slicer/output.py` decision paths are directly asserted via
`tests/test_slicer_output_mutants.py` (`94.4%`, 36 survived), leaving
`download/validation.py` (53 survived) and `slicer/options.py` (47 survived) as
the largest remaining groups of surviving mutants.

## CI floor

| Setting | Value |
|---------|------:|
| `MUTATION_SCORE_FLOOR` | **90** |
| Formula | `100 * killed / (killed + survived + timeout + suspicious + no_tests)` |

The floor sits a few points under the measured score, so a real regression fails
the nightly run without a handful of new equivalent mutants flaking it. The value lives in
`scripts/run_mutation_baseline.sh` and `.github/workflows/mutation.yml`; change
both, and this file, together. Re-run before moving it.

## Known survivors

Accepted as equivalent or cosmetic: error-message and log-format strings,
`getattr` defaults the tests always set, `ZipFile(..., "r")` versus the default
mode, firmware-shaped constant fields in the print payload (`sequence_id`,
`profile_id`, vibration flags), and early-return branches in `predict.py` that
are observationally equivalent under the focused suite. Remaining survivors in
`download/validation.py` and `slicer/options.py` are primarily defensive boundary
and error-text variants.

Killed reliably: command-injection character detection, `_safe_remote_name`
rejection of path and control characters, the non-global IP refusal, slice
bounds and AMS slot range, incomplete or non-zip 3MF rejection, and the
`--use-ams` / `--ams-mapping` pairing.

## Reproduce

```bash
# from the repo root
uv pip install '.[test]'
FORCE_CLEAN=1 ./scripts/run_mutation_baseline.sh
```

Artifacts (`mutants/`, `.mutmut-cache`, `.hypothesis/`) are gitignored.
