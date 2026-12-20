# job-hunter (Slice 1 — Live Leads Pipeline)

Standalone Swedish IT job-discovery, zero-token pre-filtering, SQLite deduplication,
local-Qwen Stage 1 scoring, and dedicated Telegram bot pipeline. Completely isolated
from `servers/home-server/` (`media_net`, `gluetun`, `homelab-update`) and
`servers/mc-server/`.

Slice 2 will add Stage 2 CV/cover-letter drafting, WeasyPrint A4 PDF generation, the
`[Draft]` button, and `homelab-backup` SQLite staging hooks.

## Zero Extra Dependencies

Uses Python stdlib + `PyYAML` only (`urllib.request`, `sqlite3`, `fcntl`,
`dataclasses`, `json`, `re`, `unittest`).

## Layout

- `jobhunter/` — reusable package (`config`, `sources`, `jobtech`, `prefilter`,
  `dedup`, `db`, `llm_client`, `prompts`, `validator`, `telegram`, `pipeline`, `cli`)
- `scripts/bench_qwen.py` — Step 0 benchmark harness (`--thinking off` default)
- `Dockerfile` / `docker-compose.yml` — standalone hardened container (`768m`,
  non-root `1000:1000`, `read_only`, `cap_drop: ALL`, IPv6 disabled)
- `ops/systemd/` — `ingest` (2x/day) and `drain` (every 30m) timers with
  `SuccessExitStatus=75` and `OnFailure=homelab-notify-failure@%n.service`
- `.env.example` — template for `/etc/homelab/jobhunter.env` (`0600`, root-owned)
- `cv_baseline.example.yaml` — PII-free template for `/var/lib/job-hunter/cv_baseline.yaml`

## CLI Commands

Run inside the container (via `docker compose exec job-hunter ...`) or locally with
`JOBHUNTER_DATA_DIR`:

- `python3 -m jobhunter ingest` — fetch incremental JobTech Data/IT ads, pre-filter, upsert
- `python3 -m jobhunter drain` — probe LLM (3s), score queued jobs one-by-one, send Telegram cards
- `python3 -m jobhunter bot` — run outbound long-polling Telegram bot (`Applied`, `Skip`, `/status`, `/pause`, `/resume`)
- `python3 -m jobhunter status --check-llm` — inspect counts, timestamps, and LLM reachability
- `python3 -m jobhunter list --status shortlisted` — list tracked jobs
- `python3 -m jobhunter mark <id> applied|skipped|shortlisted` — update job status
- `python3 -m jobhunter pause` / `resume` — hold or resume LLM draining

## Network & Security Notes

- Use a **separate `@BotFather` token** from `homelab-notify` (Telegram forbids duplicate pollers).
- Keep `/etc/homelab/jobhunter.env` (`0600`) and `/var/lib/job-hunter/` (`cv_baseline.yaml`, `jobhunter.db`) strictly out of git.
- On `gleb-fedora`, restrict Strata's listening port (e.g., `8080/tcp`) via `firewalld` to MCPC (`192.168.31.218`) only.
- When `gleb-fedora` is asleep/offline, `drain` exits `0` quietly and reminds once every 24h only after queued jobs wait `> 48h`.
