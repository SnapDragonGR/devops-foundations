# job-hunter (Step 0 — Local Qwen Benchmark)

Standalone stdlib + PyYAML benchmark validating the Swedish IT job-ad pre-filter,
Stage 1 fit scorer, Stage 2 locked-facts tailor, and strict post-validator against
real Arbetsförmedlingen JobTech (Platsbanken) ads before building Slice 1.

## Zero Extra Dependencies

Uses Python stdlib + `PyYAML` only (`urllib.request`, `dataclasses`, `json`, `re`,
`unittest`). No `pip install` needed.

## Setup

Copy `cv_baseline.example.yaml` to a gitignored `cv_baseline.yaml` and fill in your
verified facts (keep `Terraform` and `Kubernetes` out of `allowed_skills` until you
have actually built those labs). Never commit `cv_baseline.yaml` or `bench_out/`.

## Usage

Preview the JobTech fetch + deterministic pre-filter audit without calling an LLM:

```bash
python3 -B servers/job-hunter/scripts/bench_qwen.py --filter-only
```

Run the full 5-ad Stage 1 + Stage 2 benchmark against local Strata/Qwen:

```bash
python3 -B servers/job-hunter/scripts/bench_qwen.py \
  --baseline servers/job-hunter/cv_baseline.yaml \
  --base-url http://127.0.0.1:8080/v1 \
  --count 5
```

Replay the exact same 5 ads while tuning prompts or comparing models:

```bash
python3 -B servers/job-hunter/scripts/bench_qwen.py \
  --baseline servers/job-hunter/cv_baseline.yaml \
  --ads-file servers/job-hunter/bench_out/selected_ads.json
```

Outputs (gitignored under `servers/job-hunter/bench_out/`):
- `selected_ads.json` — the 5 sampled surviving ads and their pre-filter tags
- `results.jsonl` — per-ad results flushed immediately after each ad finishes
- `review.md` — full Stage 1 evaluations, tailored bullets vs baseline facts, and cover letters for human Swedish quality review
