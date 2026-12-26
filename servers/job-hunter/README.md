# job-hunter (Hybrid v2)

Standalone Swedish IT job-discovery, zero-token pre-filtering, SQLite deduplication,
local-Qwen **Stage 1 scoring** (`$0`), 1-tap **Gemini Notebook Prep Packets**, and
instant monochrome WeasyPrint A4 PDF rendering (`<= 2p` CV / `== 1p` cover letter)
matching Gleb's Google Docs baseline style. Completely isolated from
`servers/home-server/` (`media_net`, `gluetun`, `homelab-update`) and
`servers/mc-server/`.

`homelab-backup` safely stages `/var/lib/job-hunter/jobhunter.db` (via `sqlite3 .backup`)
and backs up `/var/lib/job-hunter/` (`cv_baseline.yaml` + `artifacts/` + `exports/`).

## Why Hybrid v2? (Benchmark Findings)

Benchmarks against live Platsbanken ads (`scripts/bench_qwen.py`) showed that the
deterministic zero-token pre-filter removes ~78–85% of noise, and local
`qwen4-35b-a3b-ud-iq4_xs` (with `enable_thinking=false`) reaches 100% first-pass
JSON validity at ~12.5s/ad for **Stage 1 scoring** (`$0` API cost). By contrast,
local **Stage 2 prose generation** produced stiff "Swenglish", dropped Swedish
diacritics, and hit 80–96s latencies and `finish_reason=length` failures. Splitting
`$0` local Stage 1 triage from human-in-the-loop Gemini Notebook drafting and
deterministic baseline-diff WeasyPrint rendering is therefore an intentional
quality/cost trade-off rather than an unfinished Stage 2 pipeline.

## Daily Workflow

1. **Automated Discovery (MCPC + `$0` local Qwen):** `ingest` (08:15 & 18:15) fetches
   Platsbanken ads, drops ~78–85% noise at 0 tokens, and `drain` (every 30m) scores
   survivors via `gleb-fedora` Strata. Leads scoring `>= 7/10` hit Telegram with
   `[📋 Prep]`, `[✅ Applied]`, and `[⏭ Skip]`.
2. **Gemini Notebook Drafting:** Tap `[📋 Prep]` (sends plain text if `<= 3,800` chars
   or `prep-job-<id>.txt` if longer). Paste into your Gemini Notebook so it writes using
   your full study plan, references, and tone — returning a compact Baseline-by-Default
   Diff JSON (`include_gpa: false` omits both GPA and ECTS unless asked; optional
   `company_name` and `greeting` polish filenames and sole-proprietor greetings).
3. **Render PDFs & Sync to Desktop:**
   - **Telegram (primary):** Reply directly to the Prep Packet message with Gemini's JSON
     (or upload a `.json` file). The bot renders recruiter-named monochrome PDFs
     (`<Candidate>_CV_<Company>.pdf` + `<Candidate>_Cover_Letter_<Company>.pdf` /
     `<Candidate>_Personligt_Brev_<Company>.pdf`), sends them back with the clickable
     Apply link, deadline, and `[✅ Applied]` / `[⏭ Skip]` buttons, and mirrors them to
     `/var/lib/job-hunter/exports/<Company>/`.
   - **Desktop auto-sync (`gleb-fedora`):** `scripts/jobhunt-sync` (via user timer
     `ops/systemd-user/jobhunter-sync.timer`) is strictly **one-way pull-only for
     `exports/*.pdf`** into `~/Documents/job/<Company>/`. **MCPC remains the single
     source of truth for SQLite** — `jobhunter.db` is never synced or overwritten from
     the desktop.
   - **Desktop CLI (optional):** `scripts/jobhunt-render <job_id> --download` pipes
     clipboard JSON directly into MCPC over SSH and saves PDFs to `~/Documents/job`.

## CLI Commands

- `python3 -m jobhunter ingest` — incremental JobTech fetch, pre-filter, upsert
- `python3 -m jobhunter drain` — Stage 1 scoring and Telegram lead card delivery
- `python3 -m jobhunter prep <id> [--out PATH]` — print/save Gemini Notebook Prep Packet
- `python3 -m jobhunter render <id> --stdin|--file PATH [--no-telegram]` — render PDFs from JSON
- `python3 -m jobhunter render-smoke` — verify EN + SV monochrome A4 PDFs & omitted GPA
- `python3 -m jobhunter bot` — run Telegram bot (`Prep`, `Applied`, `Skip`, `/status`, `/drain`, `/prep`, `/render`, `/pause`, `/resume`)
- `python3 -m jobhunter status --check-llm` — inspect counts, timestamps, LLM status
- `python3 -m jobhunter list --status shortlisted` — list tracked jobs
- `python3 -m jobhunter mark <id> applied|skipped|shortlisted` — update job status

## Validation & Security

- Hard rejects only real bugs/safety leaks (broken JSON, unknown `fact_id`, Markdown,
  `((...))`/nested parens, `ban_phrases`, unheld skills in CV text). Length variance
  and honest cover-letter mentions soft-warn only; WeasyPrint page counts are the real gate.
- Fail-closed `deny_url_fetcher` blocks all SSRF and `file://` reads during PDF rendering.
- MCPC is the single source of truth for `jobhunter.db`; desktop `jobhunt-sync` only
  pulls rendered `exports/*.pdf` one-way, and status changes go through Telegram or
  MCPC's CLI.
- Keep `/etc/homelab/jobhunter.env`, `/var/lib/job-hunter/`, `cv_baseline.yaml`, and
  `servers/job-hunter/data/` strictly out of git.
