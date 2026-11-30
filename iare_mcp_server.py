"""
IARE-BOT Model Context Protocol (MCP) Server.

Provides an isolated, deterministic tool interface for autonomous agents
(e.g., Hermes Agent, Claude, or custom MCP clients) to inspect bot health,
diagnose college portal status, query reports, and execute non-conversational
one-shot ticket resolutions.

Architecture:
- Standalone process: completely decoupled from Pyrogram bot event loop to avoid
  RAM bloat and garbage collection pauses on constrained dynos.
- Direct Telegram Bot API integration: send_reply uses non-blocking HTTP requests
  to dispatch messages without needing the Pyrogram client instance.
- Concurrency protection: verifies ticket pending state before dispatching
  to prevent duplicate responses when maintainers resolve tickets in parallel.
"""

import os
import sys
import json
import time
import uuid
import html
import asyncio
import sqlite3
import logging
from datetime import datetime
from pytz import timezone
from typing import Optional, List, Dict, Any

from dotenv import load_dotenv
load_dotenv()

import httpx
import psutil
from starlette.datastructures import Headers, QueryParams
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

from DATABASE import tdatabase, pgdatabase, managers_handler, user_settings

logger = logging.getLogger("iare_mcp_server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# Initialize MCP Server
mcp = MCPServer("IARE-BOT-MCP-Server")

DEFAULT_SAMVIDHA_URL = "https://samvidha.iare.ac.in/index"
DATA_DIR = os.environ.get("DATA_DIR", "").strip() or "."
DEFAULT_ERRORS_LOG = os.path.join(DATA_DIR, "bot_errors.log")


async def _send_telegram_message(
    client: httpx.AsyncClient,
    telegram_url: str,
    chat_id: int,
    text: str,
    headers: Optional[Dict[str, str]] = None,
    parse_mode: str = "Markdown",
):
    """Send a Telegram message with the given parse_mode, retrying as plain text on entity parse errors."""
    kwargs: Dict[str, Any] = {"json": {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}}
    if headers:
        kwargs["headers"] = headers

    resp = await client.post(telegram_url, **kwargs)
    if resp.status_code == 400 and "parse" in (getattr(resp, "text", "") or "").lower():
        logger.warning("Telegram %s parse failed for chat %s; retrying as plain text.", parse_mode, chat_id)
        fallback_kwargs: Dict[str, Any] = {"json": {"chat_id": chat_id, "text": text}}
        if headers:
            fallback_kwargs["headers"] = headers
        resp = await client.post(telegram_url, **fallback_kwargs)
    return resp


async def _is_traditional_ui(chat_id: int) -> bool:
    """Return True if the user/manager prefers Traditional UI (1), else False (Updated UI)."""
    try:
        ui_mode = await user_settings.fetch_ui_bool(int(chat_id))
        return bool(ui_mode and ui_mode[0] == 1)
    except Exception:
        return False


def _format_ui_html(title: str, body: str, is_traditional: bool, prefix_html: str = "") -> str:
    """Format any MCP Telegram message as HTML matching Updated UI or Traditional UI."""
    escaped_title = html.escape(title)
    escaped_body = html.escape(body)
    if is_traditional:
        block = f"<b>{escaped_title}</b>\n\n{escaped_body}"
    else:
        lang = title.replace(" ", "_")
        block = f'<pre><code class="language-{html.escape(lang)}">{escaped_body}</code></pre>'
    return f"{prefix_html}{block}" if prefix_html else block


@mcp.tool()
async def check_portal_status(portal_url: str = DEFAULT_SAMVIDHA_URL) -> Dict[str, Any]:
    """
    Deterministic health check for the college Samvidha portal.
    Measures HTTP status, latency, and detects server downtime or gateway timeouts.
    """
    start_time = time.perf_counter()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=True) as client:
            resp = await client.get(portal_url, headers=headers)
            latency = int((time.perf_counter() - start_time) * 1000)
            is_online = resp.status_code == 200
            return {
                "online": is_online,
                "status_code": resp.status_code,
                "latency_ms": latency,
                "error": None if is_online else f"HTTP {resp.status_code}"
            }
    except httpx.TimeoutException:
        latency = int((time.perf_counter() - start_time) * 1000)
        return {
            "online": False,
            "status_code": 504,
            "latency_ms": latency,
            "error": "Portal timed out (server overload or maintenance)"
        }
    except Exception as exc:
        latency = int((time.perf_counter() - start_time) * 1000)
        return {
            "online": False,
            "status_code": 0,
            "latency_ms": latency,
            "error": f"Connection failed: {str(exc)}"
        }


@mcp.tool()
async def get_pending_reports(limit: int = 10) -> List[Dict[str, Any]]:
    """
    Fetches unresolved student reports from the reports database.
    Returns structured ticket metadata (unique_id, username, message, chat_id).
    """
    raw_reports = await tdatabase.load_allreports()
    results = []
    for r in (raw_reports or [])[:limit]:
        # pending_reports format: (unique_id, user_id, message, chat_id, submitted_date)
        results.append({
            "report_id": str(r[0]),
            "username": str(r[1]) if r[1] else "Unknown",
            "report_text": str(r[2]) if r[2] else "",
            "chat_id": int(r[3]) if r[3] else 0,
            "reply_status": int(r[6]) if len(r) > 6 and r[6] is not None else 0,
            "submitted_date": str(r[4]) if len(r) > 4 and r[4] else None
        })
    return results


