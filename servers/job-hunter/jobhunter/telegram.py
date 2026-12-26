"""Thin stdlib Telegram Bot API client, HTML cards, Prep Packets, and reply-to-render."""

from __future__ import annotations

import html
import http.client
import json
from pathlib import Path
import re
import secrets
import signal
import socket
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

import yaml

from .config import Config
from .db import JobStore
from .llm_client import LLMHTTPError, LLMOfflineError, OpenAICompatClient
from .prep import TELEGRAM_INLINE_PREP_MAX, build_prep_packet


TELEGRAM_API_BASE = "https://api.telegram.org"
_BOT_PATH_RE = re.compile(r"/bot[^/\s]+/")
_DRAIN_THREAD_LOCK = threading.Lock()


class TelegramError(RuntimeError):
    """Sanitized Telegram API or transport error (bot token always redacted)."""


def _scrub_token(text: str, token: str) -> str:
    out = text
    if token:
        out = out.replace(token, "[REDACTED]")
    return _BOT_PATH_RE.sub("/bot[REDACTED]/", out)


def _safe_http_url(raw: str) -> str:
    url = (raw or "").strip()
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return ""


class TelegramClient:
    """Minimal outbound-only Telegram Bot API client locked to one chat_id."""

    def __init__(self, bot_token: str, allowed_chat_id: str, timeout: float = 20.0) -> None:
        self.bot_token = bot_token.strip()
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.timeout = timeout

    def _call(
        self,
        method: str,
        payload: dict[str, Any],
        timeout: float | None = None,
    ) -> Any:
        if not self.bot_token:
            raise TelegramError("JOBHUNTER_TG_BOT_TOKEN is not configured")
        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "job-hunter/0.1",
            },
            method="POST",
        )
        req_timeout = self.timeout if timeout is None else timeout
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            finally:
                exc.close()
            raise TelegramError(
                _scrub_token(f"Telegram {method} HTTP {exc.code}: {err_body}", self.bot_token)
            ) from None
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise TelegramError(
                _scrub_token(f"Telegram {method} transport error: {exc}", self.bot_token)
            ) from None

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TelegramError(f"Telegram {method} invalid JSON: {exc}") from None

        if not isinstance(data, dict) or not data.get("ok"):
            desc = _scrub_token(
                str(data.get("description") if isinstance(data, dict) else data),
                self.bot_token,
            )
            raise TelegramError(f"Telegram {method} refused: {desc[:300]}")
        return data.get("result")

    def send_message(
        self,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
        disable_web_page_preview: bool = True,
    ) -> int:
        if not self.allowed_chat_id:
            raise TelegramError("JOBHUNTER_TG_CHAT_ID is not configured")
        payload: dict[str, Any] = {
            "chat_id": self.allowed_chat_id,
            "text": text[:4000],
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        res = self._call("sendMessage", payload)
        if isinstance(res, dict) and isinstance(res.get("message_id"), int):
            return int(res["message_id"])
        return 0

    def answer_callback_query(self, callback_id: str, text: str) -> None:
        self._call(
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text[:190]},
        )

    def edit_message_reply_markup(
        self,
        message_id: int,
        reply_markup: dict[str, Any] | None,
    ) -> None:
        if not self.allowed_chat_id:
            return
        payload: dict[str, Any] = {
            "chat_id": self.allowed_chat_id,
            "message_id": message_id,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self._call("editMessageReplyMarkup", payload)

    def send_document(
        self,
        file_path: Path,
        caption: str = "",
        parse_mode: str = "HTML",
        content_type: str = "application/pdf",
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        if not self.bot_token:
            raise TelegramError("JOBHUNTER_TG_BOT_TOKEN is not configured")
        if not self.allowed_chat_id:
            raise TelegramError("JOBHUNTER_TG_CHAT_ID is not configured")

        p = Path(file_path)
        file_bytes = p.read_bytes()
        safe_name = p.name.replace('"', "").replace("\r", "").replace("\n", "")
        boundary = f"jobhunter-{secrets.token_hex(16)}"

        parts: list[bytes] = []

        def _add_field(name: str, value: str) -> None:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8")
            )

        _add_field("chat_id", self.allowed_chat_id)
        if caption:
            _add_field("caption", caption[:1000])
            _add_field("parse_mode", parse_mode)
        if reply_markup is not None:
            _add_field("reply_markup", json.dumps(reply_markup))

        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
            + file_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendDocument"
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
                "User-Agent": "job-hunter/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 45.0)) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            finally:
                exc.close()
            raise TelegramError(
                _scrub_token(f"Telegram sendDocument HTTP {exc.code}: {err_body}", self.bot_token)
            ) from None
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise TelegramError(
                _scrub_token(f"Telegram sendDocument transport error: {exc}", self.bot_token)
            ) from None

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TelegramError(f"Telegram sendDocument invalid JSON: {exc}") from None

        if not isinstance(data, dict) or not data.get("ok"):
            desc = _scrub_token(
                str(data.get("description") if isinstance(data, dict) else data),
                self.bot_token,
            )
            raise TelegramError(f"Telegram sendDocument refused: {desc[:300]}")
        res = data.get("result")
        if isinstance(res, dict) and isinstance(res.get("message_id"), int):
            return int(res["message_id"])
        return 0

    def download_file_text(self, file_id: str, max_bytes: int = 524288) -> str:
        """Download a small UTF-8 document uploaded to Telegram (e.g. .json reply)."""
        meta = self._call("getFile", {"file_id": file_id})
        if not isinstance(meta, dict) or not meta.get("file_path"):
            raise TelegramError("Telegram getFile returned no file_path")
        file_path = str(meta["file_path"]).strip()
        if file_path.startswith("/") or ".." in file_path:
            raise TelegramError("Telegram getFile returned unsafe file_path")

        url = f"{TELEGRAM_API_BASE}/file/bot{self.bot_token}/{file_path}"
        req = urllib.request.Request(url, headers={"User-Agent": "job-hunter/0.1"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 30.0)) as resp:
                raw = resp.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
            finally:
                exc.close()
            raise TelegramError(
                _scrub_token(f"Telegram file download HTTP {exc.code}: {err_body}", self.bot_token)
            ) from None
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise TelegramError(
                _scrub_token(f"Telegram file download error: {exc}", self.bot_token)
            ) from None

        if len(raw) > max_bytes:
            raise TelegramError(f"Uploaded file exceeds {max_bytes} byte limit")
        return raw.decode("utf-8", errors="replace")

    def register_commands(self) -> None:
        self._call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "status", "description": "DB counts, last runs, and LLM status"},
                    {"command": "drain", "description": "Score queued jobs now using local Qwen"},
                    {"command": "prep", "description": "Send Gemini Notebook prep packet for a job ID"},
                    {"command": "render", "description": "Render PDFs from Gemini JSON for a job ID"},
                    {"command": "pause", "description": "Hold local-LLM Stage 1 scoring"},
                    {"command": "resume", "description": "Resume local-LLM Stage 1 scoring"},
                    {"command": "help", "description": "Show available commands"},
                ]
            },
        )

    def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        res = self._call("getUpdates", payload, timeout=timeout + 15.0)
        return res if isinstance(res, list) else []


