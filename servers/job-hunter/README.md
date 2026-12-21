# job-hunter (Slice 1 + Slice 2)

Standalone Swedish IT job-discovery, zero-token pre-filtering, SQLite deduplication,
local-Qwen Stage 1 scoring, Stage 2 locked-facts CV & cover-letter tailoring,
Jinja2 + WeasyPrint strict A4 PDF generation (2-page CV / 1-page cover letter), and
dedicated Telegram bot pipeline. Completely isolated from `servers/home-server/`
(`media_net`, `gluetun`, `homelab-update`) and `servers/mc-server/`.

`homelab-backup` safely stages `/var/lib/job-hunter/jobhunter.db` (via `sqlite3 .backup`)
and backs up `/var/lib/job-hunter/` (`cv_baseline.yaml` + `artifacts/`).

## Layout

- `jobhunter/` — core package (`config`, `sources`, `jobtech`, `prefilter`, `dedup`,
  `db`, `llm_client`, `prompts`, `validator`, `renderer`, `telegram`, `pipeline`, `cli`)
- `jobhunter/templates/` — bilingual EN/SV Jinja2 templates (`cv.html.j2`, `cover_letter.html.j2`)
- `scripts/bench_qwen.py` — Step 0 benchmark harness (`--thinking off` default)
- `Dockerfile` / `docker-compose.yml` — standalone hardened container (`768m`,
  non-root `1000:1000`, `read_only`, `tmpfs` `/tmp` 128m with `XDG_CACHE_HOME=/tmp/cache`,
  `cap_drop: ALL`, IPv6 disabled) with WeasyPrint + Liberation/DejaVu fonts
- `ops/systemd/` — `ingest` (08:15 & 18:15) and `drain` (every 30m) timers with
  `SuccessExitStatus=75` and `OnFailure=homelab-notify-failure@%n.service`
- `.env.example` — template for `/etc/homelab/jobhunter.env` (`0600`, root-owned)
- `cv_baseline.example.yaml` — PII-free template for `/var/lib/job-hunter/cv_baseline.yaml`

## CLI Commands

Run inside the container (via `docker exec job-hunter ...`) or locally with
`JOBHUNTER_DATA_DIR`:

- `python3 -m jobhunter ingest` — fetch incremental JobTech Data/IT ads, pre-filter, upsert
- `python3 -m jobhunter drain` — score queued jobs (auto-queues top 3/day `>= 8/10`), draft queued CV/CL PDFs, send Telegram cards & PDFs
- `python3 -m jobhunter draft <id> [--now]` — queue a job for drafting or run Stage 2 immediately
- `python3 -m jobhunter render-smoke` — render synthetic EN + SV smoke-test PDFs via Jinja2 + WeasyPrint
- `python3 -m jobhunter bot` — run outbound Telegram long-polling bot (`Draft`, `Applied`, `Skip`, `/status`, `/pause`, `/resume`, `setMyCommands` menu)
- `python3 -m jobhunter status --check-llm` — inspect counts, timestamps, and LLM reachability
- `python3 -m jobhunter list --status shortlisted` — list tracked jobs
- `python3 -m jobhunter mark <id> applied|skipped|shortlisted` — update job status
- `python3 -m jobhunter pause` / `resume` — hold or resume LLM scoring and drafting

## Artifacts & Guardrails

- Generated bundles live under `/var/lib/job-hunter/artifacts/job-<id>-<slug>/`:
  `tailored.json`, `cv.html`, `cv.pdf`, `cover_letter.html`, `cover_letter.pdf`.
- WeasyPrint uses a fail-closed `deny_url_fetcher` blocking all remote and `file://` reads.
- 3-layer pagination guard: schema budgets -> `.compact` CSS fallback -> 1 shorten retry -> `⚠️ Page overflow` warning on Telegram if still overflowing.
- Keep `/etc/homelab/jobhunter.env` (`0600`), `/var/lib/job-hunter/`, and `servers/job-hunter/data/` strictly out of git.
