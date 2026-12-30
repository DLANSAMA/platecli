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

Measured 2026-12-20 on a clean tree (`FORCE_CLEAN=1 ./scripts/run_mutation_baseline.sh`):
**2811 killed of 2992 mutants, 94.0%** (`0` timeout, `0` suspicious, `0` no_tests; 181 survived).

| Module | Score | Killed / Total | Survived |
|--------|------:|---------------:|---------:|
| `bambu_cli/job/predict.py` | 98.1% | 457 / 466 | 9 |
| `bambu_cli/slicer/output.py` | 96.4% | 583 / 605 | 22 |
| `bambu_cli/netsafety.py` | 96.2% | 354 / 368 | 14 |
| `bambu_cli/job/payload.py` | 95.9% | 234 / 244 | 10 |
| `bambu_cli/slicer/options.py` | 93.4% | 651 / 697 | 46 |
| `bambu_cli/download/naming.py` | 90.7% | 206 / 227 | 21 |
| `bambu_cli/download/validation.py` | 84.7% | 326 / 385 | 59 |

These rows cover all 2992 mutants (0 unattributed). Quote the overall score, not the rows.

`_finalize_slice` and `slicer/output.py` decision paths are directly asserted via
`tests/test_slicer_output_mutants.py` (`96.4%`, 22 survived), leaving
`download/validation.py` (59 survived) and `slicer/options.py` (46 survived) as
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