def job_card_keyboard(job_id: int, status: str = "shortlisted") -> dict[str, Any]:
    if status in ("shortlisted", "drafted", "queued_draft"):
        return {
            "inline_keyboard": [
                [
                    {"text": "📋 Prep", "callback_data": f"prep:{job_id}"},
                    {"text": "✅ Applied", "callback_data": f"mark:{job_id}:applied"},
                    {"text": "⏭ Skip", "callback_data": f"mark:{job_id}:skipped"},
                ]
            ]
        }
    label = "↩ Undo (Applied)" if status == "applied" else "↩ Undo (Skipped)"
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": f"mark:{job_id}:shortlisted"}]
        ]
    }


def draft_actions_keyboard(job_id: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Applied", "callback_data": f"mark:{job_id}:applied"},
                {"text": "⏭ Skip", "callback_data": f"mark:{job_id}:skipped"},
            ]
        ]
    }


def _short_deadline(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return "Not specified"
    return val.split("T", 1)[0]


def format_job_card(job: dict[str, Any], evaluation: dict[str, Any]) -> str:
    """Format a shortlisted job lead using Telegram HTML with strict escaping."""
    score = int(evaluation.get("fit_score") or job.get("fit_score") or 0)
    title = html.escape(str(job.get("title_raw") or "Untitled"))
    employer = html.escape(str(job.get("employer_raw") or "Unknown"))

    try:
        raw_locs = json.loads(str(job.get("locations_json") or "[]"))
        locs_list = [str(x) for x in raw_locs if str(x).strip()] if isinstance(raw_locs, list) else []
    except json.JSONDecodeError:
        locs_list = []
    locs_str = html.escape(", ".join(locs_list) or "Sweden")

    work_mode = str(job.get("work_mode") or "onsite_or_unspecified")
    mode_badge = ""
    if work_mode == "remote":
        mode_badge = " · remote"
    elif work_mode == "hybrid":
        mode_badge = " · hybrid"

    ad_lang = str(evaluation.get("ad_language") or job.get("ad_language") or "sv").upper()
    badges = [html.escape(ad_lang)]
    if job.get("fluent_swedish_flag"):
        badges.append("Fluent SV")
    if job.get("b_license_required"):
        badges.append("B-körkort")

    deadline = html.escape(_short_deadline(str(job.get("latest_deadline") or "")))
    job_id = int(job["id"])

    lines = [
        f"<b>{score}/10 — {title}</b>",
        f"{employer} · {locs_str}{mode_badge}",
        f"Deadline: {deadline} · {' · '.join(badges)} · #{job_id}",
    ]

    fit_bullets = evaluation.get("fit_bullets") or []
    if fit_bullets:
        lines.append("")
        lines.append("<b>Fit:</b>")
        for b in fit_bullets[:3]:
            lines.append(f"• {html.escape(str(b)[:220])}")

    gap_bullets = evaluation.get("gap_bullets") or []
    if gap_bullets:
        lines.append("")
        lines.append("<b>Gaps:</b>")
        for b in gap_bullets[:3]:
            lines.append(f"• {html.escape(str(b)[:220])}")

    blockers = evaluation.get("blockers") or []
    if blockers:
        lines.append("")
        lines.append("<b>Blockers:</b>")
        for b in blockers[:3]:
            lines.append(f"• {html.escape(str(b)[:220])}")

    apply_url = _safe_http_url(str(job.get("primary_apply_url") or ""))
    web_url = _safe_http_url(str(job.get("primary_webpage_url") or ""))
    link_url = apply_url or web_url
    email = html.escape(str(job.get("application_email") or "").strip())

    lines.append("")
    if link_url:
        safe_href = html.escape(link_url, quote=True)
        lines.append(f'<a href="{safe_href}">Apply / View Ad</a>')
    if email:
        lines.append(f"Email: {email}")

    return "\n".join(lines)[:3950]


def format_cover_letter_caption(
    job_row: dict[str, Any],
    lang: str,
    cl_pages: int,
    overflow: bool = False,
) -> str:
    """Format cover letter PDF caption with deadline, clickable Apply link, and email."""
    job_id = int(job_row["id"])
    title_esc = html.escape(str(job_row.get("title_raw") or ""))
    emp_esc = html.escape(str(job_row.get("employer_raw") or ""))
    lang_up = lang.upper()
    lines = [f"<b>Cover Letter #{job_id} ({lang_up}, {cl_pages}/1p)</b> — {title_esc} ({emp_esc})"]

    raw_deadline = str(job_row.get("latest_deadline") or "").strip()
    if raw_deadline:
        lines.append(f"Deadline: {html.escape(_short_deadline(raw_deadline))}")

    apply_url = _safe_http_url(str(job_row.get("primary_apply_url") or ""))
    web_url = _safe_http_url(str(job_row.get("primary_webpage_url") or ""))
    link_url = apply_url or web_url
    if link_url:
        safe_href = html.escape(link_url, quote=True)
        lines.append(f'<a href="{safe_href}">Apply / View Ad</a>')

    email = html.escape(str(job_row.get("application_email") or "").strip())
    if email:
        lines.append(f"Email: {email}")

    if overflow:
        lines.append("⚠️ Page overflow — review before sending")

    return "\n".join(lines)[:1000]


def format_deadline_refresh_ping(job: dict[str, Any]) -> str:
    job_id = int(job["id"])
    title = html.escape(str(job.get("title_raw") or "Untitled"))
    employer = html.escape(str(job.get("employer_raw") or "Unknown"))
    deadline = html.escape(_short_deadline(str(job.get("latest_deadline") or "")))
    url = _safe_http_url(
        str(job.get("primary_apply_url") or job.get("primary_webpage_url") or "")
    )
    msg = f"<b>Deadline extended</b> for #{job_id}: {title} — {employer} (new deadline: {deadline})"
    if url:
        safe_href = html.escape(url, quote=True)
        msg += f'\n<a href="{safe_href}">Apply / View Ad</a>'
    return msg


def _load_baseline_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Baseline YAML must be a mapping: {path}")
    return data


def send_prep_for_job(
    job_id: int,
    config: Config,
    store: JobStore,
    tg: TelegramClient,
) -> int:
    """Build and send a Gemini Notebook Prep Packet (inline text or .txt file)."""
    job_row = store.fetch_job_with_eval(job_id)
    if job_row is None:
        return tg.send_message(f"Job #{job_id} not found.")

    eval_raw = job_row.get("eval_result_json")
    try:
        eval_data = json.loads(str(eval_raw)) if eval_raw else {}
    except json.JSONDecodeError:
        eval_data = {}

    baseline = _load_baseline_yaml(config.baseline_path)
    packet = build_prep_packet(job_row, eval_data, baseline)

    footer = "\n\n(Reply to this message with Gemini's JSON to render PDFs.)"
    if len(packet) + len(footer) <= TELEGRAM_INLINE_PREP_MAX:
        sent_id = tg.send_message(packet + footer, parse_mode=None)
    else:
        tmp_path = Path(f"/tmp/prep-job-{job_id}.txt")
        tmp_path.write_text(packet + "\n", encoding="utf-8")
        title_esc = html.escape(str(job_row.get("title_raw") or ""))
        emp_esc = html.escape(str(job_row.get("employer_raw") or ""))
        caption = (
            f"<b>Prep packet #{job_id}</b> — {title_esc} ({emp_esc})\n"
            "Open file, paste into Gemini Notebook, then reply to this message with Gemini's JSON."
        )
        try:
            sent_id = tg.send_document(
                tmp_path,
                caption=caption,
                content_type="text/plain; charset=utf-8",
            )
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    if sent_id > 0:
        store.set_state(f"prep_msg:{sent_id}", str(job_id))
    return sent_id


def _format_status_text(
    store: JobStore,
    config: Config,
    llm_client: OpenAICompatClient | None,
) -> str:
    counts = store.status_counts()
    paused = store.get_state("paused") == "1"
    last_ingest = store.get_state("last_ingest_at") or "never"
    last_drain = store.get_state("last_drain_at") or "never"

    client = llm_client or OpenAICompatClient(config.llm_base_url, config.llm_api_key)
    try:
        models = client.probe(timeout=config.llm_probe_timeout)
        llm_status = f"online ({html.escape(models[0])})" if models else "online"
    except LLMOfflineError:
        llm_status = "offline"
    except LLMHTTPError as exc:
        llm_status = f"http error ({html.escape(str(exc)[:80])})"

    lines = [
        "<b>job-hunter status</b>",
        f"Paused: {'yes' if paused else 'no'}",
        f"LLM (Stage 1): {llm_status}",
        f"Last ingest: {html.escape(last_ingest)}",
        f"Last drain: {html.escape(last_drain)}",
        "",
        "<b>Counts:</b>",
    ]
    if not counts:
        lines.append("• (no jobs yet)")
    else:
        for key in sorted(counts):
            lines.append(f"• {html.escape(key)}: {counts[key]}")
    return "\n".join(lines)


def _handle_render_request(
    job_id: int,
    raw_json_text: str,
    config: Config,
    store: JobStore,
    tg: TelegramClient,
    html_renderer: Any = None,
    pdf_renderer: Any = None,
) -> None:
    from .pipeline import RenderValidationError, render_job_from_json

    job_row = store.fetch_job_with_eval(job_id)
    if job_row is None:
        tg.send_message(f"Job #{job_id} not found.")
        return

    baseline = _load_baseline_yaml(config.baseline_path)
    try:
        render_job_from_json(
            config=config,
            store=store,
            job_row=job_row,
            raw_json_text=raw_json_text,
            baseline=baseline,
            tg=tg,
            html_renderer=html_renderer,
            pdf_renderer=pdf_renderer,
        )
    except RenderValidationError as exc:
        err_lines = "\n".join(f"• {html.escape(e[:240])}" for e in exc.errors[:8])
        tg.send_message(
            f"<b>Could not render #{job_id}</b> — fix these errors in Gemini and resend:\n{err_lines}"
        )


def _format_drain_summary(summary: dict[str, Any], remaining: int) -> str:
    if summary.get("paused"):
        return "Scoring is paused. Send /resume first, then /drain."
    if summary.get("offline"):
        return "LLM is offline — make sure Qwen is running on gleb-fedora."
    scored = int(summary.get("scored") or 0)
    shortlisted = int(summary.get("shortlisted") or 0)
    low_score = int(summary.get("low_score") or 0)
    failed = int(summary.get("failed") or 0)
    if summary.get("interrupted"):
        msg = (
            f"Drain stopped mid-batch (LLM went offline). "
            f"Scored {scored} (shortlisted {shortlisted}, low_score {low_score}, failed {failed}). "
            f"Remaining queued: {remaining}."
        )
    else:
        msg = (
            f"Drain done: scored {scored} "
            f"(shortlisted {shortlisted}, low_score {low_score}, failed {failed}). "
            f"Remaining queued: {remaining}."
        )
    if remaining > 0:
        msg += " Send /drain again to score the next batch."
    return msg


def _trigger_drain(
    config: Config,
    store: JobStore,
    tg: TelegramClient,
    llm_client: OpenAICompatClient | None = None,
    *,
    background: bool = True,
) -> threading.Thread | None:
    if store.get_state("paused") == "1":
        tg.send_message("Scoring is paused. Send /resume first, then /drain.")
        return None
    if not _DRAIN_THREAD_LOCK.acquire(blocking=False):
        tg.send_message("A drain is already running.")
        return None
    try:
        queued = store.status_counts().get("queued_score", 0)
        queued_txt = f"{queued} queued" if queued else "checking queue"
        tg.send_message(f"Starting drain in the background ({queued_txt})...")
    except Exception:
        _DRAIN_THREAD_LOCK.release()
        raise

    def _worker() -> None:
        from .pipeline import LockBusyError, run_drain

        try:
            with JobStore(config.db_path) as bg_store:
                summary = run_drain(config, bg_store, llm_client=llm_client, tg=tg)
                remaining = bg_store.status_counts().get("queued_score", 0)
            tg.send_message(_format_drain_summary(summary, remaining))
        except LockBusyError:
            tg.send_message("A drain is already running.")
        except Exception as exc:  # noqa: BLE001
            print(f"telegram drain error: {exc}", file=sys.stderr, flush=True)
            try:
                tg.send_message(f"Drain error: {html.escape(str(exc)[:200])}")
            except TelegramError:
                pass
        finally:
            _DRAIN_THREAD_LOCK.release()

    if background:
        thread = threading.Thread(target=_worker, name="jobhunter-tg-drain", daemon=True)
        try:
            thread.start()
        except Exception:
            _DRAIN_THREAD_LOCK.release()
            raise
        return thread

    _worker()
    return None


def handle_update(
    update: dict[str, Any],
    store: JobStore,
    tg: TelegramClient,
    config: Config,
    llm_client: OpenAICompatClient | None = None,
    html_renderer: Any = None,
    pdf_renderer: Any = None,
    drain_in_background: bool = True,
) -> bool:
    """Handle one Telegram update; returns True if authorized & processed."""
    allowed = str(config.tg_chat_id).strip()
    if not allowed:
        return False

    cb = update.get("callback_query")
    if isinstance(cb, dict):
        msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        if str(chat.get("id", "")) != allowed:
            return False

        cb_id = str(cb.get("id") or "")
        raw_data = str(cb.get("data") or "")
        msg_id = msg.get("message_id")
        parts = raw_data.split(":")

        if len(parts) == 2 and parts[0] == "prep" and parts[1].isdigit():
            job_id = int(parts[1])
            tg.answer_callback_query(cb_id, f"Sending Gemini Prep Packet for #{job_id}...")
            send_prep_for_job(job_id, config, store, tg)
            return True

        if len(parts) == 3 and parts[0] == "mark" and parts[1].isdigit():
            job_id = int(parts[1])
            target_status = parts[2]
            if target_status in ("applied", "skipped", "shortlisted"):
                updated = store.mark_status(job_id, target_status)
                if updated is None:
                    tg.answer_callback_query(cb_id, f"Job #{job_id} not found")
                    return True
                toast = f"Marked #{job_id} as {target_status}"
                tg.answer_callback_query(cb_id, toast)
                if isinstance(msg_id, int):
                    try:
                        tg.edit_message_reply_markup(
                            msg_id,
                            job_card_keyboard(job_id, target_status),
                        )
                    except TelegramError:
                        pass
                return True
        if cb_id:
            tg.answer_callback_query(cb_id, "Unknown action")
        return True

    message = update.get("message")
    if not isinstance(message, dict):
        return False
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if str(chat.get("id", "")) != allowed:
        return False

    doc = message.get("document") if isinstance(message.get("document"), dict) else None
    text = str(message.get("text") or "").strip()
    caption = str(message.get("caption") or "").strip()
    combined_cmd_src = caption if doc else text

    # Check direct reply to a Prep Packet message (text or .json/.txt document).
    reply_msg = message.get("reply_to_message")
    reply_job_id: int | None = None
    if isinstance(reply_msg, dict) and isinstance(reply_msg.get("message_id"), int):
        mapped = store.get_state(f"prep_msg:{reply_msg['message_id']}")
        if mapped and mapped.isdigit():
            reply_job_id = int(mapped)

    if reply_job_id is not None and not combined_cmd_src.startswith("/"):
        raw_payload = tg.download_file_text(str(doc["file_id"])) if (doc and doc.get("file_id")) else text
        if raw_payload.strip():
            _handle_render_request(
                reply_job_id, raw_payload, config, store, tg,
                html_renderer=html_renderer, pdf_renderer=pdf_renderer,
            )
        return True

    if not combined_cmd_src.startswith("/"):
        return True

    tokens = combined_cmd_src.split(None, 2)
    cmd = tokens[0].split("@", 1)[0].lower()

    if cmd == "/status":
        tg.send_message(_format_status_text(store, config, llm_client))
    elif cmd == "/drain":
        _trigger_drain(
            config,
            store,
            tg,
            llm_client=llm_client,
            background=drain_in_background,
        )
    elif cmd == "/prep":
        if len(tokens) < 2 or not tokens[1].isdigit():
            tg.send_message("Usage: /prep <job_id>")
        else:
            send_prep_for_job(int(tokens[1]), config, store, tg)
    elif cmd == "/render":
        if len(tokens) < 2 or not tokens[1].isdigit():
            tg.send_message("Usage: /render <job_id> followed by Gemini JSON (or upload a .json file with caption /render <job_id>).")
        else:
            job_id = int(tokens[1])
            if doc and doc.get("file_id"):
                raw_payload = tg.download_file_text(str(doc["file_id"]))
            elif len(tokens) >= 3:
                raw_payload = tokens[2]
            else:
                tg.send_message("Attach a .json file or paste the JSON after /render <job_id>.")
                return True
            _handle_render_request(
                job_id, raw_payload, config, store, tg,
                html_renderer=html_renderer, pdf_renderer=pdf_renderer,
            )
    elif cmd == "/pause":
        store.set_state("paused", "1")
        tg.send_message("Stage 1 scoring paused. Ingest still collects ads; send /resume to continue.")
    elif cmd == "/resume":
        store.set_state("paused", "0")
        tg.send_message(
            "Stage 1 scoring resumed. Send /drain to score now, or wait for the next 30m run."
        )
    elif cmd in ("/start", "/help"):
        tg.send_message(
            "<b>job-hunter commands</b>\n"
            "/status — DB counts, last runs, LLM status\n"
            "/drain — score queued jobs now using local Qwen\n"
            "/prep &lt;id&gt; — send Gemini Notebook Prep Packet\n"
            "/render &lt;id&gt; &lt;json&gt; — render PDFs (or just reply to a Prep Packet)\n"
            "/pause — hold Stage 1 scoring\n"
            "/resume — resume Stage 1 scoring"
        )
    else:
        tg.send_message("Unknown command. Try /status, /drain, /prep, /render, /pause, or /resume.")
    return True


def _touch_heartbeat(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass


def run_bot_loop(
    config: Config,
    store: JobStore,
    tg: TelegramClient,
    heartbeat_path: Path = Path("/tmp/bot-healthy"),
) -> None:
    """Run outbound long-polling Telegram loop until SIGTERM/SIGINT."""
    stop_requested = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    offset_raw = store.get_state("tg_update_offset")
    offset = int(offset_raw) if offset_raw and offset_raw.isdigit() else None
    backoff = 2.0
    try:
        tg.register_commands()
    except TelegramError as exc:
        print(f"bot setMyCommands failed: {exc}", file=sys.stderr, flush=True)
    _touch_heartbeat(heartbeat_path)

    while not stop_requested:
        try:
            updates = tg.get_updates(offset=offset, timeout=30)
            backoff = 2.0
            for update in updates:
                uid = update.get("update_id")
                if isinstance(uid, int):
                    offset = uid + 1
                try:
                    handle_update(update, store, tg, config)
                except TelegramError as exc:
                    print(f"bot update error: {exc}", file=sys.stderr, flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"bot unexpected error: {exc}", file=sys.stderr, flush=True)
            if offset is not None:
                store.set_state("tg_update_offset", str(offset))
            _touch_heartbeat(heartbeat_path)
        except TelegramError as exc:
            print(f"bot poll error: {exc}", file=sys.stderr, flush=True)
            if stop_requested:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)