@mcp.tool()
async def send_reply(report_id: str, resolution_text: str, notify_managers: bool = True) -> Dict[str, Any]:
    """
    Sends an official resolution message to the student who submitted the report.
    Non-conversational: only call this tool when a concrete, verified solution exists.
    Verifies ticket status before sending to prevent duplicate responses if an admin
    has already resolved the ticket.
    """
    if not resolution_text or not resolution_text.strip():
        return {"success": False, "status": "invalid_input", "reason": "Resolution text cannot be empty."}

    # 1. Check if report exists
    report = await tdatabase.load_reports(report_id)
    if not report:
        return {"success": False, "status": "not_found", "reason": f"Report ID '{report_id}' not found."}

    # report: (unique_id, user_id, message, chat_id, replied_message, replied_maintainer, reply_status)
    username = report[1] or "user"
    user_chat_id = report[3]
    reply_status = report[6]

    # 2. Concurrency check: has an admin or another agent already replied?
    if reply_status == 1 or reply_status is True:
        return {
            "success": False,
            "status": "already_resolved",
            "reason": f"Report '{report_id}' has already been resolved."
        }

    # 3. Format clean, formal, non-conversational message in student's UI mode
    clean_resolution = resolution_text.strip()
    is_student_traditional = await _is_traditional_ui(user_chat_id)
    student_body = (
        f"Report ID: {report_id}\n\n"
        f"{clean_resolution}\n\n"
        f"(Note: Your ticket is logged with bot developers if further help is needed.)"
    )
    formatted_message = _format_ui_html(
        "REPORT RESOLUTION",
        student_body,
        is_traditional=is_student_traditional,
        prefix_html="📋 " if is_student_traditional else "",
    )

    now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")

    bot_token = os.environ.get("BOT_TOKEN")
    if not bot_token:
        # In testing or staging where BOT_TOKEN may not be provided, return simulation
        logger.warning("BOT_TOKEN environment variable not set. Simulating message dispatch.")
        await tdatabase.store_reports(report_id, None, None, None, clean_resolution, "AI Assistant", 1, replied_date=now_ist)
        try:
            await pgdatabase.store_reports(report_id, None, None, None, clean_resolution, "AI Assistant", True, replied_date=now_ist)
        except Exception:
            pass
        return {
            "success": True,
            "report_id": report_id,
            "status": "resolved",
            "simulated": True,
            "sent_to_chat_id": user_chat_id,
            "replied_date": now_ist
        }

    telegram_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    headers = {"Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=10.0) as client:
        # Send resolution to the student
        try:
            resp = await _send_telegram_message(
                client,
                telegram_url,
                user_chat_id,
                formatted_message,
                headers=headers,
                parse_mode="HTML",
            )
            if resp.status_code != 200:
                logger.error(f"Telegram API error when sending to {user_chat_id}: {resp.text}")
                return {
                    "success": False,
                    "status": "telegram_error",
                    "reason": f"Telegram API returned status {resp.status_code}: {resp.text}"
                }
        except Exception as exc:
            logger.error(f"Network failure calling Telegram API: {exc}")
            return {
                "success": False,
                "status": "network_error",
                "reason": f"Failed to reach Telegram API: {str(exc)}"
            }

        # 4. Mark report resolved in SQLite and Postgres with IST replied_date
        await tdatabase.store_reports(report_id, None, None, None, clean_resolution, "AI Assistant", 1, replied_date=now_ist)
        try:
            await pgdatabase.store_reports(report_id, None, None, None, clean_resolution, "AI Assistant", True, replied_date=now_ist)
        except Exception as pg_err:
            logger.warning(f"Postgres update skipped or failed: {pg_err}")

        # 5. Notify maintainers and admins in each recipient's UI preference
        if notify_managers:
            try:
                admin_ids = await managers_handler.fetch_admin_chat_ids() or []
                maintainer_ids = await managers_handler.fetch_maintainer_chat_ids() or []
                all_managers = list(set(admin_ids + maintainer_ids))
                admin_body = (
                    f"Report ID: {report_id}\n"
                    f"User: @{username} ({user_chat_id})\n\n"
                    f"Resolution:\n{clean_resolution}"
                )
                for m_id in all_managers:
                    try:
                        m_traditional = await _is_traditional_ui(m_id)
                        admin_notice = _format_ui_html(
                            "AUTO RESOLVED REPORT",
                            admin_body,
                            is_traditional=m_traditional,
                            prefix_html="🤖 " if m_traditional else "",
                        )
                        await _send_telegram_message(
                            client,
                            telegram_url,
                            m_id,
                            admin_notice,
                            headers=headers,
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
            except Exception as notify_err:
                logger.warning(f"Could not notify managers: {notify_err}")

    return {
        "success": True,
        "report_id": report_id,
        "status": "resolved",
        "sent_to_chat_id": user_chat_id
    }


@mcp.tool()
async def read_recent_errors(lines: int = 50, user_chat_id: Optional[int] = None, log_file: str = DEFAULT_ERRORS_LOG) -> List[str]:
    """
    Reads the tail of bot_errors.log, optionally filtering by a specific student's chat_id.
    Enables root-cause diagnosis without loading entire log files into memory.
    """
    if not os.path.exists(log_file):
        return [f"Log file '{log_file}' does not exist."]

    matched_lines = []
    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
            tail_lines = all_lines[-max(1, lines * 3):]
            for line in reversed(tail_lines):
                if user_chat_id is not None:
                    if str(user_chat_id) in line:
                        matched_lines.append(line.rstrip())
                else:
                    matched_lines.append(line.rstrip())
                if len(matched_lines) >= lines:
                    break
        matched_lines.reverse()
        return matched_lines if matched_lines else ["No matching error entries found."]
    except Exception as exc:
        return [f"Error reading log file: {str(exc)}"]


@mcp.tool()
async def get_system_health() -> Dict[str, Any]:
    """
    Returns server CPU, RAM, and disk utilization metrics via psutil.
    Assists in detecting resource starvation or memory pressure.
    """
    try:
        cpu_pct = psutil.cpu_percent(interval=0.2)
        mem = psutil.virtual_memory()
        disk_pct = 0.0
        for disk_path in ["/", ".", os.path.abspath(os.sep)]:
            try:
                disk = psutil.disk_usage(disk_path)
                disk_pct = round(disk.percent, 1)
                break
            except Exception:
                continue
        return {
            "cpu_percent": round(cpu_pct, 1),
            "memory_used_mb": round(mem.used / (1024 * 1024), 1),
            "memory_total_mb": round(mem.total / (1024 * 1024), 1),
            "memory_percent": round(mem.percent, 1),
            "disk_percent": disk_pct
        }
    except Exception as exc:
        return {"error": str(exc)}


@mcp.tool()
async def get_user_profile_context(chat_id: int) -> Dict[str, Any]:
    """
    Retrieves student identity, active session status, and account standing
    from the local database to give context to support investigations.
    """
    user_row = await tdatabase.load_username(chat_id)
    session_data = await tdatabase.load_user_session(chat_id)
    username = user_row[2] if user_row and len(user_row) > 2 else None

    is_banned = False
    if username:
        is_banned = await tdatabase.get_bool_banned_username(username.lower())

    return {
        "chat_id": chat_id,
        "username": username or "Not Registered",
        "has_active_session": session_data is not None,
        "is_banned": bool(is_banned)
    }


async def _get_pattern_recipient_chat_ids(username_pattern: str) -> List[int]:
    """Fetch unique chat IDs whose roll number/username matches comma-separated patterns (e.g. '23951a,23955a')."""
    patterns = [p.strip().lower() for p in str(username_pattern).split(",") if p.strip()]
    if not patterns:
        return []

    matched_cids = set(tdatabase.fetch_sqlite_pattern_chat_ids(username_pattern))

    # PostgreSQL user_credentials (authoritative persistent store)
    try:
        conn = await pgdatabase.connect_pg_database()
        try:
            rows = await conn.fetch("SELECT chat_id, username FROM user_credentials")
            for row in rows or []:
                cid = row["chat_id"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
                uname = row["username"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]
                if cid and tdatabase.matches_username_pattern(uname, patterns):
                    matched_cids.add(int(cid))
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning(f"Could not query pattern users from Postgres: {exc}")

    return sorted(matched_cids)


async def _get_recipient_chat_ids(target: str = "admins") -> List[int]:
    """Fetch unique chat IDs for broadcast targeting."""
    admin_ids = await managers_handler.fetch_admin_chat_ids() or []
    maintainer_ids = await managers_handler.fetch_maintainer_chat_ids() or []
    manager_ids = list(set(admin_ids + maintainer_ids))

    if target == "admins":
        return manager_ids

    # For target == "all", combine Postgres with local SQLite fallback
    all_cids = set(manager_ids)
    try:
        pg_cids = await pgdatabase.get_all_chat_ids()
        if pg_cids:
            all_cids.update(pg_cids)
    except Exception as exc:
        logger.warning(f"Could not fetch chat_ids from Postgres: {exc}")

    # Fallback to local sessions / credentials if SQLite has chat_ids
    try:
        with sqlite3.connect(tdatabase.DATABASE_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id FROM sessions")
            for row in cursor.fetchall():
                if row[0]:
                    all_cids.add(int(row[0]))
    except Exception:
        pass

    try:
        with sqlite3.connect(tdatabase.CREDENTIALS_DATABASE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id FROM credentials")
            for row in cursor.fetchall():
                if row[0]:
                    all_cids.add(int(row[0]))
    except Exception:
        pass

    return list(all_cids)


@mcp.tool()
async def draft_announcement(
    raw_text: str,
    send_preview: bool = True,
    recipient_chat_id: Optional[int] = None
) -> Dict[str, Any]:
    """
    Formats raw announcement text into Telegram-ready dual-UI templates
    (monospace code block for updated_ui and markdown for traditional_ui).
    Optionally dispatches a test preview to a single recipient_chat_id or to all
    maintainers/admins when recipient_chat_id is omitted.
    """
    if not raw_text or not raw_text.strip():
        return {"success": False, "status": "invalid_input", "reason": "Announcement text cannot be empty."}

    text = raw_text.strip()
    msg_updated_ui = f"```ANNOUNCEMENT\n{text}\n```"
    msg_traditional_ui = f"**ANNOUNCEMENT**\n\n{text}"

    preview_sent = False
    preview_sent_count = 0
    preview_failed_count = 0
    preview_errors: List[str] = []
    if recipient_chat_id is not None:
        recipients = [int(recipient_chat_id)]
    else:
        admin_ids = await managers_handler.fetch_admin_chat_ids() or []
        maintainer_ids = await managers_handler.fetch_maintainer_chat_ids() or []
        recipients = list(set(admin_ids + maintainer_ids))

    bot_token = os.environ.get("BOT_TOKEN")
    if send_preview and recipients:
        if not bot_token:
            logger.info("Simulating announcement preview dispatch (no BOT_TOKEN set).")
            preview_sent = True
            preview_sent_count = len(recipients)
        else:
            telegram_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            async with httpx.AsyncClient(timeout=10.0) as client:
                for target_id in recipients:
                    try:
                        is_traditional = await _is_traditional_ui(target_id)
                        preview_html = _format_ui_html(
                            "ANNOUNCEMENT",
                            text,
                            is_traditional=is_traditional,
                            prefix_html="📢 <b>[ANNOUNCEMENT PREVIEW - NOT SENT TO USERS]</b>\n\n",
                        )
                        resp = await _send_telegram_message(
                            client,
                            telegram_url,
                            target_id,
                            preview_html,
                            parse_mode="HTML",
                        )
                        if resp.status_code == 200:
                            preview_sent_count += 1
                        else:
                            preview_failed_count += 1
                            err_text = getattr(resp, "text", "") or f"HTTP {resp.status_code}"
                            preview_errors.append(f"{target_id}: HTTP {resp.status_code} {err_text}")
                            logger.warning(f"Failed sending preview to {target_id}: HTTP {resp.status_code} {err_text}")
                    except Exception as e:
                        preview_failed_count += 1
                        preview_errors.append(f"{target_id}: {e}")
                        logger.warning(f"Could not send preview to {target_id}: {e}")
            preview_sent = preview_sent_count > 0

    return {
        "success": True,
        "formatted_updated_ui": msg_updated_ui,
        "formatted_traditional_ui": msg_traditional_ui,
        "preview_sent_to_managers": preview_sent,
        "preview_sent_count": preview_sent_count,
        "preview_failed_count": preview_failed_count,
        "preview_errors": preview_errors,
        "manager_recipients_count": len(recipients),
        "recipient_chat_id": recipient_chat_id,
    }


@mcp.tool()
async def broadcast_announcement(
    announcement_text: str,
    target: str = "admins",
    reason: Optional[str] = None,
    recipient_chat_id: Optional[int] = None,
    username_pattern: Optional[str] = None,
    dry_run: bool = False
) -> Dict[str, Any]:
    """
    Broadcasts an announcement to users using an asynchronous queue worker engine.
    - target='admins' (Default/Safe): Broadcasts only to bot admins and maintainers.
    - target='all': Broadcasts to all registered students and managers.
    - target='single' (or passing recipient_chat_id): Sends only to that single Telegram chat_id.
    - target='pattern' (or passing username_pattern, e.g. '23951a' or '23951a,23955a'):
      Matches roll numbers case-insensitively by prefix or wildcard (*, ?).
    - dry_run=True: Returns matched recipient count without sending any Telegram messages.
    Respects each recipient's Updated UI vs Traditional UI preference.
    """
    if not announcement_text or not announcement_text.strip():
        return {"status": "error", "reason": "Announcement text cannot be empty."}

    if target not in ("admins", "all", "single", "pattern"):
        return {"status": "error", "reason": f"Invalid target '{target}'. Must be 'admins', 'all', 'single', or 'pattern'."}

    if recipient_chat_id is not None:
        if int(recipient_chat_id) == 0:
            return {"status": "error", "reason": "recipient_chat_id must be a non-zero Telegram chat ID."}
        chat_ids = [int(recipient_chat_id)]
        effective_target = "single"
    elif target == "single":
        return {"status": "error", "reason": "recipient_chat_id is required when target='single'."}
    elif username_pattern is not None and str(username_pattern).strip():
        chat_ids = await _get_pattern_recipient_chat_ids(username_pattern)
        effective_target = "pattern"
    elif target == "pattern":
        return {"status": "error", "reason": "username_pattern is required when target='pattern' (e.g. '23951a,23955a')."}
    else:
        chat_ids = await _get_recipient_chat_ids(target=target)
        effective_target = target

    total_users = len(chat_ids)
    if dry_run:
        return {
            "status": "dry_run",
            "target": effective_target,
            "username_pattern": username_pattern,
            "recipient_chat_id": recipient_chat_id,
            "matched_recipients": total_users,
        }
    if total_users == 0:
        return {
            "status": "no_recipients",
            "target": effective_target,
            "username_pattern": username_pattern,
            "total_recipients": 0,
            "successful": 0,
            "failed": 0,
        }

    text = announcement_text.strip()

    bot_token = os.environ.get("BOT_TOKEN")
    start_time = time.perf_counter()

    # In simulated / test mode (no token set)
    if not bot_token:
        logger.info(f"Simulating broadcast to {total_users} recipients (target={effective_target}).")
        duration = round(time.perf_counter() - start_time, 2)
        return {
            "status": "completed",
            "simulated": True,
            "target": effective_target,
            "username_pattern": username_pattern,
            "recipient_chat_id": recipient_chat_id,
            "total_recipients": total_users,
            "successful": total_users,
            "failed": 0,
            "duration_seconds": duration,
            "reason": reason
        }

    queue: asyncio.Queue = asyncio.Queue()
    for cid in chat_ids:
        await queue.put(cid)

    successful = 0
    failed = 0
    telegram_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    WORKERS = min(12, max(1, total_users))
    DELAY = 0.05  # Controlled pacing between worker sends

    async with httpx.AsyncClient(timeout=10.0) as client:
        async def worker():
            nonlocal successful, failed
            while True:
                cid = await queue.get()
                if cid is None:
                    queue.task_done()
                    break

                try:
                    is_traditional = await _is_traditional_ui(cid)
                    send_text = _format_ui_html("ANNOUNCEMENT", text, is_traditional=is_traditional)

                    resp = await _send_telegram_message(
                        client,
                        telegram_url,
                        cid,
                        send_text,
                        parse_mode="HTML",
                    )

                    if resp.status_code == 200:
                        successful += 1
                        await asyncio.sleep(DELAY)
                    elif resp.status_code == 429:
                        # Telegram FloodWait backoff
                        retry_after = 5
                        try:
                            retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                        except Exception:
                            pass
                        logger.warning(f"Telegram FloodWait encountered for chat {cid}. Sleeping {retry_after}s.")
                        await asyncio.sleep(retry_after)
                        await queue.put(cid)  # Put back in queue to retry
                    else:
                        logger.warning(f"Failed sending announcement to {cid}: HTTP {resp.status_code}")
                        failed += 1
                except Exception as exc:
                    logger.error(f"Error sending announcement to {cid}: {exc}")
                    failed += 1
                finally:
                    queue.task_done()

        tasks = [asyncio.create_task(worker()) for _ in range(WORKERS)]
        await queue.join()
        for _ in range(WORKERS):
            await queue.put(None)
        await asyncio.gather(*tasks)

        duration = round(time.perf_counter() - start_time, 2)

        # Notify managers when a full or pattern broadcast completes
        if effective_target in ("all", "pattern"):
            admin_ids = await managers_handler.fetch_admin_chat_ids() or []
            maintainer_ids = await managers_handler.fetch_maintainer_chat_ids() or []
            all_managers = list(set(admin_ids + maintainer_ids))
            summary_body = (
                f"Target: {effective_target}\n"
                f"Total: {total_users}\n"
                f"Successful: {successful}\n"
                f"Failed: {failed}\n"
                f"Duration: {duration}s\n"
                f"Reason: {reason or 'Not Specified'}"
            )
            for m_id in all_managers:
                try:
                    m_traditional = await _is_traditional_ui(m_id)
                    summary_notice = _format_ui_html(
                        "BROADCAST COMPLETED",
                        summary_body,
                        is_traditional=m_traditional,
                        prefix_html="📢 " if m_traditional else "",
                    )
                    await _send_telegram_message(client, telegram_url, m_id, summary_notice, parse_mode="HTML")
                except Exception:
                    pass

    return {
        "status": "completed",
        "target": effective_target,
        "username_pattern": username_pattern,
        "recipient_chat_id": recipient_chat_id,
        "total_recipients": total_users,
        "successful": successful,
        "failed": failed,
        "duration_seconds": duration,
        "reason": reason
    }


@mcp.tool()
async def schedule_announcement(
    announcement_text: str,
    scheduled_at: str,
    target: str = "admins",
    recipient_chat_id: Optional[int] = None,
    username_pattern: Optional[str] = None
) -> Dict[str, Any]:
    """
    Schedules an announcement to be sent at a future IST time ('YYYY-MM-DD HH:MM' or 'HH:MM').
    Supports target='admins', 'all', 'single' (with recipient_chat_id), or 'pattern' (with username_pattern).
    """
    if not announcement_text or not announcement_text.strip():
        return {"success": False, "status": "invalid_input", "reason": "Announcement text cannot be empty."}
    if target not in ("admins", "all", "single", "pattern"):
        return {"success": False, "status": "invalid_input", "reason": f"Invalid target '{target}'."}

    if recipient_chat_id is not None:
        if int(recipient_chat_id) == 0:
            return {"success": False, "status": "invalid_input", "reason": "recipient_chat_id must be non-zero."}
        effective_target = "single"
    elif target == "single":
        return {"success": False, "status": "invalid_input", "reason": "recipient_chat_id is required when target='single'."}
    elif username_pattern is not None and str(username_pattern).strip():
        effective_target = "pattern"
    elif target == "pattern":
        return {"success": False, "status": "invalid_input", "reason": "username_pattern is required when target='pattern'."}
    else:
        effective_target = target

    try:
        normalized_time = tdatabase.parse_schedule_time_ist(scheduled_at)
    except ValueError as err:
        return {"success": False, "status": "invalid_input", "reason": str(err)}

    schedule_id = f"ann_{uuid.uuid4().hex[:8]}"
    clean_text = announcement_text.strip()
    await tdatabase.store_scheduled_announcement(
        schedule_id=schedule_id,
        announcement_text=clean_text,
        target=effective_target,
        scheduled_at=normalized_time,
        recipient_chat_id=recipient_chat_id,
        username_pattern=username_pattern,
        status="pending",
    )
    stored = await tdatabase.fetch_scheduled_announcement(schedule_id)
    if stored:
        try:
            await pgdatabase.store_scheduled_announcement(**stored)
        except Exception:
            pass

    return {
        "success": True,
        "schedule_id": schedule_id,
        "scheduled_at_ist": normalized_time,
        "target": effective_target,
        "recipient_chat_id": recipient_chat_id,
        "username_pattern": username_pattern,
        "status": "pending",
    }


@mcp.tool()
async def list_scheduled_announcements(status: str = "pending", limit: int = 20) -> List[Dict[str, Any]]:
    """
    Lists scheduled announcements filtered by status ('pending', 'sent', 'cancelled', 'failed', or 'all').
    """
    return await tdatabase.fetch_scheduled_announcements(status=status, limit=limit)


@mcp.tool()
async def edit_scheduled_announcement(
    schedule_id: str,
    announcement_text: Optional[str] = None,
    scheduled_at: Optional[str] = None,
    target: Optional[str] = None,
    recipient_chat_id: Optional[int] = None,
    username_pattern: Optional[str] = None
) -> Dict[str, Any]:
    """
    Edits a pending scheduled announcement's time, message text, and/or target.
    Only announcements with status='pending' can be modified.
    """
    existing = await tdatabase.fetch_scheduled_announcement(schedule_id)
    if not existing:
        return {"success": False, "status": "not_found", "reason": f"Schedule ID '{schedule_id}' not found."}
    if existing["status"] != "pending":
        return {"success": False, "status": "not_editable", "reason": f"Cannot edit '{schedule_id}' (status={existing['status']})."}

    updates: Dict[str, Any] = {}
    if announcement_text is not None:
        if not announcement_text.strip():
            return {"success": False, "status": "invalid_input", "reason": "announcement_text cannot be empty."}
        updates["announcement_text"] = announcement_text.strip()

    if scheduled_at is not None:
        try:
            updates["scheduled_at"] = tdatabase.parse_schedule_time_ist(scheduled_at)
        except ValueError as err:
            return {"success": False, "status": "invalid_input", "reason": str(err)}

    if target is not None:
        if target not in ("admins", "all", "single", "pattern"):
            return {"success": False, "status": "invalid_input", "reason": f"Invalid target '{target}'."}
        if target == "single":
            cid = recipient_chat_id if recipient_chat_id is not None else existing.get("recipient_chat_id")
            if not cid:
                return {"success": False, "status": "invalid_input", "reason": "recipient_chat_id is required for target='single'."}
            updates["target"] = "single"
            updates["recipient_chat_id"] = int(cid)
            updates["username_pattern"] = None
        elif target == "pattern":
            pat = username_pattern if username_pattern is not None else existing.get("username_pattern")
            if not pat or not str(pat).strip():
                return {"success": False, "status": "invalid_input", "reason": "username_pattern is required for target='pattern'."}
            updates["target"] = "pattern"
            updates["username_pattern"] = str(pat).strip()
            updates["recipient_chat_id"] = None
        else:
            updates["target"] = target
            updates["recipient_chat_id"] = None
            updates["username_pattern"] = None
    else:
        if recipient_chat_id is not None:
            updates["target"] = "single"
            updates["recipient_chat_id"] = int(recipient_chat_id)
            updates["username_pattern"] = None
        elif username_pattern is not None:
            updates["target"] = "pattern"
            updates["username_pattern"] = username_pattern.strip()
            updates["recipient_chat_id"] = None

    if not updates:
        return {"success": False, "status": "no_changes", "reason": "Provide at least one field to edit."}

    await tdatabase.update_scheduled_announcement(schedule_id, **updates)
    updated = await tdatabase.fetch_scheduled_announcement(schedule_id)
    if updated:
        try:
            await pgdatabase.store_scheduled_announcement(**updated)
        except Exception:
            pass

    return {"success": True, "announcement": updated}


@mcp.tool()
async def cancel_scheduled_announcement(schedule_id: str) -> Dict[str, Any]:
    """Cancels a pending scheduled announcement."""
    existing = await tdatabase.fetch_scheduled_announcement(schedule_id)
    if not existing:
        return {"success": False, "status": "not_found", "reason": f"Schedule ID '{schedule_id}' not found."}
    if existing["status"] != "pending":
        return {"success": False, "status": "already_processed", "reason": f"'{schedule_id}' is already '{existing['status']}'."}

    await tdatabase.update_scheduled_announcement(schedule_id, status="cancelled")
    updated = await tdatabase.fetch_scheduled_announcement(schedule_id)
    if updated:
        try:
            await pgdatabase.store_scheduled_announcement(**updated)
        except Exception:
            pass

    return {"success": True, "schedule_id": schedule_id, "status": "cancelled"}


@mcp.tool()
async def set_update_announcement(announcement_text: Optional[str] = None, active: bool = True) -> Dict[str, Any]:
    """
    Sets or clears the active post-update announcement.
    When active, each user receives this notice ONCE right after their next bot interaction
    (respecting their Updated/Traditional UI setting) instead of blasting everyone at once.
    """
    if not active:
        await tdatabase.deactivate_update_announcements()
        try:
            await pgdatabase.deactivate_update_announcements()
        except Exception:
            pass
        return {"success": True, "active": False, "status": "cleared"}

    if not announcement_text or not announcement_text.strip():
        return {"success": False, "status": "invalid_input", "reason": "announcement_text is required when active=True."}

    update_id = f"upd_{uuid.uuid4().hex[:8]}"
    clean_text = announcement_text.strip()
    await tdatabase.set_update_announcement(update_id, clean_text, active=True)
    try:
        await pgdatabase.set_update_announcement(update_id, clean_text, active=True)
    except Exception:
        pass

    return {
        "success": True,
        "active": True,
        "update_id": update_id,
        "announcement_text": clean_text,
    }


@mcp.tool()
async def get_update_announcement_status() -> Dict[str, Any]:
    """Returns the currently active post-update announcement and how many users have seen it."""
    active = await tdatabase.fetch_active_update_announcement()
    if not active:
        return {"active": False, "update_id": None, "seen_count": 0}
    seen_count = await tdatabase.count_update_announcement_seen(active["update_id"])
    return {
        "active": True,
        "update_id": active["update_id"],
        "announcement_text": active["announcement_text"],
        "created_at": active["created_at"],
        "seen_count": seen_count,
    }


@mcp.tool()
async def upsert_tracked_issue(
    title: str,
    severity: str = "medium",
    status: str = "open",
    issue_id: Optional[str] = None,
    error_signature: Optional[str] = None,
    proposed_fix: Optional[str] = None,
    commit_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create or update a tracked issue in PostgreSQL & SQLite.
    severity: 'low', 'medium', or 'high'
    status: 'open', 'awaiting_approval', 'approved', 'fixed', 'manual', or 'ignored'
    """
    iid = (issue_id or "").strip() or f"iss_{uuid.uuid4().hex[:8]}"
    sev = severity.strip().lower() if severity else "medium"
    st = status.strip().lower() if status else "open"
    now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
    item = await tdatabase.upsert_tracked_issue(
        iid,
        title.strip(),
        error_signature=error_signature,
        severity=sev,
        status=st,
        proposed_fix=proposed_fix,
        commit_hash=commit_hash,
    )
    await pgdatabase.upsert_tracked_issue(
        iid,
        title.strip(),
        error_signature=error_signature,
        severity=sev,
        status=st,
        proposed_fix=proposed_fix,
        commit_hash=commit_hash,
        now_ist=now_ist,
    )
    return {"success": True, "issue": item}


@mcp.tool()
async def list_tracked_issues(status: str = "all", limit: int = 30) -> List[Dict[str, Any]]:
    """List tracked issues from PostgreSQL (or SQLite fallback)."""
    items = await pgdatabase.list_tracked_issues(status=status, limit=limit)
    if not items:
        items = await tdatabase.list_tracked_issues(status=status, limit=limit)
    return items


@mcp.tool()
async def mark_issue_fixed(
    issue_id: str,
    commit_hash: Optional[str] = None,
    fix_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """Mark a tracked issue as fixed so the 9 PM IST server digest reports it to admins & maintainers."""
    existing = await pgdatabase.fetch_tracked_issue(issue_id) or await tdatabase.fetch_tracked_issue(issue_id)
    title = existing["title"] if existing else issue_id
    sev = existing.get("severity", "medium") if existing else "medium"
    now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
    item = await tdatabase.upsert_tracked_issue(
        issue_id,
        title,
        severity=sev,
        status="fixed",
        proposed_fix=fix_summary,
        commit_hash=commit_hash,
    )
    await pgdatabase.upsert_tracked_issue(
        issue_id,
        title,
        severity=sev,
        status="fixed",
        proposed_fix=fix_summary,
        commit_hash=commit_hash,
        now_ist=now_ist,
    )
    return {"success": True, "issue": item}


@mcp.tool()
async def request_admin_fix_approval(
    title: str,
    root_cause: str,
    proposed_fix: str,
    severity: str = "high",
    error_signature: Optional[str] = None,
    issue_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Record a high-impact issue as 'awaiting_approval' and send an interactive approval
    prompt (Approve Auto-Fix / Fix Myself / Suggest Fix) to Admins only.
    """
    iid = (issue_id or "").strip() or f"iss_{uuid.uuid4().hex[:8]}"
    now_ist = datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
    await tdatabase.upsert_tracked_issue(
        iid,
        title.strip(),
        error_signature=error_signature,
        severity=severity,
        status="awaiting_approval",
        proposed_fix=proposed_fix.strip(),
    )
    await pgdatabase.upsert_tracked_issue(
        iid,
        title.strip(),
        error_signature=error_signature,
        severity=severity,
        status="awaiting_approval",
        proposed_fix=proposed_fix.strip(),
        now_ist=now_ist,
    )

    bot_token = (os.environ.get("BOT_TOKEN") or "").strip().strip('"').strip("'")
    if not bot_token:
        return {"success": False, "issue_id": iid, "reason": "BOT_TOKEN not configured"}

    admin_ids = list(set(await managers_handler.fetch_admin_chat_ids() or []))
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "Approve Auto-Fix", "callback_data": f"manager_approve_fix:{iid}"},
                {"text": "Fix Myself", "callback_data": f"manager_manual_fix:{iid}"},
            ],
            [
                {"text": "Suggest Fix", "callback_data": f"manager_suggest_fix:{iid}"},
            ],
        ]
    }
    body_text = (
        f"Issue ID: {iid} ({severity.upper()})\n"
        f"Title: {title.strip()}\n\n"
        f"Root Cause:\n{root_cause.strip()}\n\n"
        f"Proposed Fix:\n{proposed_fix.strip()}\n\n"
        "Action Required: Any admin needs to approve this fix below (or choose Fix Myself / Suggest Fix)."
    )
    telegram_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    sent = 0
    async with httpx.AsyncClient(timeout=15.0) as client:
        for aid in admin_ids:
            try:
                is_trad = await _is_traditional_ui(aid)
                msg_html = _format_ui_html("FIX APPROVAL NEEDED", body_text, is_traditional=is_trad)
                resp = await client.post(
                    telegram_url,
                    json={
                        "chat_id": aid,
                        "text": msg_html,
                        "parse_mode": "HTML",
                        "reply_markup": reply_markup,
                    },
                )
                if resp.status_code == 200:
                    sent += 1
            except Exception as exc:
                logger.warning("Failed sending fix approval to admin %s: %s", aid, exc)

    return {"success": sent > 0, "issue_id": iid, "admins_notified": sent}


@mcp.tool()
async def queue_silent_autofix(reason: str, issue_id: Optional[str] = None) -> Dict[str, Any]:
    """Queue a silent autonomous fix job for small/medium bugs without notifying admins immediately."""
    now_mono = time.monotonic()
    pc_online = (now_mono - _AUTOFIX_STATE["last_poller_seen"]) < 20.0
    if _AUTOFIX_STATE["pending_job"] is not None or (_AUTOFIX_STATE["poller_running"] and pc_online):
        return {"status": "already_running", "pc_online": pc_online}
    _AUTOFIX_STATE["pending_job"] = {
        "reason": f"{reason.strip()}" + (f" [issue_id={issue_id}]" if issue_id else ""),
        "requested_by": "triage-monitor",
        "created_at": datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S"),
    }
    return {"status": "queued", "pc_online": pc_online, "issue_id": issue_id}


_AUTOFIX_STATE: Dict[str, Any] = {
    "pending_job": None,
    "last_poller_seen": 0.0,
    "poller_running": False,
}


class MCPAuthMiddleware:
    """
    Pure ASGI middleware handling healthcheck endpoints and optional password auth
    for remote MCP clients without buffering SSE streams.
    Supports:
    - Authorization: Bearer <password>
    - X-MCP-Password: <password>
    - X-API-Key: <password>
    - Query parameter: ?password=<password> or ?token=<password>
    """
    def __init__(self, app, password: Optional[str] = None):
        self.app = app
        self.expected_password = password

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        path = scope.get("path", "/")

        # Allow preflight CORS
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        # Allow health checks without authentication
        if path in ("/", "/health", "/healthz", "/ping"):
            response = JSONResponse({"status": "healthy", "service": "iare-mcp-server"})
            await response(scope, receive, send)
            return

        headers = Headers(scope=scope)
        query_params = QueryParams(scope.get("query_string", b""))

        if self.expected_password:
            auth_header = headers.get("authorization", "")
            bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else None
            custom_header = headers.get("x-mcp-password") or headers.get("x-api-key")
            query_token = query_params.get("password") or query_params.get("token")

            provided_token = bearer or custom_header or query_token
            if not provided_token or provided_token != self.expected_password:
                client = scope.get("client")
                client_ip = client[0] if client else "unknown"
                logger.warning("Unauthorized MCP request rejected from %s for %s", client_ip, path)
                response = Response("Unauthorized: Invalid or missing MCP password", status_code=401)
                await response(scope, receive, send)
                return

        if path == "/autofix/trigger" and method == "POST":
            body = await Request(scope, receive).body()
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                payload = {}
            now_mono = time.monotonic()
            pc_online = (now_mono - _AUTOFIX_STATE["last_poller_seen"]) < 20.0
            if _AUTOFIX_STATE["pending_job"] is not None or (_AUTOFIX_STATE["poller_running"] and pc_online):
                resp = JSONResponse({"status": "already_running", "pc_online": pc_online})
            else:
                _AUTOFIX_STATE["pending_job"] = {
                    "reason": str(payload.get("reason") or "Manual emergency autofix"),
                    "requested_by": str(payload.get("requested_by") or "Admin"),
                    "created_at": datetime.now(timezone("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S"),
                }
                resp = JSONResponse({"status": "queued", "pc_online": pc_online})
            await resp(scope, receive, send)
            return

        if path == "/autofix/poll" and method == "GET":
            running_flag = query_params.get("running", "0") == "1"
            _AUTOFIX_STATE["last_poller_seen"] = time.monotonic()
            _AUTOFIX_STATE["poller_running"] = running_flag
            job = None
            if not running_flag and _AUTOFIX_STATE["pending_job"] is not None:
                job = _AUTOFIX_STATE["pending_job"]
                _AUTOFIX_STATE["pending_job"] = None
            resp = JSONResponse({"job": job})
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def get_sse_app_with_auth(host: str = "0.0.0.0", password: Optional[str] = None):
    """Return the Starlette SSE application with healthcheck and optional password middleware."""
    app = mcp.sse_app(host=host)
    if password:
        logger.info("Enabling MCP password protection middleware.")
    else:
        logger.info("MCP password protection is disabled (MCP_PASSWORD is not set).")
    app.add_middleware(MCPAuthMiddleware, password=password)
    return app


def main():
    """Main entrypoint when launched as a standalone MCP server."""
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
    password = os.environ.get("MCP_PASSWORD", "").strip() or None

    if transport == "sse":
        import uvicorn
        import anyio
        host = os.environ.get("MCP_HOST", "0.0.0.0").strip()
        raw_port = os.environ.get("MCP_PORT") or os.environ.get("PORT") or "8000"
        port = int(raw_port)
        logger.info("Starting IARE-BOT MCP Server over SSE on %s:%d (Protected: %s)...", 
                    host, port, bool(password))
        app = get_sse_app_with_auth(host=host, password=password)
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=mcp.settings.log_level.lower()
        )
        server = uvicorn.Server(config)
        anyio.run(server.serve)
    else:
        logger.info("Starting IARE-BOT MCP Server over stdio transport (Protected: %s)...", bool(password))
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
