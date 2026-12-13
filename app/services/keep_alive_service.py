"""Render & Cloud Platform Keep-Alive Anti-Sleep Service.

Automatically pings the application's public URL (/health) every few seconds
(configurable via KEEP_ALIVE_INTERVAL_SECONDS, default 30s) to prevent Render
free tier (and similar serverless/PaaS providers) from spinning down after
inactivity.
"""

import asyncio
from datetime import datetime, timezone
import logging
import os
from typing import Any, Dict, Optional
from urllib.parse import urlparse
import httpx

logger = logging.getLogger("app.keep_alive")

_task: Optional[asyncio.Task] = None
_stats: Dict[str, Any] = {
    "enabled": False,
    "target_url": None,
    "interval_seconds": 30,
    "interval_minutes": 1,
    "total_pings": 0,
    "successful_pings": 0,
    "last_ping_at": None,
    "last_status_code": None,
    "last_error": None,
}


def resolve_keep_alive_url() -> Optional[str]:
    """Resolve the external URL to ping from Render or user environment variables."""
    # 1. Explicit user override
    explicit_url = os.getenv("KEEP_ALIVE_URL", "").strip()
    if explicit_url:
        return explicit_url.rstrip("/")

    # 2. Render standard environment variables (auto-injected by Render platform)
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if render_url:
        return render_url.rstrip("/")

    render_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_hostname:
        prefix = "https://" if not render_hostname.startswith("http") else ""
        return f"{prefix}{render_hostname}".rstrip("/")

    # 3. Fallback to configured public webhook origin (excluding local/ngrok tunnels unless explicit)
    for env_key in ("WHATSAPP_WEBHOOK_URL", "TELEGRAM_WEBHOOK_URL"):
        raw = os.getenv(env_key, "").strip()
        if raw.startswith(("http://", "https://")):
            parsed = urlparse(raw)
            host = (parsed.hostname or "").lower()
            if parsed.netloc and host not in ("localhost", "127.0.0.1", "0.0.0.0") and not host.endswith(".ngrok-free.dev"):
                return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")

    # 4. Local test fallback if explicitly enabled
    if os.getenv("KEEP_ALIVE_FORCE_LOCAL", "").casefold() in ("true", "1", "yes"):
        port = os.getenv("PORT", "8000")
        return f"http://127.0.0.1:{port}"

    return None


def resolve_keep_alive_interval_seconds() -> int:
    """Resolve ping interval in seconds (supports sub-minute intervals, default 30s)."""
    raw_secs = os.getenv("KEEP_ALIVE_INTERVAL_SECONDS", "").strip()
    if raw_secs:
        try:
            return max(10, int(raw_secs))
        except ValueError:
            pass

    raw_mins = os.getenv("KEEP_ALIVE_INTERVAL_MINUTES", "").strip()
    if raw_mins:
        try:
            return max(10, int(raw_mins) * 60)
        except ValueError:
            pass

    return 30


async def _ping_health(client: httpx.AsyncClient, target_url: str) -> None:
    """Send an async GET request to the /health endpoint to prevent cloud sleep."""
    health_url = f"{target_url}/health"
    _stats["total_pings"] += 1
    _stats["last_ping_at"] = datetime.now(timezone.utc).isoformat()

    try:
        response = await client.get(
            health_url,
            timeout=15.0,
            headers={"User-Agent": "Kodnexus-Render-KeepAlive/1.0"},
        )
        _stats["last_status_code"] = response.status_code
        _stats["last_error"] = None
        if response.status_code == 200:
            _stats["successful_pings"] += 1
            logger.info(
                "[KEEP-ALIVE] Ping sent to %s -> Status: %d OK (Render anti-sleep active)",
                health_url,
                response.status_code,
            )
        else:
            logger.warning(
                "[KEEP-ALIVE] Ping sent to %s -> Unexpected status: %d",
                health_url,
                response.status_code,
            )
    except Exception as exc:
        _stats["last_status_code"] = None
        _stats["last_error"] = str(exc)
        logger.warning(
            "[KEEP-ALIVE] Failed to ping %s: %s (will retry next interval)",
            health_url,
            exc,
        )


async def _keep_alive_loop(interval_seconds: int, target_url: str) -> None:
    """Background loop that periodically pings the public health endpoint."""
    logger.info(
        "[KEEP-ALIVE] Anti-sleep worker started. Pinging '%s/health' every %d seconds.",
        target_url,
        interval_seconds,
    )
    async with httpx.AsyncClient(follow_redirects=True) as client:
        # Initial small delay before first ping to allow server startup to complete
        await asyncio.sleep(min(5, interval_seconds))
        while True:
            await _ping_health(client, target_url)
            await asyncio.sleep(interval_seconds)


def start_keep_alive() -> Optional[asyncio.Task]:
    """Start the background keep-alive task if target URL is resolved."""
    global _task, _stats

    # Allow disabling via env var if on paid 24/7 plan or local testing
    if os.getenv("KEEP_ALIVE_ENABLED", "true").casefold() in ("false", "0", "no"):
        logger.info("[KEEP-ALIVE] Keep-alive service disabled via KEEP_ALIVE_ENABLED=false.")
        return None

    target_url = resolve_keep_alive_url()
    interval_seconds = resolve_keep_alive_interval_seconds()

    _stats["enabled"] = bool(target_url)
    _stats["target_url"] = target_url
    _stats["interval_seconds"] = interval_seconds
    _stats["interval_minutes"] = max(1, round(interval_seconds / 60))

    if not target_url:
        logger.info(
            "[KEEP-ALIVE] No RENDER_EXTERNAL_URL or KEEP_ALIVE_URL found. "
            "Anti-sleep worker will remain dormant until configured."
        )
        return None

    if _task is not None and not _task.done():
        return _task

    _task = asyncio.create_task(_keep_alive_loop(interval_seconds, target_url))
    return _task


def stop_keep_alive() -> None:
    """Cancel and clean up the background keep-alive task."""
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
        logger.info("[KEEP-ALIVE] Anti-sleep worker stopped.")


def get_keep_alive_stats() -> Dict[str, Any]:
    """Return runtime diagnostic statistics about the keep-alive service."""
    return dict(_stats)

