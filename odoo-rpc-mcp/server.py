"""
Odoo RPC MCP Server — Full XML-RPC/JSON-RPC access to Odoo.

Supports:
- Multiple Odoo connections (by alias)
- Auth: user/password or user/apikey
- XML-RPC (Odoo 8+) and JSON-RPC (Odoo 14+)
- Full CRUD: search, read, search_read, create, write, unlink
- execute_kw: call any model method
- fields_get: model introspection
- report: generate PDF reports
- SSE/HTTP and Streamable HTTP transport for Docker deployment

Transport: Streamable HTTP (recommended) or SSE/HTTP fallback
"""
__version__ = "3.3.21"

import asyncio
import hmac
import json
import logging
import os
import signal
import sqlite3
import sys
import uuid
import unicodedata
import xmlrpc.client
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import Server
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import TextContent, Tool

from google_service import GoogleServiceManager, GoogleRegistry
from telegram_service import TelegramServiceManager, TelegramRegistry
import telegram_agent

import ai_usage_log
import ai_vision_service
import ai_invoice_engine
import tenant_router
import sql_executor
import tool_security
import elevation
import api_key_manager
import provisioning_api
import fleet_manager
import secrets_registry
import totp_core
import module_deploy
import supervisor_deploy
import client_onboard
import backup_manager
import health_monitor
import supervisor_dispatch
import session_handoff
import tenant_migrate
import tg_listen_helper

# ─── Feature flags ───────────────────────────────────────────
# MCP_DISABLE_FEATURES=ssh,portainer,github,google,telegram,memory,ai,public,website,web,proxy
# Comma-separated list of feature groups to hide from tool listing and block on call.
# Proxy service names (portainer, github, …) are also accepted — they skip discovery.
_RAW_DISABLE = os.environ.get("MCP_DISABLE_FEATURES", "")
DISABLED_FEATURES: set[str] = {f.strip().lower() for f in _RAW_DISABLE.split(",") if f.strip()}

# Map feature name → tool name prefixes / exact names to suppress
_FEATURE_PREFIXES: dict[str, tuple] = {
    "ssh":       ("ssh_", "git_remote"),
    "google":    ("google_",),
    "telegram":  ("telegram_",),
    "memory":    ("memory_",),
    "proxy":     ("proxy_call", "proxy_discover", "proxy_refresh"),
    "ai":        ("ai_",),
    "public":    ("public_access_",),
    "website":   ("odoo_website_",),
    "web":       ("odoo_web_",),
    "totp":      ("identify_totp_", "identify_verify_totp"),
}

def _sql_lit(value) -> str:
    """SQL string literal in SINGLE quotes, for embedding in generated ir.actions.server code.

    Never use json.dumps() for this: it emits DOUBLE quotes, and the generated code wraps
    every statement in env.cr.execute("..."), so a double-quoted value closes that string
    early. A date then becomes a bare Python literal and raises
    "leading zeros in decimal integer literals are not permitted" — before anything runs.
    """
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def _tool_disabled(tool_name: str) -> bool:
    """Return True if this tool belongs to a disabled feature group."""
    for feature, prefixes in _FEATURE_PREFIXES.items():
        if feature in DISABLED_FEATURES:
            if any(tool_name == p or tool_name.startswith(p) for p in prefixes):
                return True
    return False

if DISABLED_FEATURES:
    import logging as _log
    _log.getLogger(__name__).info(f"Disabled features: {sorted(DISABLED_FEATURES)}")

# ─── MCP Proxy (client for sub-services) ────────────────────

PROXY_CONFIG_FILE = Path(os.environ.get("PROXY_CONFIG_FILE", "/data/proxy_services.json"))
PROXY_CONFIG_ENV = os.environ.get("PROXY_SERVICES_JSON", "")


def _proxy_services():
    """Load proxy config from JSON file, env var, or defaults."""
    # 1. Try config file
    if PROXY_CONFIG_FILE.is_file():
        try:
            with open(PROXY_CONFIG_FILE, "r", encoding="utf-8") as f:
                services = json.load(f)
            logger.info(f"Proxy config loaded from {PROXY_CONFIG_FILE}: {list(services.keys())}")
            # Expand env vars in headers
            for svc in services.values():
                if "headers" in svc:
                    svc["headers"] = {
                        k: os.path.expandvars(v) for k, v in svc["headers"].items()
                    }
            return services
        except Exception as e:
            logger.warning(f"Proxy config file error: {e}")

    # 2. Try env var (JSON string)
    if PROXY_CONFIG_ENV:
        try:
            services = json.loads(PROXY_CONFIG_ENV)
            logger.info(f"Proxy config from PROXY_SERVICES_JSON: {list(services.keys())}")
            return services
        except Exception as e:
            logger.warning(f"Proxy config env error: {e}")

    # 3. Defaults (backwards compatible)
    github_token = os.environ.get("GITHUB_TOKEN", "")
    return {
        "portainer": {"transport": "sse", "url": "http://portainer-mcp:8085/sse"},
        "github": {
            "transport": "http",
            "url": "http://github-mcp:8086/mcp",
            "headers": {"Authorization": f"Bearer {github_token}"} if github_token else {},
        },
        "teams": {"transport": "sse", "url": "http://teams-mcp:8087/sse"},
    }

PROXY_SERVICES = None  # lazy init
PROXY_TOOLS: dict[str, dict] = {}  # "portainer__listStacks" -> {"service": "portainer", "tool": "listStacks"}
PROXY_TOOL_DEFS: list[Tool] = []  # Tool definitions for proxied tools


def _get_proxy_services():
    global PROXY_SERVICES
    if PROXY_SERVICES is None:
        PROXY_SERVICES = _proxy_services()
    return PROXY_SERVICES


def _discover_proxy_tools(only_services: set | None = None):
    """Connect to sub-services and register their tools with prefixed names.
    Merges with existing discoveries — never loses previously found tools."""
    global PROXY_TOOLS, PROXY_TOOL_DEFS
    services = _get_proxy_services()
    if only_services:
        services = {k: v for k, v in services.items() if k in only_services}
    # Skip proxy services that are in DISABLED_FEATURES
    if DISABLED_FEATURES:
        services = {k: v for k, v in services.items() if k not in DISABLED_FEATURES}

    for svc_name, svc_config in services.items():
        try:
            raw_tools = _proxy_list_tools(svc_name)
            if raw_tools and not any("error" in t for t in raw_tools):
                # Remove old tools from this service
                PROXY_TOOLS = {k: v for k, v in PROXY_TOOLS.items() if v["service"] != svc_name}
                PROXY_TOOL_DEFS = [t for t in PROXY_TOOL_DEFS if not t.name.startswith(f"{svc_name}__")]
                # Add new
                for t in raw_tools:
                    prefixed = f"{svc_name}__{t['name']}"
                    PROXY_TOOLS[prefixed] = {"service": svc_name, "tool": t["name"]}
                    PROXY_TOOL_DEFS.append(Tool(
                        name=prefixed,
                        description=f"[{svc_name}] {t.get('description', t['name'])}",
                        inputSchema=t.get("inputSchema", {"type": "object", "properties": {}}),
                    ))
                logger.info(f"Proxy: discovered {len(raw_tools)} tools from {svc_name}")
                try:
                    import metrics
                    metrics.observe_proxy_discovery(svc_name, "ok")
                except Exception:
                    pass
            else:
                logger.warning(f"Proxy: {svc_name} returned no tools or error")
                try:
                    import metrics
                    metrics.observe_proxy_discovery(svc_name, "empty")
                except Exception:
                    pass
        except Exception as e:
            logger.warning(f"Proxy: failed to discover {svc_name}: {e}")
            try:
                import metrics
                metrics.observe_proxy_discovery(svc_name, "error")
            except Exception:
                pass

    logger.info(f"Proxy: total {len(PROXY_TOOLS)} proxied tools registered")


def _discover_one(name: str) -> list[Tool]:
    """Targeted discovery for tenant_router. Side-effect: populates PROXY_TOOLS
    so that call_tool() can dispatch this tenant's tools. Returns the slice of
    PROXY_TOOL_DEFS that belong to this tenant (already prefixed)."""
    _discover_proxy_tools(only_services={name})
    return [t for t in PROXY_TOOL_DEFS if t.name.startswith(f"{name}__")]


def _proxy_call_isolated(service: str, tool_name: str, arguments: dict) -> Any:
    """Run proxy call in an isolated thread with its own event loop."""
    import concurrent.futures
    def _run():
        return asyncio.run(_async_proxy_call_impl(service, tool_name, arguments))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_run).result(timeout=60)


async def _async_proxy_call_impl(service: str, tool_name: str, arguments: dict) -> Any:
    """Actual async implementation — runs in a fresh event loop."""
    services = _get_proxy_services()
    if service not in services:
        return {"error": f"Unknown service: {service}"}
    svc = services[service]
    transport_type = svc["transport"]
    url = svc["url"]
    headers = svc.get("headers", {})

    try:
        if transport_type == "sse":
            from mcp.client.sse import sse_client
            from mcp import ClientSession
            async with sse_client(url, headers=headers, timeout=60, sse_read_timeout=120) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)
        else:
            from mcp.client.streamable_http import streamablehttp_client
            from mcp import ClientSession
            async with streamablehttp_client(url, headers=headers, timeout=60) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)

        texts = []
        for item in result.content:
            if hasattr(item, "text"):
                texts.append(item.text)
        combined = "\n".join(texts) if texts else str(result)
        try:
            return json.loads(combined)
        except (json.JSONDecodeError, TypeError):
            return {"result": combined}
    except BaseException as e:
        detail = str(e)
        if hasattr(e, 'exceptions'):
            detail = "; ".join(f"{type(sub).__name__}: {sub}" for sub in e.exceptions)
        return {"error": f"Proxy {service}/{tool_name}: {detail}"}


async def _async_proxy_call(service: str, tool_name: str, arguments: dict) -> Any:
    """Proxy call — SSE via subprocess (isolated process), HTTP via MCP client."""
    services = _get_proxy_services()
    if service not in services:
        return {"error": f"Unknown service: {service}"}
    svc = services[service]
    transport_type = svc["transport"]
    url = svc["url"]
    headers = svc.get("headers", {})

    try:
        if transport_type == "sse":
            # SSE supergateway requires isolated process (event loop conflict with uvicorn)
            return await asyncio.get_event_loop().run_in_executor(
                None, _subprocess_sse_call, url, tool_name, arguments)
        else:
            from mcp.client.streamable_http import streamablehttp_client
            from mcp import ClientSession
            async with streamablehttp_client(url, headers=headers, timeout=60) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)
            texts = [item.text for item in result.content if hasattr(item, "text")]
            combined = "\n".join(texts) if texts else str(result)
            try:
                return json.loads(combined)
            except (json.JSONDecodeError, TypeError):
                return {"result": combined}
    except BaseException as e:
        detail = str(e)
        if hasattr(e, 'exceptions'):
            detail = "; ".join(f"{type(sub).__name__}: {sub}" for sub in e.exceptions)
        logger.error(f"Proxy {service}/{tool_name}: {detail}")
        return {"error": f"Proxy {service}/{tool_name}: {detail}"}


def _subprocess_sse_call(url: str, tool_name: str, arguments: dict) -> Any:
    """Call SSE MCP tool via subprocess — fully isolated event loop."""
    import subprocess
    script = f'''
import asyncio, json, sys
from mcp.client.sse import sse_client
from mcp import ClientSession

async def main():
    async with sse_client({url!r}, timeout=60, sse_read_timeout=120) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool({tool_name!r}, {json.dumps(arguments)})
            texts = [item.text for item in result.content if hasattr(item, "text")]
            print(json.dumps({{"result": "\\n".join(texts)}}))

asyncio.run(main())
'''
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            return {"error": f"SSE subprocess: {proc.stderr.strip()[-500:]}"}
        output = proc.stdout.strip()
        if not output:
            return {"error": "SSE subprocess: no output"}
        data = json.loads(output)
        text = data.get("result", "")
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"result": text}
    except subprocess.TimeoutExpired:
        return {"error": "SSE subprocess: timeout"}
    except Exception as e:
        return {"error": f"SSE subprocess: {str(e)}"}


def _proxy_call(service: str, tool_name: str, arguments: dict) -> Any:
    """Forward a tool call to an internal MCP sub-service."""
    services = _get_proxy_services()
    if service not in services:
        return {"error": f"Unknown service: {service}"}
    svc = services[service]
    transport_type = svc["transport"]
    url = svc["url"]
    headers = svc.get("headers", {})

    async def _do_call():
        if transport_type == "sse":
            from mcp.client.sse import sse_client
            from mcp import ClientSession
            async with sse_client(url, headers=headers, timeout=60, sse_read_timeout=120) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)
                    return result
        else:
            from mcp.client.streamable_http import streamablehttp_client
            from mcp import ClientSession
            async with streamablehttp_client(url, headers=headers, timeout=60) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)
                    return result

    import concurrent.futures
    import traceback

    def _run():
        return asyncio.run(_do_call())

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(_run).result(timeout=60)
        texts = []
        for item in result.content:
            if hasattr(item, "text"):
                texts.append(item.text)
        combined = "\n".join(texts) if texts else str(result)
        try:
            return json.loads(combined)
        except (json.JSONDecodeError, TypeError):
            return {"result": combined}
    except Exception as e:
        tb = traceback.format_exc()
        logger.error(f"Proxy {service}/{tool_name} error:\n{tb}")
        # Try to extract sub-exceptions from ExceptionGroup
        detail = str(e)
        if hasattr(e, 'exceptions'):
            detail = "; ".join(str(sub) for sub in e.exceptions)
        return {"error": f"Proxy {service}/{tool_name}: {detail}"}


def _proxy_list_tools(service: str) -> list[dict]:
    """List tools available on an internal MCP sub-service."""
    services = _get_proxy_services()
    if service not in services:
        return []
    svc = services[service]
    transport_type = svc["transport"]
    url = svc["url"]
    headers = svc.get("headers", {})

    async def _do_list():
        if transport_type == "sse":
            from mcp.client.sse import sse_client
            from mcp import ClientSession
            async with sse_client(url, headers=headers) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    return result.tools
        else:
            from mcp.client.streamable_http import streamablehttp_client
            from mcp import ClientSession
            async with streamablehttp_client(url, headers=headers) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    return result.tools

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        try:
            tools = pool.submit(lambda: asyncio.run(_do_list())).result(timeout=30)
            return [{"name": t.name, "description": t.description,
                     "inputSchema": t.inputSchema if hasattr(t, "inputSchema") else {}} for t in tools]
        except Exception as e:
            return [{"error": str(e)}]


# ─── Configuration ──────────────────────────────────────────
MCP_PORT = int(os.environ.get("MCP_PORT", "8084"))
MCP_HOST = os.environ.get("MCP_HOST", "0.0.0.0")
CONNECTIONS_FILE = Path(os.environ.get("CONNECTIONS_FILE", "/data/connections.json"))
SESSIONS_DB = Path(os.environ.get("SESSIONS_DB", "/data/sessions.db"))
# Single-connection mode: hide disconnect, skip file loading, force alias "default"
SINGLE_CONNECTION = os.environ.get("SINGLE_CONNECTION", "").lower() in ("1", "true", "yes")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("odoo-rpc-mcp")


# ── One-shot OAuth authorization codes ──
# RFC 6749: codes MUST be single-use, short-lived, bound to a specific
# redirect_uri to mitigate code interception attacks. Plain `secret_token`
# as code (legacy behavior) leaked the long-lived bearer in browser
# history/referer/server logs.

import secrets as _secrets_mod
import threading as _threading_mod
import time as _time_mod

_OAUTH_CODE_TTL = int(os.environ.get("MCP_OAUTH_CODE_TTL", "60"))
_oauth_codes: dict[str, dict] = {}
_oauth_codes_lock = _threading_mod.Lock()


def _oauth_redirect_uri_allowed(redirect_uri: str) -> bool:
    """Validate `redirect_uri` against MCP_OAUTH_REDIRECT_URIS allowlist.

    Allowlist format (CSV):
      - Entries ending with `/` are treated as prefix matches:
        `https://app.example.com/` matches `https://app.example.com/cb`
      - Other entries are exact matches.

    Behaviour matrix:
      - allowlist empty + MCP_OAUTH_REDIRECT_URIS_STRICT=1 → reject all
      - allowlist empty + non-strict → accept (legacy/dev), warn once
      - allowlist set → accept iff entry matches; reject otherwise
    """
    raw = os.environ.get("MCP_OAUTH_REDIRECT_URIS", "").strip()
    strict = os.environ.get("MCP_OAUTH_REDIRECT_URIS_STRICT", "").lower() in ("1", "true")
    if not raw:
        if strict:
            logger.warning("[OAuth] strict mode but MCP_OAUTH_REDIRECT_URIS empty — rejecting %s", redirect_uri)
            return False
        if not getattr(_oauth_redirect_uri_allowed, "_warned", False):
            logger.warning(
                "[OAuth] MCP_OAUTH_REDIRECT_URIS not set — accepting any redirect_uri "
                "(this is OK for dev only; set the env var for production)"
            )
            _oauth_redirect_uri_allowed._warned = True  # type: ignore
        return True
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    for entry in entries:
        if entry.endswith("/"):
            if redirect_uri.startswith(entry):
                return True
        elif redirect_uri == entry:
            return True
    return False


def _oauth_pkce_required() -> bool:
    """PKCE S256 is mandatory on /oauth/authorize unless explicitly disabled.

    claude.ai always sends `code_challenge` + `code_challenge_method=S256`
    (verified live 2026-08-09), so enforcing this does not break the only
    real consumer — it only closes the code-interception path for anyone else.
    """
    return os.environ.get("MCP_OAUTH_REQUIRE_PKCE", "1") not in ("0", "false", "False")


def _oauth_client_credentials_allowed() -> bool:
    """The `client_credentials` grant is OFF by default (3.3.6).

    Combined with public dynamic registration it let ANY anonymous caller
    mint a valid Bearer (register -> token -> /mcp). Audit over 30 days of
    logs found zero legitimate uses: every real client authenticates via
    unified X-Odoo-* headers, the MCP secret token, or authorization_code.
    Set MCP_OAUTH_ALLOW_CLIENT_CREDENTIALS=1 to restore the old behaviour.
    """
    return os.environ.get("MCP_OAUTH_ALLOW_CLIENT_CREDENTIALS", "0") in ("1", "true", "True")


def _oauth_verify_pkce(challenge: str, method: str, verifier: str) -> bool:
    """Verify a PKCE code_verifier against the stored challenge (RFC 7636)."""
    if not challenge:
        return True  # nothing was bound at issuance
    if not verifier:
        return False
    import base64 as _b64
    import hashlib as _hl
    meth = (method or "S256").upper()
    if meth == "S256":
        digest = _hl.sha256(verifier.encode("ascii")).digest()
        computed = _b64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    elif meth == "PLAIN":
        computed = verifier
    else:
        return False
    return hmac.compare_digest(computed, challenge)


def _oauth_issue_code(redirect_uri: str, code_challenge: str = "",
                      code_challenge_method: str = "") -> str:
    """Mint a one-shot OAuth authorization code bound to redirect_uri (+PKCE)."""
    code = _secrets_mod.token_urlsafe(32)
    expires_at = _time_mod.time() + _OAUTH_CODE_TTL
    with _oauth_codes_lock:
        # Opportunistic cleanup of expired entries
        now = _time_mod.time()
        for k in list(_oauth_codes.keys()):
            if _oauth_codes[k]["expires_at"] < now:
                del _oauth_codes[k]
        _oauth_codes[code] = {
            "expires_at": expires_at,
            "redirect_uri": redirect_uri or "",
            "code_challenge": code_challenge or "",
            "code_challenge_method": (code_challenge_method or "S256").upper(),
        }
    return code


def _oauth_consume_code(code: str, redirect_uri: str | None,
                        code_verifier: str | None = None) -> bool:
    """Consume a one-shot OAuth code. Returns True iff valid & not expired.

    Enforces:
      - code exists in store
      - not expired
      - redirect_uri matches the one bound at issuance (when present)
      - PKCE code_verifier hashes to the bound challenge (when present)
    Always removes the code on lookup (atomic single-use).
    """
    with _oauth_codes_lock:
        entry = _oauth_codes.pop(code, None)
    if not entry:
        return False
    if entry["expires_at"] < _time_mod.time():
        return False
    bound = entry.get("redirect_uri", "")
    if bound and redirect_uri and not hmac.compare_digest(bound, redirect_uri):
        return False
    challenge = entry.get("code_challenge", "")
    if challenge and not _oauth_verify_pkce(
            challenge, entry.get("code_challenge_method", "S256"), code_verifier or ""):
        logger.warning("[OAuth] PKCE verification failed for a redeemed code")
        return False
    return True


# ── OAuth refresh tokens (3.3.9) ────────────────────────────────────────────
# Until 3.3.9 the 24h access token WAS the session: once it expired the client
# had to walk the whole authorize flow again — every day (mcp.ussmed.com: 401 +
# /oauth/register + /oauth/token on 11.09, 12.09, 13.09 and three times on
# 15.09). A pod restart did the same, because issued tokens only ever lived in
# memory. A refresh token closes both: single-use, rotated on every exchange,
# and only its sha256 reaches the disk, so a restart no longer logs anyone out
# while no usable credential is stored at rest.
_oauth_refresh: dict[str, float] = {}
_oauth_refresh_lock = _threading_mod.Lock()


def _oauth_refresh_ttl() -> int:
    """Refresh token lifetime in seconds (default 90 days)."""
    try:
        return max(60, int(os.environ.get("MCP_OAUTH_REFRESH_TTL", str(90 * 86400))))
    except (TypeError, ValueError):
        return 90 * 86400


def _oauth_refresh_store_path() -> str:
    """Where the hashes live; /data is the pod's only persistent mount."""
    return os.environ.get("MCP_OAUTH_REFRESH_STORE", "/data/oauth_refresh.json")


def _oauth_refresh_hash(token: str) -> str:
    """Only this ever touches the disk — the token itself stays with the client."""
    import hashlib as _hl
    return _hl.sha256((token or "").encode("utf-8")).hexdigest()


def _oauth_refresh_load() -> dict:
    """Persisted {sha256: expires_at}, expired entries dropped.

    A missing or unreadable file is not an error: the server then behaves as it
    did before 3.3.9 — refresh works until the process restarts.
    """
    now = _time_mod.time()
    try:
        with open(_oauth_refresh_store_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return {str(k): float(v) for k, v in data.items() if float(v) > now}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # corrupt file must not take the OAuth flow down
        logger.warning("[OAuth] refresh store unreadable (%s) — memory only", exc)
        return {}


def _oauth_refresh_save(store: dict) -> None:
    """Atomic 0600 write; a failure degrades to memory-only, never to an error."""
    path = _oauth_refresh_store_path()
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception as exc:
        logger.warning("[OAuth] refresh store not written (%s) — memory only", exc)


def _oauth_refresh_issue() -> str:
    """Mint a refresh token; memory and disk keep only its hash."""
    token = _secrets_mod.token_urlsafe(32)
    with _oauth_refresh_lock:
        now = _time_mod.time()
        store = _oauth_refresh_load()
        store.update({k: v for k, v in _oauth_refresh.items() if v > now})
        store[_oauth_refresh_hash(token)] = now + _oauth_refresh_ttl()
        _oauth_refresh.clear()
        _oauth_refresh.update(store)
        _oauth_refresh_save(store)
    return token


def _oauth_refresh_consume(token: str) -> bool:
    """Single-use redemption: True iff known and unexpired. Burns it either way."""
    if not token:
        return False
    digest = _oauth_refresh_hash(token)
    with _oauth_refresh_lock:
        now = _time_mod.time()
        store = _oauth_refresh_load()
        store.update({k: v for k, v in _oauth_refresh.items() if v > now})
        expires_at = store.pop(digest, None)
        _oauth_refresh.clear()
        _oauth_refresh.update(store)
        _oauth_refresh_save(store)
    return expires_at is not None and float(expires_at) >= now


_SECRET_CONN_KEYS = ("api_key", "password", "token", "secret", "api_token",
                     "client_secret", "private_key", "passphrase")


def _redact_connection_secrets(conn: Any) -> Any:
    """Return a deep copy of a connection dict with every secret masked.

    3.3.6: `who_am_i` used to return `active_details` verbatim — including
    the Odoo `api_key` and the nested `portainer.token` in cleartext. Any
    client (or transcript, or log) on that principal then held live
    credentials. Masking keeps the shape and the "is it set?" signal, which
    is all the diagnostic actually needs.
    """
    if isinstance(conn, dict):
        out = {}
        for k, v in conn.items():
            if isinstance(v, (dict, list)):
                out[k] = _redact_connection_secrets(v)
            elif v and k.lower() in _SECRET_CONN_KEYS:
                out[k] = "<set>"
            else:
                out[k] = v
        return out
    if isinstance(conn, list):
        return [_redact_connection_secrets(x) for x in conn]
    return conn


def _open_for_write_nofollow(path: str):
    """Open `path` for write, refusing to follow a symlink at the
    final component. Closes a TOCTOU window where an attacker swaps
    a regular file for a symlink between `_safe_save_path` validation
    and the actual `open(...)` call.

    Returns a binary file object; caller is responsible for closing.
    Raises OSError(ELOOP) if the final component is a symlink.
    """
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
        0o644,
    )
    return os.fdopen(fd, "wb")


def _safe_save_path(user_path: str) -> str:
    """Resolve and validate `user_path` for tool save operations.

    - rejects empty, `..` traversal, symlinks pointing outside the allowed root
    - confines writes to MCP_DOWNLOAD_ROOT (default /data/downloads)
    - if user_path is relative, joins under the root
    - if absolute, must start with the root after resolution

    Raises ValueError on rejection.
    """
    if not user_path or not user_path.strip():
        raise ValueError("save_path must be non-empty")
    root = Path(os.environ.get("MCP_DOWNLOAD_ROOT", "/data/downloads")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    candidate = Path(user_path)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ValueError(
            f"save_path escapes allowed root {root} (resolved to {resolved}). "
            f"Use a relative path or override MCP_DOWNLOAD_ROOT."
        )
    return str(resolved)


def _check_internal_services_auth():
    """Warn if Qdrant/Ollama are reachable but lack auth credentials.

    These services are on the backend Docker network by default, but if
    docker-compose publishes their ports (which our default does for
    cross-host Odoo support) they become exploitable without auth.

    Set MCP_INTERNAL_SERVICES_STRICT=1 to fail-fast in production.
    """
    from urllib.parse import urlparse as _urlparse

    def _hostname(url: str) -> str:
        """Extract hostname (case-insensitive). Returns '' on parse error."""
        try:
            return (_urlparse(url).hostname or "").lower()
        except Exception:
            return ""

    INTERNAL_HOSTS = {"qdrant", "ollama", "localhost", "127.0.0.1", "::1"}

    strict = os.environ.get("MCP_INTERNAL_SERVICES_STRICT", "").lower() in ("1", "true")
    qdrant_url = os.environ.get("QDRANT_URL", "http://qdrant:6333").rstrip("/")
    qdrant_key = os.environ.get("QDRANT_API_KEY", "").strip()
    qdrant_host = _hostname(qdrant_url)
    if qdrant_host in INTERNAL_HOSTS:
        # Internal-only — auth optional
        pass
    elif not qdrant_key:
        msg = (
            f"Qdrant URL {qdrant_url} (host={qdrant_host!r}) appears external "
            f"but QDRANT_API_KEY is empty. Set the key or move Qdrant to "
            f"backend-only network."
        )
        if strict:
            raise RuntimeError(f"MCP_INTERNAL_SERVICES_STRICT=1: {msg}")
        logger.warning(f"[SEC] {msg}")
    # Ollama: same logic, but Ollama upstream still has no built-in auth
    ollama_url = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
    ollama_host = _hostname(ollama_url)
    if ollama_host not in INTERNAL_HOSTS:
        msg = (
            f"Ollama URL {ollama_url} (host={ollama_host!r}) appears external. "
            f"Ollama has no native auth — confine to backend network or "
            f"front with reverse proxy + auth."
        )
        if strict:
            raise RuntimeError(f"MCP_INTERNAL_SERVICES_STRICT=1: {msg}")
        logger.warning(f"[SEC] {msg}")


def _check_secrets_perms():
    """Warn (or fail in strict mode) if secret files have permissions wider than 0600.

    MCP_CHMOD_BOOT_CHECK=strict → raise on group/world-readable secrets.
    Otherwise log warnings and continue.
    """
    secret_paths = [
        CONNECTIONS_FILE,
        SESSIONS_DB,
        Path("/data/proxy_services.json"),
        Path("/data/api_keys.jsonl"),
        Path("/data/admin_audit.log"),
    ]
    strict = os.environ.get("MCP_CHMOD_BOOT_CHECK", "").lower() == "strict"
    for path in secret_paths:
        try:
            if not path.exists():
                continue
            mode = path.stat().st_mode & 0o777
            if mode & 0o077:  # any group/world bits set
                msg = (
                    f"insecure perms on {path}: {oct(mode)} "
                    f"(group/world readable). Recommended: 0600. "
                    f"Run: chmod 600 {path}"
                )
                if strict:
                    raise RuntimeError(f"MCP_CHMOD_BOOT_CHECK=strict: {msg}")
                logger.warning(f"[SEC] {msg}")
        except OSError as e:
            logger.warning(f"[SEC] could not stat {path}: {e}")


# ─── Fiscal Position Reference Data (l10n_bg_tax_admin) ───
FP_MOVE_TYPES = [
    ["entry", "Journal Entry"],
    ["out_invoice", "Customer Invoice"],
    ["out_refund", "Customer Credit Note"],
    ["in_invoice", "Vendor Bill"],
    ["in_refund", "Vendor Credit Note"],
    ["out_receipt", "Sales Receipt"],
    ["in_receipt", "Purchase Receipt"],
]

FP_BG_MOVE_TYPES = [
    ["standard", "Standard"],
    ["customs", "Customs"],
    ["invoice_customs", "Invoice include in customs"],
    ["private", "Private"],
    ["protocol", "Protocol"],
]

FP_DOC_TYPES = [
    ["01", "Invoice"],
    ["02", "Debit note"],
    ["03", "Credit note"],
    ["04", "Storeable goods sent to EU"],
    ["05", "Storeable goods receive from EU"],
    ["07", "Customs declarations"],
    ["09", "Protocols or other"],
    ["11", "Invoice - cash reporting"],
    ["12", "Debit notice - cash reporting"],
    ["13", "Credit notice - cash statement"],
    ["50", "Protocols fuel supplies"],
    ["81", "Sales report - tickets"],
    ["82", "Special tax order"],
    ["83", "Sales of bread"],
    ["84", "Sales of flour"],
    ["23", "Credit note art. 126b"],
    ["29", "Protocol under Art. 126b"],
    ["91", "Protocol under Art. 151c"],
    ["92", "Protocol under Art. 151g"],
    ["93", "Protocol under Art. 151c"],
    ["94", "Protocol under Art. 151c, para. 7"],
    ["95", "Protocol for free provision of foodstuffs"],
]

FP_TYPE_VAT = [
    ["standard", "Accounting document"],
    ["117_protocol_82_2", "(SER) Art. 117, para. 1, item 1 — Art. 82, para. 2, item 3"],
    ["117_protocol_84", "(ICD) Art. 117, para. 1, item 1 — Art. 84"],
    ["117_protocol_6_4", "(DON) Art. 117 — Art. 6, para. 4"],
    ["117_protocol_6_3", "(PRIV) Art. 117 — Art. 6, para. 3"],
    ["117_protocol_15", "(TRI) Art. 117 — Art. 15"],
    ["117_protocol_82_2_2", "(TER) Art. 117 — Art. 82, para. 2, item 2"],
    ["119_report", "Art. 119 - Report for sales"],
    ["in_customs", "Import Customs declaration"],
    ["out_customs", "Export Customs declaration"],
]

FP_ACTION_FIELDS = [
    "id", "position_id", "move_type", "l10n_bg_move_type",
    "l10n_bg_type_vat", "l10n_bg_document_type", "l10n_bg_narration",
    "dest_move_type", "position_dest_id", "account_id",
    "partner_id", "factor_percent",
]


# ─── Odoo RPC Client ───────────────────────────────────────
class OdooConnection:
    """Manages a single Odoo RPC connection."""

    def __init__(
        self,
        alias: str,
        url: str,
        db: str,
        username: str,
        password: str = "",
        api_key: str = "",
        protocol: str = "xmlrpc",
        verify_ssl: bool = True,
    ):
        self.alias = alias
        self.url = url.rstrip("/")
        self.db = db
        self.username = username
        self.password = password
        self.api_key = api_key
        self.protocol = protocol  # xmlrpc or jsonrpc
        self.verify_ssl = verify_ssl
        self._uid: int | None = None
        self._auth_token: str = ""  # password or api_key
        self._ssl_ctx_cache: "ssl.SSLContext | None" = None
        self._fallback_logged: bool = False

    @property
    def auth_token(self) -> str:
        return self.api_key or self.password

    @property
    def effective_protocol(self) -> str:
        """Protocol actually used for data ops (search_read/execute_kw/...).

        Odoo 17+ often rejects api_key auth on the /jsonrpc endpoint with
        HTTP 403 while /xmlrpc/2/object accepts it. When only api_key is
        configured (no password), transparently downgrade to xmlrpc for
        data operations. authenticate() still uses /xmlrpc/2/common which
        is public and works for both.
        """
        if self.protocol == "jsonrpc" and self.api_key and not self.password:
            return "xmlrpc"
        return self.protocol

    def _log_fallback_once(self) -> None:
        if self._fallback_logged:
            return
        if self.protocol == "jsonrpc" and self.effective_protocol == "xmlrpc":
            logger.warning(
                f"[{self.alias}] jsonrpc+api_key → falling back to "
                "xmlrpc for data ops (Odoo 17+ /jsonrpc rejects api_key)"
            )
            self._fallback_logged = True

    # ── SSL / self-signed handling ──────────────────────────────
    #
    # When a client runs its own Odoo behind a self-signed cert, default
    # Python CA verification rejects it. Rather than globally disabling
    # verification (MITM vulnerable), we use trust-on-first-use (TOFU):
    #   • first connect with verify_ssl=False → fetch the peer cert,
    #     persist to /data/ssl_certs/<alias>.pem
    #   • subsequent connects build an SSL context that trusts ONLY that
    #     specific cert — so if the peer cert changes we fail closed
    # This matches the MCP filestore pattern the user asked for.

    def _ssl_certs_dir(self) -> Path:
        d = Path(os.environ.get("MCP_SSL_CERTS_DIR", "/data/ssl_certs"))
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _cached_cert_path(self) -> Path:
        safe = _sanitize_name(self.alias)
        return self._ssl_certs_dir() / f"{safe}.pem"

    def _fetch_and_cache_cert(self) -> Path:
        """Download peer certificate chain and persist it for future use."""
        from urllib.parse import urlparse
        parsed = urlparse(self.url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host or parsed.scheme != "https":
            raise ValueError(
                f"Cannot fetch cert for non-HTTPS URL: {self.url}"
            )
        # ssl.get_server_certificate does the TLS handshake and returns the
        # peer's cert PEM. We wrap it in a permissive context because the
        # whole point of fetching is that we don't yet trust anyone.
        import ssl as _ssl
        pem = _ssl.get_server_certificate((host, port))
        path = self._cached_cert_path()
        path.write_text(pem)
        logger.info(
            f"[{self.alias}] Cached self-signed cert from {host}:{port} → {path}"
        )
        return path

    def _get_ssl_context(self):
        """Return an SSL context appropriate for this connection."""
        import ssl as _ssl
        if self._ssl_ctx_cache is not None:
            return self._ssl_ctx_cache
        if self.verify_ssl:
            ctx = _ssl.create_default_context()
        else:
            path = self._cached_cert_path()
            if not path.exists():
                try:
                    self._fetch_and_cache_cert()
                except Exception as e:
                    logger.warning(
                        f"[{self.alias}] Cert fetch failed, falling back to "
                        f"no-verify: {e}"
                    )
                    ctx = _ssl.create_default_context()
                    ctx.check_hostname = False
                    ctx.verify_mode = _ssl.CERT_NONE
                    self._ssl_ctx_cache = ctx
                    return ctx
            # Build context that trusts ONLY the cached cert (pinning).
            ctx = _ssl.create_default_context(cafile=str(path))
            # Self-signed certs frequently use IPs / internal names whose
            # SAN doesn't match; disable hostname check but keep cert chain
            # validation against our pinned cert.
            ctx.check_hostname = False
        self._ssl_ctx_cache = ctx
        return ctx

    def authenticate(self) -> int:
        """Authenticate via XML-RPC and return uid."""
        if self._uid is not None:
            return self._uid

        if self.api_key:
            # API key auth: still need to resolve uid via authenticate
            # In Odoo 14+, api_key works as password in XML-RPC
            self._auth_token = self.api_key
        else:
            self._auth_token = self.password

        try:
            transport = _UASafeTransport(context=self._get_ssl_context()) \
                if self.url.startswith("https") else _UATransport()
            common = xmlrpc.client.ServerProxy(
                f"{self.url}/xmlrpc/2/common",
                allow_none=True,
                transport=transport,
            )
            self._uid = common.authenticate(
                self.db, self.username, self._auth_token, {}
            )
            if not self._uid:
                raise Exception(
                    f"Authentication failed for {self.username}@{self.url}/{self.db}"
                )
            logger.info(f"[{self.alias}] Authenticated as uid={self._uid}")
            return self._uid
        except Exception as e:
            self._uid = None
            raise Exception(f"[{self.alias}] Auth error: {e}")

    def execute_kw(
        self,
        model: str,
        method: str,
        args: list | None = None,
        kwargs: dict | None = None,
    ) -> Any:
        """Execute any Odoo model method via XML-RPC."""
        uid = self.authenticate()
        if args is None:
            args = []
        if kwargs is None:
            kwargs = {}

        self._log_fallback_once()
        try:
            if self.effective_protocol == "jsonrpc":
                return self._jsonrpc_call(model, method, args, kwargs)
            else:
                transport = _UASafeTransport(context=self._get_ssl_context()) \
                    if self.url.startswith("https") else _UATransport()
                obj = xmlrpc.client.ServerProxy(
                    f"{self.url}/xmlrpc/2/object",
                    allow_none=True,
                    transport=transport,
                )
                return obj.execute_kw(
                    self.db, uid, self.auth_token, model, method, args, kwargs
                )
        except xmlrpc.client.Fault as e:
            raise Exception(f"Odoo RPC fault: {e.faultString}")

    def _jsonrpc_call(
        self, model: str, method: str, args: list, kwargs: dict
    ) -> Any:
        """Execute via JSON-RPC (synchronous, uses requests-like approach)."""
        import urllib.request

        uid = self.authenticate()
        payload = json.dumps({
            "jsonrpc": "2.0",
            "method": "call",
            "id": 1,
            "params": {
                "service": "object",
                "method": "execute_kw",
                "args": [self.db, uid, self.auth_token, model, method, args, kwargs],
            },
        }).encode()

        req = urllib.request.Request(
            f"{self.url}/jsonrpc",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        ctx = self._get_ssl_context() if self.url.startswith("https") else None
        with urllib.request.urlopen(req, timeout=120, context=ctx) as resp:
            result = json.loads(resp.read())

        if "error" in result:
            err = result["error"]
            raise Exception(f"JSON-RPC error: {err.get('message', err)}")
        return result.get("result")

    def to_dict(self) -> dict:
        return {
            "alias": self.alias,
            "url": self.url,
            "db": self.db,
            "username": self.username,
            "protocol": self.protocol,
            "effective_protocol": self.effective_protocol,
            "verify_ssl": self.verify_ssl,
            "pinned_cert": (
                str(self._cached_cert_path())
                if not self.verify_ssl and self._cached_cert_path().exists()
                else ""
            ),
            "has_api_key": bool(self.api_key),
            "has_password": bool(self.password),
        }


# ─── Connection Manager ────────────────────────────────────
class SessionManager:
    """
    Tracks active Claude terminal sessions.

    Each Claude terminal window registers itself on startup with its
    opened Odoo context (model, res_id, view_type).  When MCP tools
    modify data, the session registry is used to notify the correct
    user/window via bus notifications so the UI can refresh live.

    Stored in SQLite so multiple concurrent Claude windows can each
    have their own entry.
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    connection_alias TEXT,
                    odoo_url TEXT,
                    odoo_db TEXT,
                    odoo_username TEXT,
                    model TEXT,
                    res_id INTEGER DEFAULT 0,
                    view_type TEXT,
                    terminal_url TEXT,
                    created_at TEXT,
                    last_activity TEXT
                )
                """
            )
            conn.commit()

    def register(
        self,
        connection_alias: str = "default",
        odoo_url: str = "",
        odoo_db: str = "",
        odoo_username: str = "",
        model: str = "",
        res_id: int = 0,
        view_type: str = "",
        terminal_url: str = "",
    ) -> str:
        session_id = str(uuid.uuid4())
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO sessions
                (session_id, connection_alias, odoo_url, odoo_db, odoo_username,
                 model, res_id, view_type, terminal_url, created_at, last_activity)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id, connection_alias, odoo_url, odoo_db, odoo_username,
                    model, int(res_id or 0), view_type, terminal_url, now, now,
                ),
            )
            conn.commit()
        logger.info(
            f"Session registered: {session_id} — {odoo_url} {model}({res_id})"
        )
        return session_id

    def update_context(self, session_id: str, model: str = None, res_id: int = None, view_type: str = None):
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT model, res_id, view_type FROM sessions WHERE session_id = ?", (session_id,))
            row = cur.fetchone()
            if not row:
                return False
            new_model = model if model is not None else row[0]
            new_res_id = int(res_id) if res_id is not None else row[1]
            new_view_type = view_type if view_type is not None else row[2]
            conn.execute(
                "UPDATE sessions SET model = ?, res_id = ?, view_type = ?, last_activity = ? WHERE session_id = ?",
                (new_model, new_res_id, new_view_type, now, session_id),
            )
            conn.commit()
        return True

    def touch(self, session_id: str):
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE sessions SET last_activity = ? WHERE session_id = ?",
                (now, session_id),
            )
            conn.commit()

    def get(self, session_id: str) -> dict | None:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def find_by_connection(self, connection_alias: str) -> list[dict]:
        """Return all sessions using a given connection alias, most recent first."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM sessions WHERE connection_alias = ? ORDER BY last_activity DESC",
                (connection_alias,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_all(self) -> list[dict]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY last_activity DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete(self, session_id: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM sessions WHERE session_id = ?", (session_id,)
            )
            conn.commit()
        return cur.rowcount > 0

    def cleanup_stale(self, max_age_hours: int = 24) -> int:
        """Remove sessions with no activity for max_age_hours."""
        cutoff = datetime.now().timestamp() - (max_age_hours * 3600)
        cutoff_iso = datetime.fromtimestamp(cutoff).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM sessions WHERE last_activity < ?", (cutoff_iso,)
            )
            conn.commit()
        return cur.rowcount


class ConnectionManager:
    """Manages multiple Odoo connections."""

    def __init__(self, data_file: Path):
        self.data_file = data_file
        self.connections: dict[str, OdooConnection] = {}
        self._load()

    def _load(self):
        """Load connections from file and environment."""
        # From environment (single connection shortcut)
        url = os.environ.get("ODOO_URL", "")
        if url:
            self.connections["default"] = OdooConnection(
                alias="default",
                url=url,
                db=os.environ.get("ODOO_DB", ""),
                username=os.environ.get("ODOO_USERNAME", os.environ.get("ODOO_USER", "")),
                password=os.environ.get("ODOO_PASSWORD", ""),
                api_key=os.environ.get("ODOO_API_KEY", ""),
                protocol=os.environ.get("ODOO_PROTOCOL", "xmlrpc"),
            )

        # From connections file (single-connection: only load "default")
        if self.data_file.exists():
            try:
                data = json.loads(self.data_file.read_text())
                for item in data if isinstance(data, list) else data.get("connections", []):
                    if SINGLE_CONNECTION and item.get("alias") != "default":
                        continue
                    conn = OdooConnection(
                        alias=item["alias"],
                        url=item["url"],
                        db=item["db"],
                        username=item["username"],
                        password=item.get("password", ""),
                        api_key=item.get("api_key", ""),
                        protocol=item.get("protocol", "xmlrpc"),
                        verify_ssl=bool(item.get("verify_ssl", True)),
                    )
                    self.connections[conn.alias] = conn
            except Exception as e:
                logger.warning(f"Failed to load connections: {e}")

    def _save(self):
        """Persist connections (without secrets in plaintext — only metadata)."""
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        data = []
        for conn in self.connections.values():
            item = {
                "alias": conn.alias,
                "url": conn.url,
                "db": conn.db,
                "username": conn.username,
                "protocol": conn.protocol,
                "verify_ssl": conn.verify_ssl,
            }
            # Store credentials (user accepts risk for local Docker)
            if conn.password:
                item["password"] = conn.password
            if conn.api_key:
                item["api_key"] = conn.api_key
            data.append(item)
        self.data_file.write_text(json.dumps(data, indent=2))

    def add(self, **kwargs) -> OdooConnection:
        conn = OdooConnection(**kwargs)
        self.connections[conn.alias] = conn
        self._save()
        return conn

    def remove(self, alias: str) -> bool:
        if alias in self.connections:
            del self.connections[alias]
            self._save()
            return True
        return False

    def get(self, alias: str = "default") -> OdooConnection:
        # Strict: explicit alias miss is always an error (no silent
        # single-connection fallback — that masked cross-session bleed).
        if alias not in self.connections:
            raise Exception(
                f"Connection '{alias}' not found. "
                f"Available: {list(self.connections.keys())}"
            )
        return self.connections[alias]

    def list_all(self) -> list[dict]:
        return [c.to_dict() for c in self.connections.values()]


# ─── MCP Server ─────────────────────────────────────────────
manager: ConnectionManager | None = None
session_mgr: SessionManager | None = None
google_registry: GoogleRegistry | None = None
telegram_registry: TelegramRegistry | None = None
mcp_server = Server("odoo-rpc-mcp")


def _mgr() -> ConnectionManager:
    if manager is None:
        raise Exception("Connection manager not initialized")
    return manager


def _notify_live_refresh(conn: OdooConnection, kind: str, model: str, res_ids: list, values: dict = None) -> None:
    """
    Send a live-refresh bus notification to Odoo so the user's open
    form/list view reflects Claude's changes immediately.

    kind: "field" (field-level refresh in form) or "list" (new row in list)
    """
    if session_mgr is None:
        return
    sessions = session_mgr.find_by_connection(conn.alias)
    if not sessions:
        return
    payload = {
        "kind": kind,
        "model": model,
        "res_ids": res_ids if isinstance(res_ids, list) else [res_ids],
        "values": values or {},
        "sessions": [
            {
                "session_id": s["session_id"],
                "model": s["model"],
                "res_id": s["res_id"],
                "view_type": s["view_type"],
            }
            for s in sessions
        ],
    }
    try:
        method = (
            "notify_claude_refresh_field"
            if kind == "field"
            else "notify_claude_refresh_list"
        )
        conn.execute_kw("res.users", method, [payload])
    except Exception as e:
        logger.warning(f"Live refresh notify failed ({kind}): {e}")


def _md_to_html(text: str) -> str:
    """Convert Markdown text to Odoo-safe HTML."""
    try:
        import markdown as _md
        return _md.markdown(
            text,
            extensions=["tables", "fenced_code", "nl2br", "sane_lists"],
        )
    except ImportError:
        import html as _html
        escaped = _html.escape(text)
        paragraphs = escaped.split("\n\n")
        return "".join(
            f'<p>{p.replace(chr(10), "<br/>")}</p>' for p in paragraphs
        )


def _rehydrate_session_conn(sc: "SessionContext", desc: dict) -> "OdooConnection | None":
    """Rebuild a live OdooConnection from the session-store descriptor.

    Descriptors carry NO secrets. 'user_profile' descriptors re-read the
    credentials from the principal's connections.json; 'inline' descriptors
    cannot be rehydrated (secrets were never persisted) — caller must
    odoo_connect again.
    """
    src = desc.get("source")
    if src == "user_profile":
        user, alias = desc.get("user"), desc.get("alias")
        if not user or not alias:
            return None
        c = _load_user_connections(user).get(alias)
        if not c:
            return None
        conn = OdooConnection(
            alias="default",
            url=c["url"], db=c["db"], username=c["user"],
            api_key=c.get("api_key", ""), password=c.get("password", ""),
            protocol=c.get("protocol", "xmlrpc"),
        )
        conn.authenticate()
        return conn
    return None  # inline / unknown → re-connect explicitly


def _conn(args: dict) -> OdooConnection:
    """Resolve the connection for a tool call (strict session model).

    Resolution order — NO silent fallback:
      1. Explicit non-default named alias in ``args["connection"]`` →
         honored from the global catalogue (``manager``).
      2. SINGLE_CONNECTION=1 deployments → global "default" (explicit
         single-tenant opt-in, documented).
      3. This session's active connection: live object from SessionRuntime,
         else rehydrated from the session-store descriptor.
      4. Refusal: MCP_NO_CONNECTION (fail-closed).
    """
    alias = args.get("connection", "default")
    if alias and alias != "default":
        return _mgr().get(alias)
    if SINGLE_CONNECTION:
        return _mgr().get("default")
    sc = _sctx()
    conn = session_runtime.get_conn(sc.session_key)
    if conn is not None:
        return conn
    desc = session_store_inst.get_state(sc.session_key, "connection", "active")
    if desc:
        try:
            conn = _rehydrate_session_conn(sc, desc)
        except Exception as e:
            logger.warning(f"[SESSION] conn rehydrate failed for {sc.session_key}: {e}")
            conn = None
        if conn is not None:
            session_runtime.set_conn(sc.session_key, conn)
            return conn
        # Stale/unrehydratable descriptor → drop it, then refuse below.
        session_store_inst.delete_state(sc.session_key, "connection", "active")
    raise _sm_error("MCP_NO_CONNECTION")


# ── TZ + backup helpers (used by stock_initial_* tools) ──

BACKUP_ROOT = Path(os.environ.get("MCP_BACKUP_DIR", "/backups"))


def _resolve_tz(tz_name: str):
    """Validate a timezone name and return a ZoneInfo. Raises ValueError on bad input.
    Caller always passes explicit tz (user's tz) — never default to UTC silently."""
    if not tz_name or not isinstance(tz_name, str):
        raise ValueError("tz is required. Pass the caller's timezone (e.g. 'Europe/Sofia').")
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        raise ValueError(f"Unknown timezone '{tz_name}'. Use IANA names like 'Europe/Sofia', 'UTC'.")


def _local_eod_to_utc(date_str: str, tz: Any) -> datetime:
    """Convert YYYY-MM-DD + 23:59:59 in user tz → UTC datetime.
    Used for stock initial balance end-of-day timestamps."""
    try:
        y, m, d = (int(x) for x in date_str.split("-"))
    except Exception:
        raise ValueError(f"Invalid date '{date_str}'. Use YYYY-MM-DD.")
    local_dt = datetime(y, m, d, 23, 59, 59, tzinfo=tz)
    return local_dt.astimezone(timezone.utc)


def _backup_write(operation: str, connection_alias: str, payload: dict) -> dict:
    """Persist a backup JSON snapshot to the shared backup volume.
    Path: /backups/<YYYY-MM-DD>/<operation>_<HHMMSSfff>_<conn>.json
    Returns {path, size_bytes} (or {error} if the volume is not mounted)."""
    now = datetime.now(timezone.utc)
    date_dir = BACKUP_ROOT / now.strftime("%Y-%m-%d")
    fname = f"{operation}_{now.strftime('%H%M%S%f')}_{connection_alias}.json"
    fpath = date_dir / fname
    enriched = {
        "backup_date_utc": now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "operation": operation,
        "connection": connection_alias,
        **payload,
    }
    try:
        date_dir.mkdir(parents=True, exist_ok=True)
        text = json.dumps(enriched, ensure_ascii=False, indent=2, default=str)
        fpath.write_text(text, encoding="utf-8")
        try:
            import metrics
            metrics.observe_backup_write(operation, connection_alias)
        except Exception:
            pass
        return {"path": str(fpath), "size_bytes": len(text.encode("utf-8"))}
    except Exception as exc:
        return {"error": f"Backup write failed at {fpath}: {exc}",
                "hint": "Is the 'mcp-backups' volume mounted rw at /backups?"}


def _odoo_major_version(conn: OdooConnection) -> int:
    """Return Odoo major version as int (18, 19, 17, 16, ...). Defaults to 0 on error."""
    try:
        import xmlrpc.client as _xc
        ctx = conn._get_ssl_context() if hasattr(conn, "_get_ssl_context") else None
        url = f"{conn.url.rstrip('/')}/xmlrpc/2/common"
        proxy = _xc.ServerProxy(url, context=ctx, allow_none=True) if ctx else _xc.ServerProxy(url, allow_none=True)
        info = proxy.version() or {}
        v = info.get("server_version", "0")
        major = str(v).split(".")[0]
        return int(major) if major.isdigit() else 0
    except Exception:
        return 0


def _field_translate_kind(field_def: dict, field_name: str = "") -> str:
    """Inspect fields_get result for one field and classify its translate attribute.
    Returns: 'simple' | 'html' | 'xml' | 'callable' | 'none'.

    Note: XML-RPC serialisation turns callable translate values (html_translate,
    xml_translate) into plain True — we can't distinguish them by the attribute
    alone. Fall back to field type + name heuristic:
      - type 'html' → 'html'
      - type 'text' on ir.ui.view.arch_db or similar → 'xml'
      - otherwise → 'simple'
    """
    t = field_def.get("translate")
    if t in (False, None, 0):
        return "none"
    # Try string-based detection first (works on local calls, not XML-RPC)
    s = str(t).lower()
    if "html_translate" in s:
        return "html"
    if "xml_translate" in s:
        return "xml"
    # XML-RPC serialised to True — infer from field type + name
    ftype = (field_def.get("type") or "").lower()
    if ftype == "html":
        return "html"
    if ftype == "text" and field_name in ("arch", "arch_db", "arch_fs", "arch_base", "arch_prev"):
        return "xml"
    if t is True:
        return "simple"
    return "callable"


def _field_info(conn: OdooConnection, model: str, field_name: str) -> dict:
    """fields_get a single field with translate attribute. Raises ValueError if missing."""
    attrs = ["string", "type", "translate", "help", "readonly", "store", "related"]
    fields = conn.execute_kw(model, "fields_get", [[field_name]], {"attributes": attrs})
    if field_name not in fields:
        raise ValueError(f"Field '{field_name}' does not exist on model '{model}'")
    return fields[field_name]


# ─── Web Session Manager ─────────────────────────────────

import requests as http_requests


class OdooWebSession:
    """Persistent Odoo web session with cookie-based authentication."""

    def __init__(self, url: str, db: str, login: str, password: str):
        self.url = url.rstrip("/")
        self.db = db
        self.login = login
        self.password = password
        self.session = http_requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        self.uid = None
        self.session_info = None
        self._rpc_id = 0

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def authenticate(self) -> dict:
        """Login via /web/session/authenticate, stores session_id cookie."""
        resp = self.session.post(
            f"{self.url}/web/session/authenticate",
            json={
                "jsonrpc": "2.0", "method": "call",
                "params": {"db": self.db, "login": self.login, "password": self.password},
                "id": self._next_id(),
            },
            verify=False, timeout=30,
        )
        data = resp.json()
        if "error" in data:
            raise RuntimeError(data["error"].get("message", str(data["error"])))
        result = data.get("result", {})
        self.uid = result.get("uid")
        if not self.uid:
            raise RuntimeError("Authentication failed: no uid returned")
        self.session_info = result
        return result

    @property
    def authenticated(self) -> bool:
        return self.uid is not None

    @property
    def session_id(self) -> str:
        return self.session.cookies.get("session_id", "")

    def _jsonrpc(self, url: str, params: dict, timeout: int = 60) -> Any:
        """Execute JSON-RPC call with session cookie."""
        if not self.authenticated:
            self.authenticate()
        resp = self.session.post(
            f"{self.url}{url}",
            json={
                "jsonrpc": "2.0", "method": "call",
                "params": params,
                "id": self._next_id(),
            },
            verify=False, timeout=timeout,
        )
        data = resp.json()
        if "error" in data:
            err = data["error"]
            code = err.get("code", 0)
            if code == 100:  # Session expired
                self.authenticate()
                return self._jsonrpc(url, params, timeout)
            raise RuntimeError(err.get("data", {}).get("message", err.get("message", str(err))))
        return data.get("result")

    def call_kw(self, model: str, method: str, args: list = None, kwargs: dict = None) -> Any:
        """Call model method via /web/dataset/call_kw."""
        return self._jsonrpc("/web/dataset/call_kw", {
            "model": model, "method": method,
            "args": args or [], "kwargs": kwargs or {},
        })

    def web_read(self, model: str, domain: list, fields: list,
                 limit: int = 80, offset: int = 0, order: str = "") -> Any:
        """Search+read via /web/dataset/call_kw (frontend format)."""
        return self._jsonrpc("/web/dataset/call_kw", {
            "model": model, "method": "web_search_read",
            "args": [],
            "kwargs": {
                "domain": domain, "fields": fields,
                "limit": limit, "offset": offset, "order": order,
            },
        })

    def export_data(self, model: str, domain: list, fields: list,
                    import_compat: bool = False) -> Any:
        """Export data via /web/export/csv."""
        # First get record IDs
        ids = self.call_kw(model, "search", [domain])
        return self.call_kw(model, "export_data", [ids, fields], {
            "import_compat": import_compat,
        })

    def get_report_pdf(self, report_name: str, ids: list) -> bytes:
        """Download PDF report via /report/pdf."""
        if not self.authenticated:
            self.authenticate()
        ids_str = ",".join(str(i) for i in ids)
        resp = self.session.get(
            f"{self.url}/report/pdf/{report_name}/{ids_str}",
            verify=False, timeout=120,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Report download failed: HTTP {resp.status_code}")
        return resp.content

    def get_binary(self, model: str, record_id: int, field: str = "datas") -> bytes:
        """Download binary field via /web/content."""
        if not self.authenticated:
            self.authenticate()
        resp = self.session.get(
            f"{self.url}/web/content/{model}/{record_id}/{field}",
            verify=False, timeout=120,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Binary download failed: HTTP {resp.status_code}")
        return resp.content

    def raw_request(self, path: str, method: str = "GET",
                    data: dict = None, params: dict = None) -> dict:
        """Raw HTTP request to any controller URL."""
        if not self.authenticated:
            self.authenticate()
        url = f"{self.url}{path}"
        if method.upper() == "GET":
            resp = self.session.get(url, params=params, verify=False, timeout=60)
        else:
            resp = self.session.post(
                url, json=data or params, verify=False, timeout=60,
            )
        content_type = resp.headers.get("Content-Type", "")
        if "application/json" in content_type:
            return {"status": resp.status_code, "json": resp.json()}
        return {
            "status": resp.status_code,
            "content_type": content_type,
            "body": resp.text[:5000],
            "size": len(resp.content),
        }

    def destroy(self):
        """Logout via /web/session/destroy."""
        try:
            self._jsonrpc("/web/session/destroy", {})
        except Exception:
            pass
        self.uid = None
        self.session_info = None

    def to_dict(self) -> dict:
        return {
            "url": self.url, "db": self.db, "login": self.login,
            "uid": self.uid, "authenticated": self.authenticated,
            "session_id": self.session_id[:12] + "..." if self.session_id else None,
        }


def _get_web_session(args: dict) -> OdooWebSession:
    """Get this session's web session for a connection alias (strict model).

    Live object from SessionRuntime; on miss, rehydrate from the session-store
    cookie descriptor (survives in-process evictions). No global fallback.
    """
    alias = args.get("connection", "default")
    sc = _sctx()
    ws = session_runtime.get_web(sc.session_key, alias)
    if ws is not None and ws.authenticated:
        return ws
    desc = session_store_inst.get_state(sc.session_key, "web", alias)
    if desc and desc.get("session_cookie"):
        ws = OdooWebSession(desc["url"], desc["db"], desc.get("login", ""), "")
        ws.session.cookies.set("session_id", desc["session_cookie"])
        ws.uid = desc.get("uid")
        session_runtime.set_web(sc.session_key, alias, ws)
        return ws
    raise RuntimeError(f"No active web session for '{alias}'. Call odoo_web_login first.")


# ─── Per-user storage ──────────────────────────────────────
# Strict session model: all per-session state (identity, active connection,
# telegram phone, web cookies) lives in the SQLite session store + the
# SessionRuntime live-object cache. No in-memory fallback dicts.


def _tg_session_phone() -> str:
    """Return the Telegram phone bound to THIS session (strict, fail-closed).

    Publisher isolation: if the principal runs an eager-init publisher, an
    unbound session AUTO-ADOPTS the publisher's phone — so interactive
    send/read reuse the publisher's already-authorized client (same registry
    key) without any re-auth. Combined with the re-auth block in telegram_auth,
    a tenant Claude can use Telegram but can NEVER break the persistent listener.
    """
    sc = _sctx()
    st = session_store_inst.get_state(sc.session_key, "telegram", "phone")
    phone = (st or {}).get("phone", "")
    if phone:
        return phone
    pub = _eager_tg_phones.get(sc.principal) if sc.principal else None
    if pub:
        return pub
    raise _sm_error("MCP_NO_TELEGRAM_PHONE")


def _tg() -> "TelegramServiceManager":
    """Resolve the Telegram client for the current principal + bound phone.

    Strict session model: requires BOTH a bound principal (identity) and a
    phone bound to this session via telegram_auth. Registry key is
    '<principal>:<phone_tag>' — several humans sharing one principal/Odoo
    key still get fully separate persistent Telegram sessions. No global
    fallback; config_file is ALWAYS per-principal.
    """
    reg = telegram_registry
    if reg is None:
        raise Exception("Telegram service not initialized")
    user = _require_principal()
    phone = _tg_session_phone()
    tag = _sanitize_name(phone)
    base = _user_dir(user, create=True)
    return reg.for_user(
        f"{user}:{tag}",
        session_path=os.path.join(base, f"telegram_{tag}"),
        config_file=os.path.join(base, "telegram_config.json"),
    )


def _tg_subs_file(principal: str | None) -> str:
    """Resolve the per-principal subscription allow-list file.

    principal=None → the session's bound principal (strict, no global file).
    An explicit principal arg is the admin path (assigning to OTHERS).
    """
    user = principal or _require_principal()
    return os.path.join(_user_dir(user, create=True), "telegram_subscriptions.json")


def _google() -> "GoogleServiceManager":
    """Resolve the Google manager for the current principal (strict model).

    OAuth token lives under the principal's data dir; the shared OAuth
    client credentials file identifies the application, not the user.
    """
    if google_registry is None:
        raise Exception("Google service not initialized")
    principal = _require_principal()
    token_file = os.path.join(_user_dir(principal, create=True), "google_token.json")
    return google_registry.for_user(principal, token_file=token_file)

import contextvars

DATA_DIR = os.environ.get("DATA_DIR", "/data")
REPOS_DIR = os.environ.get("REPOS_DIR", "/repos")


def _parse_fs_module(mod_path: str, manifest_path: str, source: str,
                     repo: str, instance: str) -> dict:
    """Parse a module from filesystem for odoo_module_info."""
    import ast as _ast
    info = {
        "source": source,
        "repo": repo,
        "instance": instance,
        "path": mod_path,
    }
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = _ast.literal_eval(f.read())
        info["version"] = data.get("version", "")
        info["license"] = data.get("license", "")
        info["summary"] = data.get("summary", data.get("description", ""))[:200]
        info["depends"] = data.get("depends", [])
        info["auto_install"] = data.get("auto_install", False)
        info["installable"] = data.get("installable", True)
        info["category"] = data.get("category", "")
        info["author"] = data.get("author", "")
        info["application"] = data.get("application", False)
        info["countries"] = data.get("countries", [])
        ext = data.get("external_dependencies", {})
        if ext:
            info["external_dependencies"] = ext
    except Exception as e:
        info["parse_error"] = str(e)
    return info


_CYR_TO_LAT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sht", "ъ": "a",
    "ь": "", "ю": "yu", "я": "ya", "є": "ye", "і": "i", "ї": "yi",
    "ґ": "g", "ё": "yo", "э": "e", "ы": "y",
})


def _sanitize_name(name: str) -> str:
    """Transliterate to ASCII and sanitize for use as a single directory name."""
    # Cyrillic transliteration first, then NFKD for accented Latin
    text = name.lower().translate(_CYR_TO_LAT)
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_name = nfkd.encode("ascii", "ignore").decode("ascii")
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in ascii_name)
    while "__" in safe:
        safe = safe.replace("__", "_")
    safe = safe.strip("_")
    # SECURITY: never let a name resolve to a path-traversal component. A bare
    # "." / ".." (the only traversal a single component can express, since "/"
    # is already mapped to "_") would point _user_dir at /data root.
    if safe in ("", ".", "..") or set(safe) == {"."}:
        return "user"
    return safe


# ─── AI Invoice — tenant helpers ─────────────────────────

def _ai_tenant_code(conn, override: str | None = None) -> str:
    """Derive tenant slug from connection db, unless caller supplies one."""
    if override:
        return _sanitize_name(override)
    return _sanitize_name(conn.db or conn.alias or "default")


def _ai_tenant_credentials(tenant_code: str) -> tuple[str, str]:
    """Return (api_key, base_url) for tenant.

    Resolution order:
      1. Per-tenant env: ANTHROPIC_API_KEY_<TENANT_UPPER>
      2. Global env:     ANTHROPIC_API_KEY
    Base URL (defaults to Anthropic direct):
      1. Per-tenant env: ANTHROPIC_BASE_URL_<TENANT_UPPER>
      2. Global env:     ANTHROPIC_BASE_URL (e.g. CF AI Gateway)
      3. Default:        https://api.anthropic.com
    """
    slug = tenant_code.upper().replace("-", "_").replace(".", "_")
    api_key = (
        os.environ.get(f"ANTHROPIC_API_KEY_{slug}")
        or os.environ.get("ANTHROPIC_API_KEY", "")
    )
    base_url = (
        os.environ.get(f"ANTHROPIC_BASE_URL_{slug}")
        or os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    )
    return api_key, base_url


def _ai_write_back_to_move(conn, move_id: int, data: dict, attachment_id: int) -> dict:
    """Apply extracted JSON to account.move — cautious, only draft, only empty fields.

    Writes to chatter always (audit trail). Attempts to fill `partner_id`,
    `invoice_date`, `ref` if missing and the draft state permits. Does NOT
    touch invoice_line_ids — those require unit/tax matching which belongs in
    the skill (l10n_bg_ai_invoice_glue._skill_post_vendor_bill).
    """
    import json as _json
    info: dict = {"attempted": True, "fields_written": [], "skipped": []}
    try:
        move_recs = conn.execute_kw(
            "account.move", "read", [[move_id]],
            {"fields": ["state", "move_type", "partner_id", "invoice_date", "ref"]},
        )
        if not move_recs:
            info["error"] = f"move {move_id} not found"
            return info
        move = move_recs[0]
        if move["state"] != "draft":
            info["skipped"].append(f"state={move['state']} not draft")
            return info

        writes: dict = {}
        # Partner by VAT (only fill if empty)
        if not move.get("partner_id") and data.get("partner_vat"):
            vat = data["partner_vat"].replace(" ", "").upper()
            partner_ids = conn.execute_kw(
                "res.partner", "search", [[["vat", "=", vat]]], {"limit": 1}
            )
            if partner_ids:
                writes["partner_id"] = partner_ids[0]
            else:
                info["skipped"].append(f"partner VAT {vat} not found")

        # Invoice date
        if not move.get("invoice_date") and data.get("invoice_date"):
            writes["invoice_date"] = data["invoice_date"]

        # Vendor reference (invoice_number)
        if not move.get("ref") and data.get("invoice_number"):
            writes["ref"] = data["invoice_number"]

        if writes:
            conn.execute_kw("account.move", "write", [[move_id], writes])
            info["fields_written"] = list(writes.keys())

        # Always post to chatter for audit
        try:
            body_lines = [
                "<b>🤖 AI Extracted Invoice Data</b>",
                f"Attachment: #{attachment_id}",
                "<pre style='font-size:11px;white-space:pre-wrap'>"
                + _json.dumps(data, indent=2, ensure_ascii=False)[:3000]
                + "</pre>",
            ]
            conn.execute_kw(
                "account.move", "message_post", [[move_id]],
                {"body": "".join(body_lines), "message_type": "comment",
                 "subtype_xmlid": "mail.mt_note"},
            )
            info["chatter_posted"] = True
        except Exception as e:  # noqa: BLE001
            info["chatter_error"] = str(e)[:200]
    except Exception as e:  # noqa: BLE001
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def _list_existing_users() -> list[str]:
    """List existing user profile directories."""
    users_dir = os.path.join(DATA_DIR, "users")
    if not os.path.isdir(users_dir):
        return []
    return sorted(
        d for d in os.listdir(users_dir)
        if os.path.isdir(os.path.join(users_dir, d))
    )


def _user_dir(user_name: str, create: bool = False) -> str:
    """Get per-user data directory. Only creates if create=True."""
    safe = _sanitize_name(user_name)
    d = os.path.join(DATA_DIR, "users", safe)
    if create:
        os.makedirs(d, exist_ok=True)
    return d


# Keep-alive references for eager-initialised Telegram clients (persistent
# server-side publishers → Centrifugo). Without holding the ref the manager
# would be GC'd and its event loop torn down.
_eager_tg_refs: list = []
# principal -> bound phone for eager-init publishers. Interactive sessions for
# such a principal AUTO-ADOPT this phone (reuse the publisher's authorized
# client for send/read) and are BLOCKED from re-auth — so a tenant Claude can
# never disrupt the persistent listener. This is the publisher-isolation guard.
_eager_tg_phones: dict = {}
# phone_tag -> owning principal. The principal-keyed guard above only protects
# the publisher's OWN principal; a DIFFERENT principal could still call
# telegram_auth with the publisher's phone, log the account in a second time and
# have Telegram revoke the publisher's auth key (observed 2026-07-21: principal
# 'teolino' re-authed rosen's +359886100204 → AUTH_KEY_UNREGISTERED). Keyed by
# phone, this blocks that cross-principal path.
_eager_tg_phone_owner: dict = {}


def _eager_phone_owner(phone: str) -> str:
    """Return the principal that owns `phone` as an eager publisher, else ''.

    Matching is on the sanitized tag, so '+359...' and '359...' are the same
    account (that is also how the session file name is derived).
    """
    if not phone:
        return ""
    return _eager_tg_phone_owner.get(_sanitize_name(phone), "")


def _telegram_eager_init() -> None:
    """Boot-time persistent Telegram publisher (variant A).

    The strict-session model creates Telegram clients lazily per session, so
    incoming-message → Centrifugo push only runs while a session holds a client.
    For a 24/7 server-side publisher, eagerly construct the client(s) for the
    principals listed in TELEGRAM_EAGER_PRINCIPALS (CSV of '<principal>:<phone>',
    e.g. 'rosen:+359886100204'), replicating _tg()'s path derivation WITHOUT a
    session context. If the session is authorized this starts the NewMessage →
    `telegram:<principal>:<phone_tag>` push listener and keeps it alive.
    """
    spec = os.environ.get("TELEGRAM_EAGER_PRINCIPALS", "").strip()
    if not spec or telegram_registry is None:
        return
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        principal, phone = pair.split(":", 1)
        principal, phone = principal.strip(), phone.strip()
        if not principal or not phone:
            continue
        tag = _sanitize_name(phone)
        base = _user_dir(principal, create=True)
        try:
            mgr = telegram_registry.for_user(
                f"{principal}:{tag}",
                session_path=os.path.join(base, f"telegram_{tag}"),
                config_file=os.path.join(base, "telegram_config.json"),
            )
            _eager_tg_refs.append(mgr)
            _eager_tg_phones[principal] = phone
            _eager_tg_phone_owner[tag] = principal
            logger.info("telegram eager-init: %s:%s (push listener will start "
                        "if session authorized; re-auth of this principal AND "
                        "of this phone from any other principal now BLOCKED)",
                        principal, tag)
        except Exception as e:  # noqa: BLE001
            logger.warning("telegram eager-init failed for %r: %s", pair, e)


async def _telegram_send_asgi(scope, receive, send) -> None:
    """POST /telegram/send {chat_id, text} → relay via the eager publisher.

    Variant A reply path: Odoo posts here; we send through the single authorized
    Telethon client (eager-init publisher) — no second client/login. Auth: shared
    secret in TELEGRAM_SEND_SECRET (header X-Tg-Send-Secret). Fail-closed."""
    async def _json(status: int, obj: dict):
        body = json.dumps(obj).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    if scope.get("method") != "POST":
        return await _json(405, {"error": "method_not_allowed"})
    secret = os.environ.get("TELEGRAM_SEND_SECRET", "")
    if not secret:
        return await _json(503, {"error": "send_disabled",
                                 "hint": "set TELEGRAM_SEND_SECRET"})
    hdrs = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    if not hmac.compare_digest(hdrs.get("x-tg-send-secret", ""), secret):
        return await _json(401, {"error": "unauthorized"})
    # read body
    raw = b""
    while True:
        ev = await receive()
        raw += ev.get("body", b"")
        if not ev.get("more_body"):
            break
    try:
        data = json.loads(raw or b"{}")
    except Exception:
        return await _json(400, {"error": "bad_json"})
    chat = data.get("chat_id") or data.get("chat")
    text = data.get("text") or ""
    if chat in (None, "") or not text:
        return await _json(400, {"error": "chat_id and text required"})
    if not _eager_tg_refs:
        return await _json(503, {"error": "no_publisher",
                                 "hint": "TELEGRAM_EAGER_PRINCIPALS not active"})
    try:
        # send_message is sync (runs on the manager's own loop via _run).
        res = await asyncio.to_thread(_eager_tg_refs[0].send_message, chat, text)
        return await _json(200, {"ok": True, "result": res})
    except Exception as e:  # noqa: BLE001
        logger.warning("telegram /send failed for %s: %s", chat, e)
        return await _json(502, {"error": "send_failed", "detail": str(e)})


def _user_connections_file(user_name: str) -> str:
    return os.path.join(_user_dir(user_name), "connections.json")


def _user_active_file(user_name: str) -> str:
    return os.path.join(_user_dir(user_name), "active_connection.json")


def _load_user_connections(user_name: str) -> dict:
    fpath = _user_connections_file(user_name)
    if os.path.exists(fpath):
        with open(fpath, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_user_connections(user_name: str, conns: dict):
    _user_dir(user_name, create=True)
    with open(_user_connections_file(user_name), "w", encoding="utf-8") as f:
        json.dump(conns, f, indent=2, ensure_ascii=False)


def _load_user_active(user_name: str) -> dict:
    fpath = _user_active_file(user_name)
    if os.path.exists(fpath):
        with open(fpath, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_user_active(user_name: str, active: dict):
    _user_dir(user_name, create=True)
    with open(_user_active_file(user_name), "w", encoding="utf-8") as f:
        json.dump(active, f, indent=2, ensure_ascii=False)


# ─── Strict session model (v2.30.0) ─────────────────────────
# Source of truth: SQLite session store (session_store.py). Fail-closed:
# no fallbacks — a tool call without resolvable session data is refused
# with a structured error (error_code + how_to_fix).
import session_store as _ss
from dataclasses import dataclass as _sm_dataclass

session_store_inst: "_ss.SessionStore | None" = None
session_runtime: "_ss.SessionRuntime | None" = None


@_sm_dataclass(frozen=True)
class SessionContext:
    """Resolved identity of the running tool call (set by the call_tool gate)."""
    session_key: str            # 'mcp:<sid>' | 'sse:<sid>'
    transport: str              # 'streamable_http' | 'sse'
    principal: str | None       # mcp_user safe name (None until bound)
    principal_src: str | None   # 'unified_auth' | 'identify' | None
    caller: dict | None         # unified-auth dict {mcp_user, alias, url, db, login, uid}


_session_ctx: "contextvars.ContextVar[SessionContext | None]" = contextvars.ContextVar(
    "mcp_session_ctx", default=None,
)

# Canonical session error messages (English — translated client-side if ever needed)
_SM_MSG = {
    "MCP_NO_SESSION": (
        "No MCP session established.",
        "Re-initialize the MCP connection (the client must echo the Mcp-Session-Id "
        "header issued at initialize). If the server was restarted, reconnect the client.",
    ),
    "MCP_SESSION_ORPHANED": (
        "This MCP session has expired or was orphaned by a server restart.",
        "Reconnect the MCP client to start a fresh session, then re-run identify()/"
        "telegram_auth() as needed.",
    ),
    "MCP_NO_IDENTITY": (
        "No identity is bound to this MCP session.",
        "Either reconnect with unified-auth headers (Authorization: Bearer <odoo_api_key> "
        "+ X-Odoo-Url, X-Odoo-Db, X-Odoo-Login) or call identify(name='<your profile>') "
        "once in this session.",
    ),
    "MCP_NO_CONNECTION": (
        "No active Odoo connection in this session.",
        "Call identify(...) to auto-activate your saved connection, or "
        "odoo_connect(url=, db=, username=, api_key=), or user_connection_activate(alias=).",
    ),
    "MCP_NO_TELEGRAM_PHONE": (
        "No Telegram account is bound to this session.",
        "Call telegram_auth(phone='+359...') first — if this phone was authorized "
        "before, no SMS code is needed.",
    ),
    "MCP_AUTH_FAILED": (
        "Unified-auth headers are present but failed validation against Odoo.",
        "Check Authorization: Bearer <odoo_api_key> + X-Odoo-Url/X-Odoo-Db/X-Odoo-Login "
        "values, and that the connection is registered (POST /api/user/register-connection).",
    ),
    "MCP_SESSION_PRINCIPAL_MISMATCH": (
        "This MCP session is already bound to a different identity.",
        "Reconnect the MCP client to start a fresh session.",
    ),
}


def _sm_error(code: str) -> "_ss.SessionError":
    msg, fix = _SM_MSG[code]
    return _ss.SessionError(code, msg, fix)


def _auth_fingerprint(raw_headers: dict) -> str | None:
    """sha256 over url|db|login|api_key from unified-auth headers (audit only)."""
    try:
        auth = raw_headers.get(b"authorization", b"").decode()
        key = auth[7:] if auth.startswith("Bearer ") else ""
        blob = "|".join([
            raw_headers.get(b"x-odoo-url", b"").decode().rstrip("/"),
            raw_headers.get(b"x-odoo-db", b"").decode(),
            raw_headers.get(b"x-odoo-login", b"").decode(),
            key,
        ])
        return _auth_hashlib.sha256(blob.encode()).hexdigest()
    except Exception:
        return None


_SM_REAP_INTERVAL = 900  # seconds between inline reaper passes
_sm_last_reap = 0.0


def _tg_reap_clients() -> list:
    """Disconnect Telethon clients with no active session AND no subscriptions.

    Clients are keyed '<principal>:<phone_tag>'. A client whose phone is still
    bound to at least one ACTIVE session row stays. A client with a non-empty
    subscription allow-list also stays — its Centrifugo push feed is a feature
    that deliberately outlives MCP sessions. Everything else is disconnected,
    which releases the Telethon SQLite session-file lock.
    """
    if telegram_registry is None or session_store_inst is None:
        return []
    try:
        import telegram_subscriptions as _tsub
    except Exception:
        _tsub = None
    live_keys = set()
    try:
        for s in session_store_inst.list_sessions(include_orphaned=False):
            principal = s.get("principal")
            if not principal:
                continue
            st = session_store_inst.get_state(s["session_key"], "telegram", "phone")
            phone = (st or {}).get("phone")
            if phone:
                live_keys.add(f"{principal}:{_sanitize_name(phone)}")
    except Exception as e:
        logger.warning(f"[SESSION] tg reap: store scan failed: {e}")
        return []
    reaped = []
    for key in telegram_registry.keys():
        if key in live_keys:
            continue
        principal = key.split(":", 1)[0]
        subs_path = os.path.join(_user_dir(principal), "telegram_subscriptions.json")
        try:
            has_subs = bool(_tsub.list_subs(subs_path)) if _tsub else False
        except Exception:
            has_subs = False
        if has_subs:
            continue  # push feed pinned by subscriptions — keep the client
        if telegram_registry.disconnect(key):
            reaped.append(key)
    return reaped


def _sm_maybe_reap() -> None:
    """Inline reaper: orphan TTL-expired sessions + purge old ones, ≤1/15min."""
    global _sm_last_reap
    import time as _t
    now = _t.monotonic()
    if now - _sm_last_reap < _SM_REAP_INTERVAL:
        return
    _sm_last_reap = now
    try:
        res = session_store_inst.cleanup()
        gone = (res.get("newly_orphaned") or []) + (res.get("purged") or [])
        if gone and session_runtime is not None:
            session_runtime.evict(gone, on_evict=_sm_teardown)
        if gone:
            logger.info(f"[SESSION] reaper: orphaned={len(res.get('newly_orphaned') or [])} "
                        f"purged={len(res.get('purged') or [])}")
        tg_reaped = _tg_reap_clients()
        if tg_reaped:
            logger.info(f"[SESSION] reaper: telegram clients disconnected: {tg_reaped}")
        try:
            import metrics
            for _k in (res.get("newly_orphaned") or []):
                metrics.observe_session_reaped("ttl_expired")
            for _k in (res.get("purged") or []):
                metrics.observe_session_reaped("purged")
            rows = session_store_inst.list_sessions()
            metrics.observe_session_store_counts(
                sum(1 for r in rows if r.get("status") == "active"),
                sum(1 for r in rows if r.get("status") != "active"),
            )
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[SESSION] reaper failed: {e}")


def _sm_teardown(kind: str, key, obj) -> None:
    """Best-effort teardown of live per-session objects on evict."""
    try:
        if kind == "web" and obj is not None:
            obj.destroy()
    except Exception:
        pass
    # Odoo RPC connections hold no persistent socket — dropping the ref suffices.
    # Telegram clients are per principal:phone and refcounted separately (see
    # _tg_maybe_disconnect) because Centrifugo push must survive session loss.


def _unified_auth_default_connection(skey: str, caller: dict | None) -> None:
    """Make the connection the caller authenticated WITH the session's active one.

    The identify paths activate a connection; unified-auth did not, so every
    header-authenticated session had to call `user_connection_activate` before
    any Odoo tool could run (MCP_NO_CONNECTION otherwise) — measured 18.11.2026,
    see ADR mcp-admin-totp/0005. Only a DESCRIPTOR is written here: no secrets,
    no XMLRPC in the session path. `_conn()` rehydrates it from the principal's
    connections.json on first use ('user_profile' is the only rehydratable
    source), and an unusable alias refuses exactly as before. A connection the
    session has already chosen is never overwritten.
    """
    alias = (caller or {}).get("alias")
    user = (caller or {}).get("mcp_user")
    if not user or not alias or alias == "?":
        return
    try:
        if session_store_inst.get_state(skey, "connection", "active"):
            return
        session_store_inst.set_state(skey, "connection", "active", {
            "source": "user_profile", "user": user, "alias": alias,
        })
    except Exception as e:  # noqa: BLE001 — a missing default must not fail the request
        logger.warning(f"[SESSION] unified-auth default connection failed for {skey}: {e}")


async def resolve_session_context() -> "SessionContext":
    """Resolve (or establish) the session row for the running MCP request.

    Must be called from the async handler task, where mcp_server.request_context
    is available. Raises SessionError on any unresolvable state (fail-closed).
    """
    store = session_store_inst
    if store is None:
        raise _ss.SessionError("MCP_NO_SESSION", "Session store is not initialized.",
                               "Server startup bug — check server logs.")
    try:
        ctx = mcp_server.request_context
    except (LookupError, AttributeError):
        raise _sm_error("MCP_NO_SESSION")
    req = getattr(ctx, "request", None)
    skey = transport = None
    if req is not None:
        try:
            sid = req.headers.get("mcp-session-id")
        except Exception:
            sid = None
        if sid:
            skey, transport = f"mcp:{sid}", "streamable_http"
        else:
            try:
                qsid = req.query_params.get("session_id")
            except Exception:
                qsid = None
            if qsid:
                skey, transport = f"sse:{qsid}", "sse"
    if skey is None:
        raise _sm_error("MCP_NO_SESSION")

    # Principal from unified-auth headers (validated per request, 5-min cached)
    caller = None
    raw_headers = dict(req.scope.get("headers") or [])
    if raw_headers.get(b"x-odoo-url"):
        caller = get_caller_odoo_user(raw_headers)
        if not caller:
            raise _sm_error("MCP_AUTH_FAILED")

    row = store.resolve(skey)
    if row is None:
        # The transport-level session is alive (the SDK already validated the
        # session id), so a missing row means "first tool call" — create it.
        # create() self-heals an orphaned/expired row (server_restart, ttl_expired,
        # prior principal_mismatch) by reviving it; it returns None only when the
        # key is held by a *revoked* (admin-killed) row, which must stay dead.
        ci = {}
        try:
            ci = {"user_agent": req.headers.get("user-agent", ""),
                  "remote": (req.client.host if req.client else "")}
        except Exception:
            pass
        row = store.create(
            skey, transport,
            principal=(caller or {}).get("mcp_user"),
            principal_src="unified_auth" if caller else None,
            auth_fp=_auth_fingerprint(raw_headers) if caller else None,
            client_info=ci,
        )
        if row is None:
            raise _sm_error("MCP_SESSION_ORPHANED")
        if caller:
            _unified_auth_default_connection(skey, caller)
    else:
        store.touch(skey)
        if caller:
            if row.principal is None:
                store.bind_principal(skey, caller["mcp_user"], "unified_auth",
                                     auth_fp=_auth_fingerprint(raw_headers))
                row = store.resolve(skey) or row
                _unified_auth_default_connection(skey, caller)
            elif row.principal != caller["mcp_user"]:
                store.mark_orphaned(skey, "principal_mismatch")
                raise _sm_error("MCP_SESSION_PRINCIPAL_MISMATCH")
    _sm_maybe_reap()
    return SessionContext(
        session_key=skey, transport=transport,
        principal=row.principal, principal_src=row.principal_src,
        caller=caller,
    )


def _admin_principals() -> set:
    """Principals allowed to see/revoke other users' sessions (env CSV)."""
    raw = os.environ.get("MCP_ADMIN_PRINCIPALS", "")
    return {p.strip() for p in raw.split(",") if p.strip()}


def _sctx() -> "SessionContext":
    """Session context accessor for sync tool code. Fail-closed."""
    sc = _session_ctx.get()
    if sc is None:
        raise _sm_error("MCP_NO_SESSION")
    return sc


def _require_principal() -> str:
    """Return the bound principal or refuse (fail-closed)."""
    sc = _sctx()
    if not sc.principal:
        raise _sm_error("MCP_NO_IDENTITY")
    return sc.principal


# ─── Odoo API-key authentication middleware (unified auth, task 2) ──
import threading as _auth_threading
import hashlib as _auth_hashlib
import time as _auth_time
import ssl as _auth_ssl

# cache_key (sha256) → (mcp_user, login, uid, expires_at)
_auth_cache: dict[str, tuple[str, str, int, float]] = {}
_auth_cache_lock = _auth_threading.Lock()
AUTH_CACHE_TTL = int(os.environ.get("AUTH_CACHE_TTL", "300"))  # 5 minutes default


def _hmac_eq(a: str, b: str) -> bool:
    """Constant-time string comparison for secrets/tokens."""
    import hmac as _hmac
    if not a or not b:
        return False
    return _hmac.compare_digest(str(a), str(b))


# NOTE: v3 already ships a TOCTOU-safe _safe_save_path (+ _open_for_write_nofollow,
# MCP_DOWNLOAD_ROOT) defined earlier in this module — kept as-is instead of the
# v2 per-principal variant. The v2 security port's save_path confinement is
# therefore already satisfied by v3's existing implementation.


def _resolve_mcp_user(url: str, db: str, login: str, api_key: str) -> tuple[str, str] | None:
    """Find the MCP user whose connections.json contains exactly this 4-tuple.

    Returns (mcp_user_safe_name, alias) or None if no profile owns this key.
    """
    norm_url = url.rstrip("/")
    users_dir = os.path.join(DATA_DIR, "users")
    if not os.path.isdir(users_dir):
        return None
    for mcp_user in sorted(os.listdir(users_dir)):
        conns_file = os.path.join(users_dir, mcp_user, "connections.json")
        if not os.path.isfile(conns_file):
            continue
        try:
            with open(conns_file, "r", encoding="utf-8") as f:
                conns = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        for alias, c in (conns or {}).items():
            if (c.get("url", "").rstrip("/") == norm_url
                    and c.get("db") == db
                    and c.get("user") == login
                    and c.get("api_key") == api_key):
                return mcp_user, alias
    return None


_XMLRPC_UA = "OdooMcpAuth/1.0 (+https://mcp.odoo-shell.space)"


class _UATransport(xmlrpc.client.Transport):
    """HTTP XMLRPC transport with a non-default User-Agent."""
    user_agent = _XMLRPC_UA


class _UASafeTransport(xmlrpc.client.SafeTransport):
    """HTTPS XMLRPC transport with a non-default User-Agent.

    Default ``Python-xmlrpc/3.x`` is blocked by Cloudflare Bot Fight Mode
    on many Odoo deployments behind CF. A legitimate-looking UA lets
    ``common.authenticate`` reach the origin server.
    """
    user_agent = _XMLRPC_UA


def _should_verify_tls(url: str) -> bool:
    """Decide whether to enforce TLS verification for an Odoo HTTPS endpoint.

    Strict (verify=True) when ANY of:
      - MCP_TLS_VERIFY_ALWAYS=1 (override)
      - URL is listed in ALLOWED_ODOO_URLS (production whitelist)

    Lax (verify=False) otherwise — dev/self-signed instances ще паднат
    при strict mode и не можем да ги предполагаме production-grade.
    """
    if os.environ.get("MCP_TLS_VERIFY_ALWAYS", "").strip() == "1":
        return True
    allowed_env = os.environ.get("ALLOWED_ODOO_URLS", "").strip()
    if not allowed_env:
        return False
    allowed = {u.strip().rstrip("/") for u in allowed_env.split(",") if u.strip()}
    return url.rstrip("/") in allowed


def _xmlrpc_validate(url: str, db: str, login: str, api_key: str) -> int | None:
    """Validate (login, api_key) against Odoo XMLRPC. Returns uid or None."""
    try:
        if url.lower().startswith("https://"):
            ctx = _auth_ssl.create_default_context()
            if not _should_verify_tls(url):
                # Dev/self-signed mode: disable verification.
                # Production deployments must list URLs in ALLOWED_ODOO_URLS
                # or set MCP_TLS_VERIFY_ALWAYS=1.
                ctx.check_hostname = False
                ctx.verify_mode = _auth_ssl.CERT_NONE
                logger.debug(f"[AUTH] TLS verify DISABLED for {url} "
                             f"(not in ALLOWED_ODOO_URLS, no MCP_TLS_VERIFY_ALWAYS)")
            transport = _UASafeTransport(context=ctx)
        else:
            transport = _UATransport()
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common",
                                           transport=transport)
        uid = common.authenticate(db, login, api_key, {})
        return uid if uid else None
    except Exception as e:
        logger.warning(f"[AUTH] XMLRPC validate failed for {login}@{url}/{db}: {e}")
        return None


def _ssrf_target_allowed(url: str) -> bool:
    """Return False if the URL host resolves to a private/loopback/link-local
    address (SSRF guard for outbound auth XMLRPC when no whitelist is set).

    Conservative: on resolution failure we ALLOW (a public FQDN that briefly
    fails DNS shouldn't lock out legitimate logins); the whitelist is the
    strong control, this is the safety net for the empty-whitelist default.
    """
    import ipaddress
    import socket as _socket
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").strip()
    if not host:
        return False
    try:
        infos = _socket.getaddrinfo(host, None)
    except Exception:
        return True  # can't resolve → not our call to block; whitelist is the gate
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            return False
    return True


def get_caller_odoo_user(headers: dict) -> dict | None:
    """Resolve calling MCP user from HTTP headers.

    Required headers (bytes-keyed, as ASGI scope["headers"]):
        Authorization: Bearer <api_key>
        X-Odoo-Url:    <https://...>
        X-Odoo-Db:     <db>
        X-Odoo-Login:  <login>

    Optional ENV: ALLOWED_ODOO_URLS (comma-separated whitelist).

    Returns dict {mcp_user, alias, url, db, login, uid} or None.
    """
    auth = headers.get(b"authorization", b"").decode().strip()
    if not auth.lower().startswith("bearer "):
        return None
    api_key = auth[7:].strip()
    url = headers.get(b"x-odoo-url", b"").decode().strip().rstrip("/")
    db = headers.get(b"x-odoo-db", b"").decode().strip()
    login = headers.get(b"x-odoo-login", b"").decode().strip()
    if not all([api_key, url, db, login]):
        return None

    allowed_env = os.environ.get("ALLOWED_ODOO_URLS", "").strip()
    if allowed_env:
        allowed = {u.strip().rstrip("/") for u in allowed_env.split(",") if u.strip()}
        if url not in allowed:
            logger.warning(f"[AUTH] Rejected non-whitelisted Odoo URL: {url}")
            return None
    elif not _ssrf_target_allowed(url):
        # SECURITY: with no explicit whitelist, refuse outbound XMLRPC to
        # private/loopback/link-local targets — otherwise a dummy Bearer +
        # X-Odoo-Url=http://qdrant:6333 turns this auth path into a blind
        # SSRF/port-scanner against the backend network.
        logger.warning(f"[AUTH] Rejected SSRF-unsafe Odoo URL (private/loopback): {url}")
        return None

    cache_key = _auth_hashlib.sha256(f"{url}|{db}|{login}|{api_key}".encode()).hexdigest()
    now = _auth_time.time()

    with _auth_cache_lock:
        cached = _auth_cache.get(cache_key)
        if cached and cached[3] > now:
            mcp_user, cached_login, uid, _exp = cached
            resolved = _resolve_mcp_user(url, db, login, api_key)
            alias = resolved[1] if resolved else "?"
            return {
                "mcp_user": mcp_user, "alias": alias,
                "url": url, "db": db, "login": cached_login, "uid": uid,
            }

    uid = _xmlrpc_validate(url, db, login, api_key)
    if not uid:
        return None

    resolved = _resolve_mcp_user(url, db, login, api_key)
    if not resolved:
        logger.warning(
            f"[AUTH] Valid Odoo key but no registered MCP user for "
            f"{login}@{url}/{db}. Use POST /api/user/register-connection first."
        )
        return None
    mcp_user, alias = resolved

    with _auth_cache_lock:
        _auth_cache[cache_key] = (mcp_user, login, uid, now + AUTH_CACHE_TTL)
        if len(_auth_cache) > 1000:
            for k, v in list(_auth_cache.items()):
                if v[3] <= now:
                    _auth_cache.pop(k, None)

    return {
        "mcp_user": mcp_user, "alias": alias,
        "url": url, "db": db, "login": login, "uid": uid,
    }


# ─── Pre-authenticated session links (headless callers, e.g. Cowork) ──────
#
# A *session link* is a high-entropy URL — https://<host>/l/<token>/mcp — that
# the ASGI layer resolves server-side to a stored binding {principal,
# connection}. A request arriving on that path is treated exactly as if it had
# carried the unified-auth headers (Authorization: Bearer <api_key> +
# X-Odoo-Url/Db/Login) of that principal's saved connection.
#
# Rationale: some MCP clients (scheduled/headless Cowork sessions on claude.ai)
# cannot attach custom request headers, so they land unauthenticated. A link
# lets such a caller authenticate as a chosen principal WITHOUT the client ever
# holding the Odoo api_key — the key stays in the principal's server-side
# connections.json; the URL is the only thing the client carries.
#
# Security posture:
#   • Token is 256-bit (secrets.token_urlsafe(32)); guessing is infeasible.
#   • It is a CREDENTIAL: returned ONCE at provision time, stored only as a
#     sha256 hash, and NEVER written to logs. Use is audited by link id +
#     resolved principal + source ip (never the raw token).
#   • A link grants the bound principal's access → provisioning is owner-scoped
#     (admins may target others); revoke/rotate any time (rotate invalidates the
#     old URL immediately).
#   • Only /mcp, /sse and /messages* suffixes are honoured (no path smuggling).

SESSION_LINKS_FILE = os.path.join(DATA_DIR, "session_links.json")
SESSION_LINK_AUDIT_FILE = os.path.join(DATA_DIR, "session_links.audit.log")
SESSION_LINK_TOOL_NAMES = {
    "session_link_provision", "session_link_list",
    "session_link_revoke", "session_link_rotate",
}
_session_links_lock = _auth_threading.Lock()


def _session_link_public_base() -> str:
    return os.environ.get("MCP_PUBLIC_URL", "https://mcp.odoo-shell.space").rstrip("/")


def _session_link_token_hash(token: str) -> str:
    return _auth_hashlib.sha256(token.encode()).hexdigest()


def _load_session_links() -> dict:
    if os.path.exists(SESSION_LINKS_FILE):
        try:
            with open(SESSION_LINKS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_session_links(data: dict) -> None:
    tmp = SESSION_LINKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, SESSION_LINKS_FILE)


def _session_link_audit(event: str, link_id: str, principal: str | None,
                        extra: dict | None = None) -> None:
    """Append one JSON audit line. Records the link id + principal, NEVER the
    raw token — the token is a credential and must not reach any log."""
    try:
        rec = {"ts": datetime.now(timezone.utc).isoformat(),
               "event": event, "link_id": link_id, "principal": principal}
        if extra:
            rec.update(extra)
        with open(SESSION_LINK_AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        try:
            os.chmod(SESSION_LINK_AUDIT_FILE, 0o600)
        except OSError:
            pass
    except Exception as _e:  # noqa: BLE001
        logger.warning("session_link audit write failed: %s", _e)


def _session_link_resolve(token: str) -> dict | None:
    """Resolve a raw token → {id, principal, connection} or None. Bumps use
    stats. O(1) lookup by token hash (the raw token is never stored)."""
    if not token:
        return None
    th = _session_link_token_hash(token)
    with _session_links_lock:
        links = _load_session_links()
        entry = links.get(th)
        if not entry:
            return None
        exp = entry.get("expires_at")
        if exp and _auth_time.time() > float(exp):
            return None
        entry["use_count"] = int(entry.get("use_count", 0)) + 1
        entry["last_used"] = _auth_time.time()
        _save_session_links(links)
        return {"id": entry.get("id"), "principal": entry.get("principal"),
                "connection": entry.get("connection")}


def _session_link_tool_defs() -> list:
    return [
        Tool(name="session_link_provision",
             description=("Mint a pre-authenticated session link (URL) for a headless "
                          "caller (e.g. a scheduled Cowork session) that cannot send "
                          "custom headers. The link authenticates as YOUR principal via "
                          "one of your saved connections — the api_key stays server-side; "
                          "the caller only holds the URL, and the token is shown ONCE. "
                          "Args: connection (alias, required), label?, ttl_days?. "
                          "Admins may pass principal to target another."),
             inputSchema={"type": "object", "properties": {
                 "connection": {"type": "string",
                                "description": "Saved connection alias to bind the link to"},
                 "label": {"type": "string", "description": "Free-text label"},
                 "ttl_days": {"type": "number", "description": "Optional expiry in days"},
                 "principal": {"type": "string",
                               "description": "Admin-only: target principal (default: you)"}},
                 "required": ["connection"]}),
        Tool(name="session_link_list",
             description=("List your active session links (id, connection, label, created, "
                          "expiry, use_count, last_used). Never returns the token."),
             inputSchema={"type": "object", "properties": {}}),
        Tool(name="session_link_revoke",
             description="Revoke a session link by id (owner or admin).",
             inputSchema={"type": "object",
                          "properties": {"id": {"type": "string"}},
                          "required": ["id"]}),
        Tool(name="session_link_rotate",
             description=("Rotate a session link's token by id: issues a new URL and "
                          "immediately invalidates the old one. Shown once."),
             inputSchema={"type": "object",
                          "properties": {"id": {"type": "string"}},
                          "required": ["id"]}),
        Tool(name="identify_with_token",
             description=("Bind THIS MCP session to the principal behind a session-link "
                          "token — for headless clients (e.g. scheduled Cowork) that "
                          "cannot send unified-auth headers or change their connector "
                          "URL. Pass the SAME token as in a /l/<token>/mcp link. Binds "
                          "the principal (so Telegram/Google resolve to it) and activates "
                          "the bound connection (so odoo_* target its Odoo). The api_key "
                          "stays server-side. Call ONCE at session start, before Telegram."),
             inputSchema={"type": "object",
                          "properties": {"token": {"type": "string",
                                         "description": "Session-link token (from provision/rotate)"}},
                          "required": ["token"]}),
    ]


def _session_link_find_by_id(links: dict, link_id: str):
    for th, e in links.items():
        if e.get("id") == link_id:
            return th, e
    return None, None


def _identify_with_token_handle(arguments: dict | None) -> dict:
    """Bind THIS session to a session-link token's principal, WITHOUT changing
    the connector URL or sending unified-auth headers.

    For headless clients (e.g. Cowork) whose connector authenticates via the
    shared OAuth/secret_token (→ no principal → not_identified): the client
    calls this once at session start with the SAME token used in a
    /l/<token>/mcp link. We resolve token → {principal, connection}, bind the
    principal to the session row (persists like identify), and activate the
    bound connection so odoo_* tools target its Odoo. Telegram/Google resolve
    by principal, so they light up immediately. The api_key never leaves the
    server. Only a session already authenticated at the HTTP layer can reach
    this tool (unauthenticated requests are 401'd before dispatch).
    """
    arguments = arguments or {}
    token = (arguments.get("token") or "").strip()
    if not token:
        return {"status": "error", "error": "token is required (the session-link token)."}
    sc = _sctx()
    bind = _session_link_resolve(token)
    if not bind:
        return {"status": "forbidden",
                "error": "Invalid or expired token.",
                "hint": "Provision/rotate a link (session_link_provision / _rotate) and use its token."}
    principal = bind["principal"]
    connection = bind["connection"]
    # A session already bound to a DIFFERENT principal must not be rebound.
    if sc.principal and sc.principal != principal:
        return {"status": "mismatch",
                "error": f"Session already bound to '{sc.principal}'; cannot rebind to '{principal}'.",
                "hint": "Start a fresh MCP session, then call identify_with_token first."}
    if sc.principal != principal:
        # principal_src must satisfy the session-store CHECK constraint
        # (only 'unified_auth' | 'identify'); token-identify is an identify variant.
        session_store_inst.bind_principal(sc.session_key, principal, "identify")
        sc = SessionContext(
            session_key=sc.session_key, transport=sc.transport,
            principal=principal, principal_src="identify", caller=None,
        )
        _session_ctx.set(sc)
    # Activate the bound connection for THIS session (best-effort; Telegram works
    # regardless of the active connection, so auth failure here is non-fatal).
    activation = None
    conns = _load_user_connections(principal)
    c = (conns or {}).get(connection)
    if c and not SINGLE_CONNECTION and all(c.get(k) for k in ("url", "db", "user")):
        try:
            conn = OdooConnection(
                alias="default", url=c["url"], db=c["db"], username=c["user"],
                api_key=c.get("api_key", ""), password=c.get("password", ""),
                protocol=c.get("protocol", "xmlrpc"),
            )
            uid = conn.authenticate()
            session_runtime.set_conn(sc.session_key, conn)
            session_store_inst.set_state(sc.session_key, "connection", "active", {
                "source": "session_link_token", "user": principal, "alias": connection,
            })
            _save_user_active(principal, {"alias": connection, **c})
            activation = {"alias": connection, "uid": uid, "url": c["url"]}
        except Exception as e:  # noqa: BLE001
            activation = {"alias": connection, "error": str(e),
                          "hint": "Principal bound (Telegram works); Odoo activation failed — "
                                  "refresh the connection's api_key."}
    _session_link_audit("identify", bind["id"], principal,
                        {"via": "identify_with_token", "connection": connection})
    return {"status": "identified", "principal": principal,
            "principal_src": "identify", "bound_via": "session_link_token",
            "connection": connection, "activation": activation,
            "note": "Session bound to this principal. Telegram + Odoo now resolve to it."}


# ─────────────────────────────────────────────────────────────
# TOTP two-factor for name-identify (v3.3.0)
# ─────────────────────────────────────────────────────────────
# A principal may enrol an authenticator-app TOTP secret. Once enrolled, a
# name-only identify(name=...) no longer binds directly — it returns
# 'totp_required' and stashes a pending intent in session_state; the caller then
# proves the second factor via identify_verify_totp(code=...). Enrolment itself
# requires an already-identified session, so nobody can arm a factor on a profile
# they don't already control. Secrets are stored per-principal, Fernet-encrypted
# off MCP_KEY_PEPPER (reusing secrets_registry's crypto) — fail-closed when the
# pepper is unset/weak. TOTP maths is RFC 6238, stdlib only.

TOTP_AUDIT_FILE = os.path.join(DATA_DIR, "totp.audit.log")
TOTP_TOOL_NAMES = {"identify_totp_enroll", "identify_totp_status",
                   "identify_totp_disable"}
TOTP_PENDING_NS = "web"            # session_state namespace for the pending intent
TOTP_PENDING_KEY = "totp_pending"
_TOTP_STEP = 30                    # seconds per RFC 6238 step
_TOTP_DIGITS = 6
# Accepted step window — one source of truth in totp_core (admin_ui uses its
# default too). ±2 by default so a code survives the phone → chat → model →
# tool-call delay; override with MCP_TOTP_WINDOW. Replay stays blocked by
# `last_step`, so a wider window does not allow reusing a code.
_TOTP_WINDOW = totp_core.WINDOW
_TOTP_MAX_FAILS = 5               # consecutive fails per principal before lockout
_TOTP_LOCKOUT_S = 300
_totp_attempts: dict = {}          # principal -> {"fails": int, "until": float}
_totp_lock = _auth_threading.Lock()


def _totp_path(principal: str, create: bool = False) -> str:
    return os.path.join(_user_dir(principal, create=create), "totp.json")


def _totp_load(principal: str) -> dict | None:
    fp = _totp_path(principal)
    if not os.path.exists(fp):
        return None
    try:
        with open(fp, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _totp_save(principal: str, data: dict) -> None:
    fp = _totp_path(principal, create=True)
    tmp = fp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, fp)


def _totp_enrolled(principal: str) -> bool:
    d = _totp_load(principal)
    return bool(d and d.get("secret_enc"))


def _totp_pepper_ok() -> bool:
    """True when MCP_KEY_PEPPER is set & strong enough for at-rest encryption."""
    return bool(secrets_registry._pepper())


def _totp_secret_new() -> str:
    return totp_core.secret_new()


def _totp_code(secret_b32: str, step: int) -> str:
    """RFC 6238 TOTP code for a given 30s step (SHA1, 6 digits). Maths lives in
    totp_core (shared with admin_ui since 3.3.8)."""
    return totp_core.code(secret_b32, step, digits=_TOTP_DIGITS)


def _totp_verify_secret(secret_b32: str, code: str, at: float | None = None):
    """Return (ok, matched_step). Accepts ±_TOTP_WINDOW steps for clock skew."""
    return totp_core.verify(secret_b32, code, at=at, window=_TOTP_WINDOW,
                            step=_TOTP_STEP, digits=_TOTP_DIGITS)


def _totp_provisioning_uri(principal: str, secret_b32: str) -> str:
    return totp_core.provisioning_uri(f"OdooMCP:{principal}", secret_b32,
                                      digits=_TOTP_DIGITS, step=_TOTP_STEP)


def _totp_qr_unicode(qr) -> str:
    """Text QR (half-block unicode) — see totp_core.qr_unicode."""
    return totp_core.qr_unicode(qr)


def _totp_qr(uri: str) -> dict:
    """QR of the otpauth URI: qr_ascii + qr_svg (empty when segno is missing) —
    see totp_core.qr."""
    return totp_core.qr(uri)


def _totp_audit(event: str, principal: str | None, extra: dict | None = None) -> None:
    """Append one JSON audit line. NEVER records the secret or the code."""
    try:
        rec = {"ts": datetime.now(timezone.utc).isoformat(),
               "event": event, "principal": principal}
        if extra:
            rec.update(extra)
        with open(TOTP_AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        try:
            os.chmod(TOTP_AUDIT_FILE, 0o600)
        except OSError:
            pass
    except Exception as _e:  # noqa: BLE001
        logger.warning("totp audit write failed: %s", _e)


def _totp_check(principal: str, code: str) -> dict:
    """Verify a code against the principal's stored secret, with rate-limit and
    replay protection. Returns {"ok": bool, "reason"?: str, "retry_after"?: int}."""
    import time as _t
    with _totp_lock:
        st = _totp_attempts.get(principal)
        if st and st.get("until", 0) > _t.time():
            return {"ok": False, "reason": "locked",
                    "retry_after": int(st["until"] - _t.time())}
    d = _totp_load(principal)
    if not d or not d.get("secret_enc"):
        return {"ok": False, "reason": "not_enrolled"}
    if not _totp_pepper_ok():
        return {"ok": False, "reason": "weak_or_missing_pepper"}
    secret = secrets_registry._decrypt(d["secret_enc"])
    if not secret:
        return {"ok": False, "reason": "decrypt_failed"}
    ok, step = _totp_verify_secret(secret, code)
    # Replay guard: a step already used to authenticate can't be reused.
    replay = False
    if ok and d.get("last_step") is not None and step is not None \
            and int(step) <= int(d["last_step"]):
        ok, replay = False, True
    with _totp_lock:
        if ok:
            _totp_attempts.pop(principal, None)
        else:
            a = _totp_attempts.get(principal, {"fails": 0, "until": 0})
            a["fails"] = a.get("fails", 0) + 1
            if a["fails"] >= _TOTP_MAX_FAILS:
                a["until"] = _t.time() + _TOTP_LOCKOUT_S
                a["fails"] = 0
            _totp_attempts[principal] = a
    if ok:
        d["last_step"] = int(step)
        d["last_used"] = datetime.now(timezone.utc).isoformat()
        _totp_save(principal, d)
        return {"ok": True, "step": int(step)}
    return {"ok": False, "reason": "replay" if replay else "invalid_code"}


def _totp_enroll(principal: str, force: bool = False) -> dict:
    if not _totp_pepper_ok():
        return {"status": "error", "error": "weak_or_missing_pepper",
                "hint": "Set MCP_KEY_PEPPER (≥32 chars) on the gateway before enrolling TOTP."}
    if _totp_enrolled(principal) and not force:
        return {"status": "already_enrolled", "principal": principal,
                "hint": "Pass force=true to re-enroll (invalidates the current secret)."}
    secret = _totp_secret_new()
    enc = secrets_registry._encrypt(secret)
    if not enc:
        return {"status": "error", "error": "encrypt_failed",
                "hint": "cryptography/Fernet unavailable or pepper weak."}
    _totp_save(principal, {
        "secret_enc": enc,
        "enrolled_at": datetime.now(timezone.utc).isoformat(),
        "algo": "SHA1", "digits": _TOTP_DIGITS, "step": _TOTP_STEP,
        "last_step": None,
    })
    _totp_attempts.pop(principal, None)
    _totp_audit("enroll", principal, {"force": bool(force)})
    uri = _totp_provisioning_uri(principal, secret)
    result = {"status": "enrolled", "principal": principal,
              "otpauth_uri": uri,
              "secret": secret,
              "note": ("Scan the QR (qr_svg in a web view, or qr_ascii in a terminal) "
                       "with any authenticator app, or enter the secret manually. Shown "
                       "ONCE. Afterwards a fresh session identifies with identify(name) "
                       "then identify_verify_totp(code).")}
    result.update(_totp_qr(uri))   # qr_ascii + qr_svg (best-effort; absent if segno missing)
    return result


def _totp_tool_handle(name: str, arguments: dict | None, principal: str | None) -> dict:
    """Enrol/status/disable — require an already-identified session (the caller
    can only manage TOTP for the principal it is already bound to)."""
    arguments = arguments or {}
    if not principal:
        return {"status": "error", "error": "no_identity",
                "hint": "Identify first (unified-auth) before managing TOTP."}
    if name == "identify_totp_status":
        return {"status": "ok", "principal": principal,
                "enrolled": _totp_enrolled(principal),
                "pepper_ready": _totp_pepper_ok()}
    if name == "identify_totp_enroll":
        return _totp_enroll(principal, force=bool(arguments.get("force")))
    if name == "identify_totp_disable":
        if not _totp_enrolled(principal):
            return {"status": "not_enrolled", "principal": principal}
        try:
            os.remove(_totp_path(principal))
        except OSError:
            pass
        _totp_attempts.pop(principal, None)
        _totp_audit("disable", principal)
        return {"status": "disabled", "principal": principal}
    return {"status": "error", "error": f"unknown totp tool {name}"}


def _identify_verify_totp_handle(arguments: dict | None) -> dict:
    """Second-factor step of name-identify: verify a TOTP code and bind THIS
    session to the principal. Reachable by a not_identified session (like
    identify_with_token) — dispatched before the security gate."""
    arguments = arguments or {}
    code = (arguments.get("code") or "").strip()
    sc = _sctx()
    # Resolve the target name: explicit arg, else the pending intent stashed by
    # identify(name=...) on this session row.
    name = (arguments.get("name") or "").strip()
    if not name:
        pend = session_store_inst.get_state(sc.session_key, TOTP_PENDING_NS, TOTP_PENDING_KEY)
        name = (pend or {}).get("name") or ""
    if not name:
        return {"status": "error",
                "error": "No pending identify. Call identify(name=...) first, or pass name."}
    safe_name = _sanitize_name(name)
    if not code:
        return {"status": "error", "error": "code is required (6-digit TOTP)."}
    if not _totp_enrolled(safe_name):
        return {"status": "error",
                "error": f"Profile '{safe_name}' has no TOTP enrolled.",
                "hint": "Enroll from an authenticated session (identify_totp_enroll)."}
    if sc.principal and sc.principal != safe_name:
        return {"status": "mismatch",
                "error": f"Session already bound to '{sc.principal}'; cannot rebind to '{safe_name}'.",
                "hint": "Start a fresh MCP session, then identify + verify."}
    res = _totp_check(safe_name, code)
    if not res.get("ok"):
        _totp_audit("verify_fail", safe_name, {"reason": res.get("reason")})
        out = {"status": "totp_invalid", "error": res.get("reason")}
        if res.get("reason") == "locked":
            out["retry_after"] = res.get("retry_after")
        return out
    if sc.principal != safe_name:
        session_store_inst.bind_principal(sc.session_key, safe_name, "identify")
        sc = SessionContext(
            session_key=sc.session_key, transport=sc.transport,
            principal=safe_name, principal_src="identify", caller=None,
        )
        _session_ctx.set(sc)
    try:
        session_store_inst.delete_state(sc.session_key, TOTP_PENDING_NS, TOTP_PENDING_KEY)
    except Exception:  # noqa: BLE001
        pass
    _totp_audit("verify_ok", safe_name, {"via": "identify_verify_totp"})
    # Activate the saved active connection (best-effort), mirroring identify_with_token.
    activation = None
    conns = _load_user_connections(safe_name)
    active = _load_user_active(safe_name)
    alias = (active or {}).get("alias")
    c = (conns or {}).get(alias) if alias else None
    if c and not SINGLE_CONNECTION and all(c.get(k) for k in ("url", "db", "user")):
        try:
            conn = OdooConnection(
                alias="default", url=c["url"], db=c["db"], username=c["user"],
                api_key=c.get("api_key", ""), password=c.get("password", ""),
                protocol=c.get("protocol", "xmlrpc"),
            )
            uid = conn.authenticate()
            session_runtime.set_conn(sc.session_key, conn)
            session_store_inst.set_state(sc.session_key, "connection", "active", {
                "source": "totp_identify", "user": safe_name, "alias": alias,
            })
            _save_user_active(safe_name, {"alias": alias, **c})
            activation = {"alias": alias, "uid": uid, "url": c["url"]}
        except Exception as e:  # noqa: BLE001
            activation = {"alias": alias, "error": str(e),
                          "hint": "Principal bound; Odoo activation failed — refresh the api_key."}
    return {"status": "identified", "principal": safe_name,
            "principal_src": "identify", "bound_via": "totp",
            "connection": alias, "activation": activation,
            "note": "Second factor verified. Session bound; Telegram + Odoo now resolve to it."}


def _session_link_handle(name: str, arguments: dict | None,
                         principal: str | None) -> dict:
    arguments = arguments or {}
    if not principal:
        return {"error": "no_identity",
                "hint": "Authenticate (unified-auth) before managing session links."}
    is_admin = principal in _admin_principals()

    if name == "session_link_provision":
        conn = (arguments.get("connection") or "").strip()
        req_principal = (arguments.get("principal") or "").strip()
        if req_principal and req_principal != principal and not is_admin:
            return {"error": "denied", "reason": "not_admin_principal",
                    "hint": "Only admins may provision links for another principal."}
        target = req_principal or principal
        if not conn:
            return {"error": "connection_required"}
        conns = _load_user_connections(target)
        if conn not in (conns or {}):
            return {"error": "unknown_connection", "connection": conn,
                    "available": sorted((conns or {}).keys())}
        c = conns[conn]
        if not all(c.get(k) for k in ("url", "db", "user", "api_key")):
            return {"error": "connection_incomplete", "connection": conn,
                    "hint": "The bound connection needs url, db, user and api_key."}
        ttl_days = arguments.get("ttl_days")
        expires_at = None
        if ttl_days:
            try:
                expires_at = _auth_time.time() + float(ttl_days) * 86400.0
            except (TypeError, ValueError):
                return {"error": "bad_ttl_days"}
        token = _secrets_mod.token_urlsafe(32)
        th = _session_link_token_hash(token)
        link_id = "lnk_" + _secrets_mod.token_hex(4)
        with _session_links_lock:
            links = _load_session_links()
            links[th] = {"id": link_id, "principal": target, "connection": conn,
                         "label": (arguments.get("label") or ""),
                         "created_at": _auth_time.time(), "created_by": principal,
                         "expires_at": expires_at, "use_count": 0, "last_used": None}
            _save_session_links(links)
        _session_link_audit("provision", link_id, target,
                            {"by": principal, "connection": conn})
        return {"ok": True, "id": link_id, "principal": target, "connection": conn,
                "url": f"{_session_link_public_base()}/l/{token}/mcp",
                "expires_at": expires_at,
                "note": ("Store this URL now — the token is shown ONCE and cannot be "
                         "recovered. It grants this principal's access; treat it as a "
                         "secret. Revoke or rotate with session_link_revoke / "
                         "session_link_rotate.")}

    if name == "session_link_list":
        with _session_links_lock:
            links = _load_session_links()
        out = []
        for _th, e in links.items():
            if not is_admin and e.get("principal") != principal:
                continue
            out.append({k: e.get(k) for k in (
                "id", "principal", "connection", "label", "created_at",
                "created_by", "expires_at", "use_count", "last_used")})
        out.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
        return {"count": len(out), "links": out}

    if name == "session_link_revoke":
        link_id = (arguments.get("id") or "").strip()
        with _session_links_lock:
            links = _load_session_links()
            th, e = _session_link_find_by_id(links, link_id)
            if not e:
                return {"error": "not_found", "id": link_id}
            if not is_admin and e.get("principal") != principal:
                return {"error": "denied", "reason": "not_owner"}
            del links[th]
            _save_session_links(links)
        _session_link_audit("revoke", link_id, e.get("principal"), {"by": principal})
        return {"ok": True, "revoked": link_id}

    if name == "session_link_rotate":
        link_id = (arguments.get("id") or "").strip()
        with _session_links_lock:
            links = _load_session_links()
            th, e = _session_link_find_by_id(links, link_id)
            if not e:
                return {"error": "not_found", "id": link_id}
            if not is_admin and e.get("principal") != principal:
                return {"error": "denied", "reason": "not_owner"}
            token = _secrets_mod.token_urlsafe(32)
            new_th = _session_link_token_hash(token)
            del links[th]
            e["use_count"] = 0
            e["last_used"] = None
            e["rotated_at"] = _auth_time.time()
            links[new_th] = e
            _save_session_links(links)
        _session_link_audit("rotate", link_id, e.get("principal"), {"by": principal})
        return {"ok": True, "id": link_id,
                "url": f"{_session_link_public_base()}/l/{token}/mcp",
                "note": "New URL — the previous one is now invalid. Shown once."}

    return {"error": "unknown_tool", "tool": name}


# ─── Memory storage helpers ─────────────────────────────────

MEMORY_DIR = os.path.join(DATA_DIR, "memory")


def _memory_shared_dir(create: bool = False) -> str:
    d = os.path.join(MEMORY_DIR, "shared")
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _memory_user_dir(user_name: str, create: bool = False) -> str:
    safe = _sanitize_name(user_name)
    d = os.path.join(MEMORY_DIR, "users", safe)
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _memory_licensed_dir(tenant_code: str, create: bool = False) -> str:
    """Per-tenant licensed memory store.

    Files here come from purchased `ai.billing.memory.pack` records
    deployed via the admin API. Visible only to callers resolving to the
    same tenant_code.
    """
    safe = _sanitize_name(tenant_code)
    d = os.path.join(MEMORY_DIR, "licensed", safe)
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _memory_list_files(directory: str) -> list[dict]:
    """List .md files in a directory with metadata."""
    results = []
    if not os.path.isdir(directory):
        return results
    for fname in sorted(os.listdir(directory)):
        if not fname.endswith(".md"):
            continue
        fpath = os.path.join(directory, fname)
        stat = os.stat(fpath)
        # Read frontmatter for description
        description = ""
        mem_type = ""
        with open(fpath, "r", encoding="utf-8") as f:
            content = f.read(2048)
            if content.startswith("---"):
                end = content.find("---", 3)
                if end > 0:
                    fm = content[3:end]
                    for line in fm.strip().splitlines():
                        if line.startswith("description:"):
                            description = line.split(":", 1)[1].strip()
                        elif line.startswith("type:"):
                            mem_type = line.split(":", 1)[1].strip()
        results.append({
            "filename": fname,
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            "description": description,
            "type": mem_type,
        })
    return results


# ─── Tool Definitions ──────────────────────────────────────

TOOLS = [
    # ── Connection management ──
    Tool(
        name="odoo_connect",
        description=(
            "Add/update an Odoo connection. Auth via password or API key. "
            "Protocol: xmlrpc (Odoo 8+) or jsonrpc (Odoo 14+)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "description": "Connection name (e.g. 'production', 'staging')", "default": "default"},
                "url": {"type": "string", "description": "Odoo URL (e.g. http://localhost:8069)"},
                "db": {"type": "string", "description": "Database name"},
                "username": {"type": "string", "description": "Login username"},
                "password": {"type": "string", "description": "Password (or leave empty if using api_key)", "default": ""},
                "api_key": {"type": "string", "description": "API key (Odoo 14+, alternative to password)", "default": ""},
                "protocol": {"type": "string", "enum": ["xmlrpc", "jsonrpc"], "default": "xmlrpc"},
                "verify_ssl": {
                    "type": "boolean",
                    "description": (
                        "True = standard CA verification (default). "
                        "False = allow self-signed. On first use the peer "
                        "cert is fetched and pinned under "
                        "/data/ssl_certs/<alias>.pem for subsequent calls "
                        "(trust-on-first-use). Set False for on-prem clients "
                        "with private CA or self-issued certs."
                    ),
                    "default": True,
                },
            },
            "required": ["url", "db", "username"],
        },
    ),
    Tool(
        name="odoo_cert_info",
        description=(
            "Return the pinned SSL certificate details (issuer, subject, "
            "notAfter, fingerprint) for a connection. Useful to verify which "
            "self-signed cert MCP has trusted. Requires verify_ssl=False on "
            "the connection."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "default": "default"},
            },
        },
    ),
    Tool(
        name="odoo_cert_refresh",
        description=(
            "Re-fetch the peer SSL certificate for a connection and overwrite "
            "the pinned copy. Use after the server's self-signed cert was "
            "rotated. Fails if the connection has verify_ssl=True (standard "
            "CA verification does not need pinning)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "default": "default"},
            },
        },
    ),
    Tool(
        name="odoo_disconnect",
        description="Remove an Odoo connection.",
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "default": "default"},
            },
        },
    ),
    Tool(
        name="odoo_connections",
        description="List all configured Odoo connections.",
        inputSchema={"type": "object", "properties": {}},
    ),
    # ── Introspection ──
    Tool(
        name="odoo_list_models",
        description="List available Odoo models (ir.model). Optionally filter by name pattern.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "pattern": {"type": "string", "description": "Filter by model name (e.g. 'sale', 'account')", "default": ""},
                "limit": {"type": "integer", "default": 100},
            },
        },
    ),
    Tool(
        name="odoo_fields_get",
        description="Get field definitions for an Odoo model. Returns field names, types, labels, and attributes.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name (e.g. 'res.partner')"},
                "attributes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Field attributes to return (e.g. ['string', 'type', 'required', 'relation'])",
                    "default": ["string", "type", "required", "readonly", "relation"],
                },
            },
            "required": ["model"],
        },
    ),
    # ── CRUD ──
    Tool(
        name="odoo_search",
        description="Search for record IDs matching a domain filter.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name"},
                "domain": {
                    "type": "array",
                    "description": "Odoo domain filter (e.g. [['is_company','=',true]])",
                    "default": [],
                },
                "limit": {"type": "integer", "default": 80},
                "offset": {"type": "integer", "default": 0},
                "order": {"type": "string", "description": "Sort order (e.g. 'name asc, id desc')", "default": ""},
            },
            "required": ["model"],
        },
    ),
    Tool(
        name="odoo_read",
        description="Read specific records by IDs.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "ids": {"type": "array", "items": {"type": "integer"}, "description": "Record IDs to read"},
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Fields to return (empty = all)",
                    "default": [],
                },
            },
            "required": ["model", "ids"],
        },
    ),
    Tool(
        name="odoo_search_read",
        description="Search and read records in one call. Most common operation.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "domain": {"type": "array", "default": []},
                "fields": {"type": "array", "items": {"type": "string"}, "default": []},
                "limit": {"type": "integer", "default": 80},
                "offset": {"type": "integer", "default": 0},
                "order": {"type": "string", "default": ""},
            },
            "required": ["model"],
        },
    ),
    Tool(
        name="odoo_search_count",
        description="Count records matching a domain.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "domain": {"type": "array", "default": []},
            },
            "required": ["model"],
        },
    ),
    Tool(
        name="odoo_create",
        description="Create one or more records. Returns list of new IDs.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "values": {
                    "type": ["object", "array"],
                    "description": "Field values dict, or list of dicts for batch create",
                },
            },
            "required": ["model", "values"],
        },
    ),
    Tool(
        name="odoo_write",
        description="Update existing records.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "ids": {"type": "array", "items": {"type": "integer"}},
                "values": {"type": "object", "description": "Field values to update"},
            },
            "required": ["model", "ids", "values"],
        },
    ),
    Tool(
        name="odoo_unlink",
        description="Delete records by IDs.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["model", "ids"],
        },
    ),
    # ── Generic execute ──
    Tool(
        name="odoo_execute",
        description=(
            "Execute any model method via execute_kw. "
            "Use for workflow actions (action_confirm, action_done), "
            "custom methods, or anything not covered by CRUD tools."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "method": {"type": "string", "description": "Method name (e.g. 'action_confirm', 'button_validate')"},
                "args": {"type": "array", "description": "Positional arguments", "default": []},
                "kwargs": {"type": "object", "description": "Keyword arguments", "default": {}},
            },
            "required": ["model", "method"],
        },
    ),
    # ── Message Post ──
    Tool(
        name="odoo_message_post",
        description=(
            "Post a message or internal note on any Odoo record (chatter). "
            "Body supports Markdown formatting (headers, bold, italic, tables, "
            "code blocks) — automatically converted to HTML. "
            "Use message_type='note' for internal notes (employees only) "
            "or 'comment' for public messages (visible to followers)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name (e.g. 'sale.order')"},
                "res_id": {"type": "integer", "description": "Record ID to post on"},
                "body": {"type": "string", "description": "Message body in Markdown format"},
                "message_type": {
                    "type": "string",
                    "enum": ["note", "comment"],
                    "default": "note",
                    "description": "note = internal (employees only), comment = public (all followers)",
                },
                "subject": {"type": "string", "description": "Message subject (optional)"},
                "partner_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Partner IDs to notify (optional)",
                },
                "attachment_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Existing ir.attachment IDs to attach (optional)",
                },
            },
            "required": ["model", "res_id", "body"],
        },
    ),
    # ── Attachment Upload ──
    Tool(
        name="odoo_attachment_upload",
        description=(
            "Upload a file as an ir.attachment on an Odoo record. "
            "Returns the attachment ID which can be used with odoo_message_post "
            "(attachment_ids parameter) or linked to any record."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name (e.g. 'sale.order')"},
                "res_id": {"type": "integer", "description": "Record ID to attach to"},
                "filename": {"type": "string", "description": "File name (e.g. 'report.pdf')"},
                "content_base64": {"type": "string", "description": "Base64-encoded file content"},
                "mimetype": {"type": "string", "description": "MIME type (optional, auto-detected)"},
            },
            "required": ["model", "res_id", "filename", "content_base64"],
        },
    ),
    Tool(
        name="odoo_attachment_download",
        description=(
            "Download an ir.attachment from Odoo by ID. "
            "Returns filename, mimetype, size, and base64-encoded content."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "attachment_id": {"type": "integer", "description": "ir.attachment record ID"},
                "save_path": {
                    "type": "string", "default": "",
                    "description": "Optional local path to save the file (instead of returning base64)",
                },
            },
            "required": ["attachment_id"],
        },
    ),
    # ── Module inspector ──
    Tool(
        name="odoo_module_info",
        description=(
            "Get detailed information about an Odoo module: Odoo RPC state + "
            "filesystem locations (OCA, EE, custom repos). Shows where the module "
            "physically exists, its manifest, dependencies, and installation status."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "module": {"type": "string", "description": "Technical module name (e.g. 'account_asset')"},
            },
            "required": ["module"],
        },
    ),
    # ── Translations (multi-language field writes / reads) ──
    Tool(
        name="odoo_list_translatable_fields",
        description=(
            "List all translatable fields on an Odoo model. Returns per-field: "
            "translate type ('simple' for translate=True, 'html' for html_translate, "
            "'xml' for xml_translate, 'callable' for other), field type, label, help. "
            "Use this to discover which fields on blog.post, product.template, "
            "website.page, res.partner, etc. can be translated."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name (e.g. 'blog.post', 'product.template')"},
            },
            "required": ["model"],
        },
    ),
    Tool(
        name="odoo_get_field_translations",
        description=(
            "Read current translations for a translatable field on a record. "
            "For simple translate=True fields returns {lang: value}. "
            "For html_translate/xml_translate fields returns {lang: {term: value}}. "
            "Auto-detects the translate type via fields_get. Works on blog.post.content, "
            "blog.post.name, product.template.website_description, ir.ui.view.arch_db, "
            "any res.partner.name with translate=True, etc."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer", "description": "Record ID"},
                "field_name": {"type": "string"},
            },
            "required": ["model", "res_id", "field_name"],
        },
    ),
    Tool(
        name="odoo_translate_field",
        description=(
            "Write translations for a simple translate=True field (Char/Text/Selection). "
            "Use for: blog.post.name/subtitle/teaser, product.template.name, "
            "res.partner.name, account.account.tag.name — any short/plain field. "
            "Format: translations = {lang_code: value, ...}. Pass value=null/'' to "
            "remove a language's translation (falls back to source_lang). "
            "Errors if field.translate is not True (use odoo_translate_html for HTML). "
            "Auto-detects Odoo version: v16+ uses update_field_translations() native API, "
            "older falls back to ir.translation."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer"},
                "field_name": {"type": "string"},
                "translations": {
                    "type": "object",
                    "description": "Map of language code to new value: {'en_US': 'Name', 'bg_BG': 'Име', 'de_DE': 'Name'}. Supports null/empty to clear.",
                    "additionalProperties": {"type": ["string", "null"]},
                },
                "source_lang": {
                    "type": "string",
                    "description": "Source language for fallback (default 'en_US')",
                    "default": "en_US",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "If true, only validates and reports what would change without writing",
                    "default": False,
                },
                "mark_identical_as_translated": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "When True (default), a value that equals the source gets "
                        "a U+200B (zero-width-space) prefix so Odoo keeps it as an "
                        "explicit 'translated, kept identical' entry (avoids the "
                        "'untranslated' flag in the website editor)."
                    ),
                },
            },
            "required": ["model", "res_id", "field_name", "translations"],
        },
    ),
    Tool(
        name="odoo_translate_html",
        description=(
            "Write/read translations for translate=html_translate / translate=xml_translate "
            "fields. Use for: blog.post.content, product.template.website_description, "
            "hr.job.description, ir.ui.view.arch_db (covers website.page), "
            "website.menu.mega_menu_content, event.track.description, "
            "forum.forum.guidelines, res.partner.website_description. "
            "Three modes: "
            "(a) mode='extract' — READ-ONLY. translations arg ignored. Returns the list "
            "    of translatable terms that Odoo's html_translate engine extracts from "
            "    source_lang. Each term is an HTML-serialised translatable block "
            "    (preserves inline tags like <strong>). Use this to see what must be "
            "    translated before writing. "
            "(b) mode='terms' — translations = {lang: {source_term: translated_term, ...}} "
            "    Direct term map. Terms must match exactly those from mode='extract'. "
            "    Calls update_field_translations() with JSONB payload. "
            "(c) mode='replace' — translations = {lang: full_html_string}. "
            "    The tool writes each language's HTML through Odoo's native ORM with "
            "    {'lang': <code>} context. Odoo's html_translate engine aligns terms "
            "    automatically — no manual term extraction required. This is what "
            "    Odoo's Website editor does internally. "
            "Errors if field.translate is not callable. Requires Odoo 16+."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer"},
                "field_name": {"type": "string"},
                "translations": {
                    "type": "object",
                    "description": "Either {lang: {term: translation}} (mode='terms') or {lang: 'full html'} (mode='replace'). Ignored for mode='extract'.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["extract", "terms", "replace"],
                    "default": "terms",
                },
                "source_lang": {
                    "type": "string",
                    "default": "en_US",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                },
                "mark_identical_as_translated": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "When True (default), terms whose target-lang value equals "
                        "the source get prefixed with U+200B (zero-width-space) so "
                        "Odoo stores them as explicit 'translated, kept identical' "
                        "entries. Otherwise Odoo dedups them as 'untranslated', "
                        "which flags technical terms (URLs, brand names, code) as "
                        "needing translation in the website editor."
                    ),
                },
            },
            "required": ["model", "res_id", "field_name"],
        },
    ),
    # ── Website Snippets (widget + snippet management) ──
    Tool(
        name="odoo_website_list_snippets",
        description=(
            "List available Odoo website snippet templates (ir.ui.view records with "
            "key matching 'website.s_*' or similar). Returns per-snippet: key, name, "
            "module, category (structure|content|dynamic|effect|unknown), preview. "
            "Use this to discover what snippets can be added to a page. "
            "Categories inferred from snippet key patterns and modules."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "category": {
                    "type": "string",
                    "description": "Filter by category: structure, content, dynamic, effect.",
                },
                "module": {
                    "type": "string",
                    "description": "Filter by module (e.g. 'website', 'website_blog', 'website_sale').",
                },
                "search": {
                    "type": "string",
                    "description": "Substring match on key or name (e.g. 'cta', 'text_block').",
                },
                "limit": {"type": "integer", "default": 200},
            },
        },
    ),
    Tool(
        name="odoo_website_list_page_snippets",
        description=(
            "List snippets currently embedded in a target HTML field. Target can be "
            "a blog.post (field=content), website.page (field=arch_db via view_id), "
            "product.template (field=website_description), or any HTML field. "
            "Parses the HTML with lxml, finds all elements bearing a data-snippet "
            "attribute. Returns per-snippet: index, data_snippet, data_name, xpath, "
            "text_preview, has_background (detects url() in style), background_url."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer"},
                "field_name": {"type": "string", "description": "HTML field (e.g. 'content', 'arch_db', 'website_description')"},
                "lang": {"type": "string", "description": "Read lang context (default: current user lang)"},
            },
            "required": ["model", "res_id", "field_name"],
        },
    ),
    Tool(
        name="odoo_website_add_snippet",
        description=(
            "Insert a snippet into a target HTML field. Fetches the snippet template "
            "from ir.ui.view by key, extracts its root HTML element, applies optional "
            "substitutions (text/attr/src changes before insertion), and places it "
            "at the specified position relative to an anchor. "
            "Positions: 'end' (after last element), 'begin' (before first), "
            "'after' (after anchor_xpath), 'before' (before anchor_xpath), "
            "'replace' (replace anchor_xpath). "
            "Substitutions format: {'relative_xpath': value} for text; "
            "{'relative_xpath/@attr': value} for attribute; "
            "{'relative_xpath/@style:background-image': 'url(...)'} for CSS property; "
            "{'relative_xpath/@src': 'https://...'} for image URL."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer"},
                "field_name": {"type": "string"},
                "snippet_key": {"type": "string", "description": "Snippet template key (e.g. 'website.s_text_block', 'website.s_cta_card')"},
                "position": {
                    "type": "string",
                    "enum": ["end", "begin", "after", "before", "replace"],
                    "default": "end",
                },
                "anchor_xpath": {
                    "type": "string",
                    "description": "Required for position in (after, before, replace). Xpath to the anchor element in target.",
                },
                "substitutions": {
                    "type": "object",
                    "description": "Map of relative xpath → value for pre-insertion customisation.",
                },
                "lang": {"type": "string", "description": "Lang context for write (default: en_US)"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["model", "res_id", "field_name", "snippet_key"],
        },
    ),
    Tool(
        name="odoo_website_update_snippet",
        description=(
            "Update an existing snippet on a target HTML field. Locates the snippet "
            "via snippet_xpath (absolute in target), applies substitutions to its "
            "descendants via relative xpaths, and writes back. "
            "Common use cases: swap background image, change H1/H2 text, update "
            "CTA button text+href, change card content. "
            "Substitution syntax identical to odoo_website_add_snippet."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer"},
                "field_name": {"type": "string"},
                "snippet_xpath": {
                    "type": "string",
                    "description": "Xpath to snippet root element in target (e.g. '//section[@data-snippet=\"s_text_block\"][1]')",
                },
                "substitutions": {"type": "object"},
                "lang": {"type": "string", "default": "en_US"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["model", "res_id", "field_name", "snippet_xpath", "substitutions"],
        },
    ),
    Tool(
        name="odoo_website_remove_snippet",
        description=(
            "Remove a snippet block from a target HTML field. Locates via snippet_xpath "
            "(absolute). Writes back the reduced HTML."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "res_id": {"type": "integer"},
                "field_name": {"type": "string"},
                "snippet_xpath": {"type": "string"},
                "lang": {"type": "string", "default": "en_US"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["model", "res_id", "field_name", "snippet_xpath"],
        },
    ),
    # ── Web Session (cookie-based HTTP access) ──
    Tool(
        name="odoo_web_login",
        description=(
            "Login to Odoo web interface with user/password. Creates a persistent "
            "cookie session for accessing web controllers, exports, reports, and "
            "any frontend URL. Session is reused until logout or expiry."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "url": {"type": "string", "description": "Odoo URL (default: from connection)"},
                "db": {"type": "string", "description": "Database (default: from connection)"},
                "login": {"type": "string", "description": "Username/email"},
                "password": {"type": "string", "description": "Password or API key"},
            },
        },
    ),
    Tool(
        name="odoo_web_call",
        description=(
            "Call any Odoo model method via web session (JSON-RPC /web/dataset/call_kw). "
            "Works like odoo_execute but uses cookie session instead of XML-RPC."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name"},
                "method": {"type": "string", "description": "Method name"},
                "args": {"type": "array", "default": []},
                "kwargs": {"type": "object", "default": {}},
            },
            "required": ["model", "method"],
        },
    ),
    Tool(
        name="odoo_web_read",
        description=(
            "Search and read records via web session (frontend web_search_read format). "
            "Supports field specification, domain, limit, offset, order."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name"},
                "domain": {"type": "array", "default": []},
                "fields": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 80},
                "offset": {"type": "integer", "default": 0},
                "order": {"type": "string", "default": ""},
            },
            "required": ["model", "fields"],
        },
    ),
    Tool(
        name="odoo_web_export",
        description="Export records to structured data via web session (Odoo export_data).",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name"},
                "domain": {"type": "array", "default": []},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Field paths (e.g. 'partner_id/name')"},
                "import_compat": {"type": "boolean", "default": False},
            },
            "required": ["model", "fields"],
        },
    ),
    Tool(
        name="odoo_web_report",
        description="Download PDF report via web session. Returns base64-encoded PDF.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "report_name": {"type": "string", "description": "Report technical name"},
                "ids": {"type": "array", "items": {"type": "integer"}},
                "save_path": {"type": "string", "default": "", "description": "Save to file instead of returning base64"},
            },
            "required": ["report_name", "ids"],
        },
    ),
    Tool(
        name="odoo_web_request",
        description=(
            "Raw HTTP request to any Odoo controller URL via web session. "
            "Access frontend pages, custom controllers, website routes, etc."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "path": {"type": "string", "description": "URL path (e.g. '/shop/cart', '/my/invoices')"},
                "method": {"type": "string", "enum": ["GET", "POST"], "default": "GET"},
                "data": {"type": "object", "default": {}, "description": "POST body (JSON)"},
                "params": {"type": "object", "default": {}, "description": "Query params"},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="odoo_web_logout",
        description="Destroy web session and logout.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
            },
        },
    ),
    # ── Public Access (web session controller routes) ──
    Tool(
        name="public_access_export_xlsx",
        description="Export Odoo list data as XLSX file via web session. Returns base64.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name (e.g. 'sale.order')"},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Field names to export"},
                "domain": {"type": "array", "default": [], "description": "Search domain"},
                "import_compat": {"type": "boolean", "default": False},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["model", "fields"],
        },
    ),
    Tool(
        name="public_access_export_csv",
        description="Export Odoo list data as CSV via web session.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}},
                "domain": {"type": "array", "default": []},
                "import_compat": {"type": "boolean", "default": False},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["model", "fields"],
        },
    ),
    Tool(
        name="public_access_report_pdf",
        description="Download PDF report via web session. Route: /report/pdf/{report_name}/{doc_ids}.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "report_name": {"type": "string", "description": "Technical report name (e.g. 'account.report_invoice')"},
                "ids": {"type": "array", "items": {"type": "integer"}},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["report_name", "ids"],
        },
    ),
    Tool(
        name="public_access_report_html",
        description="Render report as HTML via web session.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "report_name": {"type": "string"},
                "ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["report_name", "ids"],
        },
    ),
    Tool(
        name="public_access_download",
        description="Download attachment/binary content by ID via /web/content/{id}. Public route.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "content_id": {"type": "integer", "description": "Attachment ID"},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["content_id"],
        },
    ),
    Tool(
        name="public_access_image",
        description="Download image field from record via /web/image/{model}/{id}/{field}.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string"},
                "record_id": {"type": "integer"},
                "field": {"type": "string", "default": "image_1920"},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["model", "record_id"],
        },
    ),
    Tool(
        name="public_access_barcode",
        description="Generate barcode image via /report/barcode/{type}/{value}.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "barcode_type": {"type": "string", "enum": ["Code128", "QR", "EAN13", "EAN8", "UPC-A", "Code39"], "default": "Code128"},
                "value": {"type": "string", "description": "Barcode value"},
                "width": {"type": "integer", "default": 600},
                "height": {"type": "integer", "default": 100},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["value"],
        },
    ),
    Tool(
        name="public_access_portal_home",
        description="Get portal home page content via web session (/my/home).",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
            },
        },
    ),
    Tool(
        name="public_access_portal_invoices",
        description="Get list of portal invoices (/my/invoices). Returns HTML page content.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "page": {"type": "integer", "default": 1},
            },
        },
    ),
    Tool(
        name="public_access_portal_orders",
        description="Get list of portal sale orders (/my/orders). Returns HTML page content.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "page": {"type": "integer", "default": 1},
            },
        },
    ),
    Tool(
        name="public_access_portal_purchases",
        description="Get list of portal purchase orders (/my/purchase).",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "page": {"type": "integer", "default": 1},
            },
        },
    ),
    Tool(
        name="public_access_portal_tickets",
        description="Get list of portal helpdesk tickets (/my/tickets).",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "page": {"type": "integer", "default": 1},
            },
        },
    ),
    Tool(
        name="public_access_report_xlsx",
        description="Download XLSX report via OCA reporting-engine (/report/xlsx/{name}/{ids}).",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "report_name": {"type": "string"},
                "ids": {"type": "array", "items": {"type": "integer"}},
                "save_path": {"type": "string", "default": ""},
            },
            "required": ["report_name", "ids"],
        },
    ),
    Tool(
        name="public_access_shop",
        description="Get website shop product listing (/shop). Returns HTML.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "page": {"type": "integer", "default": 1},
                "search": {"type": "string", "default": ""},
            },
        },
    ),
    Tool(
        name="public_access_sitemap",
        description="Download sitemap.xml from Odoo website.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
            },
        },
    ),
    # ── Report ──
    Tool(
        name="odoo_report",
        description="Generate a PDF report for records. Returns base64-encoded PDF.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "report_name": {"type": "string", "description": "Report technical name (e.g. 'account.report_invoice')"},
                "ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["report_name", "ids"],
        },
    ),
    # ── Server info ──
    Tool(
        name="odoo_version",
        description="Get Odoo server version info.",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
            },
        },
    ),
    # ── View Refresh (push notification to Odoo browser tab) ──
    Tool(
        name="odoo_refresh",
        description=(
            "Send a refresh notification to the user's Odoo browser tab. "
            "Call this after creating, updating, or deleting records so the "
            "user's list/form/kanban view reloads automatically. "
            "Requires l10n_bg_claude_terminal module installed on the Odoo instance."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {
                    "type": "string",
                    "description": "Model name to refresh (e.g. 'sale.order'). Empty = refresh any view.",
                },
                "res_id": {
                    "type": "integer",
                    "description": "Specific record ID (0 = refresh all records in the view).",
                    "default": 0,
                },
            },
        },
    ),
    # ── Fiscal Position Configuration (l10n_bg_tax_admin) ──
    Tool(
        name="odoo_fp_list",
        description=(
            "List fiscal positions with tax action map summary (l10n_bg_tax_admin). "
            "Shows position name, auto_apply, country, company, and action mapping count."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "company_id": {"type": "integer", "description": "Filter by company ID"},
                "country_id": {"type": "integer", "description": "Filter by country ID"},
                "name": {"type": "string", "description": "Filter by name (ilike)"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    ),
    Tool(
        name="odoo_fp_details",
        description=(
            "Get detailed fiscal position with all tax action map entries (l10n_bg_tax_admin). "
            "Returns position info plus full action mappings: move types, BG move types, "
            "VAT types, document types, narrations, replacement rules, etc."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "position_id": {"type": "integer", "description": "Fiscal position ID"},
            },
            "required": ["position_id"],
        },
    ),
    Tool(
        name="odoo_fp_configure",
        description=(
            "Add or update a tax action map entry for a fiscal position (l10n_bg_tax_admin). "
            "Provide action_id to update existing entry, or position_id to create new. "
            "Use odoo_fp_types for available selection values."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "action_id": {"type": "integer", "description": "Existing action entry ID (for update). Omit to create."},
                "position_id": {"type": "integer", "description": "Fiscal position ID (required for create)"},
                "move_type": {
                    "type": "string",
                    "enum": ["entry", "out_invoice", "out_refund", "in_invoice", "in_refund", "out_receipt", "in_receipt"],
                    "description": "Type of move",
                },
                "l10n_bg_move_type": {
                    "type": "string",
                    "enum": ["standard", "customs", "invoice_customs", "private", "protocol"],
                    "description": "Bulgarian move type",
                },
                "l10n_bg_type_vat": {
                    "type": "string",
                    "description": "VAT type code (use odoo_fp_types for values)",
                },
                "l10n_bg_document_type": {
                    "type": "string",
                    "description": "Document type code (use odoo_fp_types for values)",
                },
                "l10n_bg_narration": {
                    "type": "string",
                    "description": "Narration for audit report (required for create)",
                },
                "dest_move_type": {
                    "type": "string",
                    "enum": ["entry", "out_invoice", "out_refund", "in_invoice", "in_refund", "out_receipt", "in_receipt"],
                    "description": "Replacement move type for auto-generated documents",
                },
                "position_dest_id": {"type": "integer", "description": "Replacement fiscal position ID"},
                "account_id": {"type": "integer", "description": "Account ID for base amount of tax"},
                "partner_id": {"type": "integer", "description": "Partner ID for generated tax lines"},
                "factor_percent": {"type": "number", "description": "Factor percentage (default 100)"},
            },
        },
    ),
    Tool(
        name="odoo_fp_remove_action",
        description="Remove a tax action map entry from a fiscal position (l10n_bg_tax_admin).",
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "action_id": {"type": "integer", "description": "Tax action map entry ID to remove"},
            },
            "required": ["action_id"],
        },
    ),
    Tool(
        name="odoo_fp_types",
        description=(
            "Get available selection values for fiscal position configuration (l10n_bg_tax_admin). "
            "Returns move_types, bg_move_types, doc_types, and type_vat. "
            "Use as reference when calling odoo_fp_configure. "
            "Set live=true to fetch current values from Odoo instead of cached."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "live": {"type": "boolean", "description": "Fetch from Odoo fields_get instead of cached values", "default": False},
            },
        },
    ),
    # ── Stock Operations (BG workflows) ──
    Tool(
        name="odoo_stock_product_flip_to_storable",
        description=(
            "Flip a product from consumable (is_storable=false) to storable (is_storable=true) "
            "when the product ALREADY has stock.move records. Bypasses Odoo's ORM constraint "
            "'You can not change the inventory tracking of a product that was already used' via "
            "raw SQL in an ir.actions.server. Then inserts a stock.quant DIRECTLY (not through an "
            "inventory adjustment wizard) so no duplicate SVL is created — existing SVLs stay intact. "
            "Use when a GRN/bill was recorded for a product that was mistakenly set as consu. "
            "ALWAYS use dry_run=true first to preview impact. Returns full pre/post snapshot."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "product_id": {"type": "integer", "description": "product.product ID to flip"},
                "location_id": {"type": "integer", "description": "stock.location ID where the quant will be created (usually GRN destination)"},
                "quantity": {"type": "number", "description": "Quantity to set as on-hand (must match existing SVL remaining_qty for consistency)"},
                "company_id": {"type": "integer", "description": "Company ID — scope of the operation"},
                "in_date": {"type": "string", "description": "ISO datetime for stock.quant.in_date (e.g. '2026-04-20 14:40:34'). Should match GRN date."},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview actions (no writes). Set false to execute."},
            },
            "required": ["product_id", "location_id", "quantity", "company_id", "in_date"],
        },
    ),
    Tool(
        name="odoo_translate_context_aware",
        description=(
            "Translate Odoo records using Claude with rich domain context for natural, "
            "fluent results (not literal). AUTO-DETECTS field kind and handles both: "
            "(1) simple char/text fields (e.g. ir.ui.menu.name, account.account.name) → "
            "batch translate via update_field_translations; "
            "(2) HTML/XML fields (e.g. ir.ui.view.arch_db, website.page, "
            "product.template.website_description) → extracts canonical terms via "
            "get_field_translations, translates each term preserving inline HTML tags "
            "(<strong>, <a>, <span>...), writes back in terms mode. "
            "Context to LLM: Odoo model, parent chain for menus, existing translations, "
            "user-supplied domain hint, field kind (simple/html/xml). "
            "Requires Odoo 16+. Requires ANTHROPIC_API_KEY env var (per-tenant override: "
            "ANTHROPIC_API_KEY_<TENANT>). Recommended models: "
            "'claude-haiku-4-5' (menu labels, fast), 'claude-sonnet-4-6' (balanced, "
            "website pages), 'claude-opus-4-7' (complex legal/accounting terminology). "
            "ALWAYS use dry_run=true first to review proposals."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Odoo model (e.g. 'ir.ui.menu', 'account.account', 'product.template')"},
                "ids": {"type": "array", "items": {"type": "integer"}, "description": "Record IDs to translate"},
                "field_names": {"type": "array", "items": {"type": "string"}, "default": ["name"], "description": "Translatable fields (default: ['name'])"},
                "target_lang": {"type": "string", "description": "Target language code (e.g. 'bg_BG', 'de_DE')"},
                "source_lang": {"type": "string", "default": "en_US", "description": "Source language (usually 'en_US')"},
                "context_hint": {"type": "string", "default": "", "description": "Free-form domain hint ('accounting terms', 'manufacturing', 'Bulgarian NRA terminology', etc.)"},
                "claude_model": {"type": "string", "default": "claude-haiku-4-5", "description": "Claude model ID"},
                "max_tokens": {"type": "integer", "default": 4000},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview (no writes)."},
            },
            "required": ["model", "ids", "target_lang"],
        },
    ),
    Tool(
        name="odoo_stock_mo_delete_draft",
        description=(
            "Safely DELETE a draft or cancelled mrp.production with cascade (raw stock.moves, "
            "finished stock.moves, procurement.group if orphaned). Bypasses Odoo's ORM 'cannot be "
            "deleted' constraint by forcing state='cancel' via raw SQL, then using DELETE statements "
            "inside an ir.actions.server. "
            "Refuses if MO has any SVL, stock.move with quantity > 0, or an already-done state. "
            "ALWAYS use dry_run=true first."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "mo_id": {"type": "integer", "description": "mrp.production ID to delete"},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview (no writes)."},
            },
            "required": ["mo_id"],
        },
    ),
    Tool(
        name="odoo_record_backup",
        description=(
            "Read full field snapshot of one or more records (any model) and return as a JSON "
            "structure. Use BEFORE destructive operations to capture state for possible rollback. "
            "Returns a dict with metadata (date, connection alias, model, ids, field count) plus "
            "the records themselves. Does NOT write to disk — caller decides what to do with the JSON."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Odoo model (e.g. 'mrp.production')"},
                "ids": {"type": "array", "items": {"type": "integer"}, "description": "Record IDs to snapshot"},
                "include_related": {"type": "array", "items": {"type": "object", "properties": {"model": {"type": "string"}, "domain": {"type": "array"}, "fields": {"type": "array", "items": {"type": "string"}}}, "required": ["model"]}, "description": "Optional list of related queries. Each: {model, domain, fields}. Example: [{model: 'stock.move', domain: [['raw_material_production_id', 'in', <mo_ids>]], fields: [...]}] (use placeholders manually)."},
            },
            "required": ["model", "ids"],
        },
    ),
    Tool(
        name="odoo_stock_close_unaccounted_value",
        description=(
            "Create an Inventory Valuation journal entry (Dr stock valuation / Cr GRNI/stock-input) "
            "for a stocked movement that was valued but not accounted (account_move_id=false), then "
            "bind the new account.move back to the record. "
            "Version-aware: works on stock.valuation.layer (Odoo 14-18) OR stock.move (Odoo 19+). "
            "GRNI account auto-detection order: "
            "(a) v14-18 → category.property_stock_account_input_categ_id; "
            "(b) v19 with l10n_bg_stock_account → category.l10n_bg_stock_input_account_id; "
            "(c) v19 vanilla → category.account_stock_variation_id (fallback). "
            "User can override via grni_account_id parameter. "
            "Refuses if record is already accounted or category is not real_time. "
            "ALWAYS use dry_run=true first."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "record_id": {"type": "integer", "description": "ID of stock.valuation.layer (v14-18) or stock.move (v19+)"},
                "source_model": {"type": "string", "enum": ["auto", "stock.valuation.layer", "stock.move"], "default": "auto", "description": "Source model override; 'auto' detects from Odoo version."},
                "grni_account_id": {"type": "integer", "description": "Override GRNI/stock-input account. If omitted, auto-detected from category."},
                "date": {"type": "string", "description": "Journal entry date (ISO). Defaults to record's date/create_date."},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview. Set false to execute."},
            },
            "required": ["record_id"],
        },
    ),
    Tool(
        name="odoo_stock_initial_import",
        description=(
            "Import opening stock balances (initial inventory) via direct SQL INSERT, bypassing "
            "ORM overrides (e.g. custom modules that null out stock.move.name). "
            "Version-aware: v14-v18 creates stock.move + stock.move.line + stock.valuation.layer + "
            "stock.quant; v19 creates stock.move (with value/price_unit/remaining_qty/remaining_value/"
            "is_valued=true/is_in=true fields — SVL does not exist) + stock.move.line + stock.quant. "
            "All datetimes anchored at 23:59:59 in the caller's timezone, converted to UTC before INSERT. "
            "Writes a JSON snapshot to /backups/<YYYY-MM-DD>/ before execution. "
            "ALWAYS use dry_run=true first to preview the plan and catch category/location/product errors. "
            "For real_time valuation, follow up with odoo_stock_initial_opening_journal to book the "
            "account entry (SQL INSERT does NOT create account.move)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "company_id": {"type": "integer", "description": "Target company for the opening balance"},
                "accounting_date": {"type": "string", "description": "YYYY-MM-DD — accounting date (usually last day of prior fiscal year, e.g. '2025-12-31')"},
                "tz": {"type": "string", "description": "IANA timezone of the caller (e.g. 'Europe/Sofia', 'UTC'). 23:59:59 in this tz is converted to UTC for INSERT."},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "integer"},
                            "location_id": {"type": "integer", "description": "Destination internal stock.location"},
                            "quantity": {"type": "number"},
                            "unit_cost": {"type": "number", "description": "Per-unit cost (currency-agnostic, matches company currency)"},
                            "value": {"type": "number", "description": "Total value for this line = unit_cost * quantity. Supplied explicitly to allow rounding control."},
                            "lot_id": {"type": "integer", "description": "Optional stock.lot / stock.production.lot ID for tracked products"},
                        },
                        "required": ["product_id", "location_id", "quantity", "unit_cost", "value"],
                    },
                    "description": "Opening balance rows. One entry per (product, location, lot).",
                },
                "reference_prefix": {"type": "string", "default": "Product Quantity Updated", "description": "Prefix for stock.move name/reference. Final form: '<prefix> [Accounted on YYYY-MM-DD]'."},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview + pre-flight checks. Set false to execute."},
            },
            "required": ["company_id", "accounting_date", "tz", "items"],
        },
    ),
    Tool(
        name="odoo_stock_initial_delete",
        description=(
            "Delete wrong opening stock balances — cascade-removes stock.move (is_inventory=TRUE) "
            "records, their stock.move.line, and (v14-v18) stock.valuation.layer; then zeros out "
            "stock.quant on affected (product, location, lot). "
            "Bypasses Odoo's ORM guard 'You can not delete product moves if the picking is done' via "
            "raw SQL in an ir.actions.server + env.cr.commit(). "
            "Version-aware: v14-v18 DELETEs SVL→SML→SM; v19 DELETEs SML→SM (SVL doesn't exist). "
            "PRE-FLIGHT: refuses if any affected SVL/stock.move has account_move_id set (orphan "
            "journal entries would remain). Caller must reverse those first. "
            "ALWAYS writes a full JSON backup to /backups/<YYYY-MM-DD>/ BEFORE any delete. "
            "ALWAYS use dry_run=true first to see the impact scope."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "company_id": {"type": "integer", "description": "Company scope — only records with this company_id are touched"},
                "tz": {"type": "string", "description": "IANA timezone of the caller. Used to interpret date_from/date_to (start_of_day / end_of_day in this tz → UTC)."},
                "date_from": {"type": "string", "description": "Optional YYYY-MM-DD, start-of-day in tz. Filters stock.move.date >= UTC(date_from 00:00 tz)."},
                "date_to": {"type": "string", "description": "Optional YYYY-MM-DD, end-of-day in tz. Filters stock.move.date <= UTC(date_to 23:59:59 tz)."},
                "location_ids": {"type": "array", "items": {"type": "integer"}, "description": "Optional list of stock.location IDs to filter by (either src or dst). If omitted, all locations in company."},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview + backup preview. Set false to execute (backup is still written)."},
            },
            "required": ["company_id", "tz"],
        },
    ),
    Tool(
        name="odoo_stock_initial_opening_journal",
        description=(
            "Book the opening-balance journal entry for a previous SQL-inserted initial stock "
            "(complements odoo_stock_initial_import — SVL/stock.move written via raw SQL do NOT "
            "auto-create account.move even for real_time valuation). "
            "Creates ONE account.move (MISC journal, state=posted) with: "
            "DR lines grouped by category.property_stock_valuation_account_id (e.g. 302 Materials, "
            "303 Products); CR contra account (default: code '122000' Retained earnings from prior years). "
            "Version-aware: v14-v18 reads stock.valuation.layer for the date; v19 reads stock.move "
            "(is_inventory=true, is_valued=true) for the same date — totals the 'value' column. "
            "DUPLICATE GUARD: before create, scans account.move.line for the same accounts on the "
            "same date — if any posted lines found, refuses and returns them (Alpinter lesson: "
            "comprehensive opening entries often already include the stock lines). "
            "ALWAYS use dry_run=true first."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "company_id": {"type": "integer"},
                "accounting_date": {"type": "string", "description": "YYYY-MM-DD — date of the opening balance (matches the SQL-inserted stock records)"},
                "tz": {"type": "string", "description": "IANA timezone of the caller (used to bracket the date for UTC query)."},
                "contra_account_id": {"type": "integer", "description": "Contra account (CR side). If omitted, searches for account with code '122000' in this company."},
                "journal_id": {"type": "integer", "description": "Journal for the entry. If omitted, searches for first general-type journal (MISC) in this company."},
                "ref": {"type": "string", "description": "account.move.ref value. Default: 'Opening balance initial stock <date>'."},
                "skip_if_exists_on_date": {"type": "boolean", "default": True, "description": "If true, refuse when posted account.move.line exist on accounting_date for any of the stock valuation accounts."},
                "dry_run": {"type": "boolean", "default": True, "description": "If true, only preview the lines + duplicate check. Set false to create + post."},
            },
            "required": ["company_id", "accounting_date", "tz"],
        },
    ),
    # ── Google Services ──
    Tool(
        name="google_auth",
        description=(
            "Authenticate with Google OAuth2 for Gmail and Calendar access. "
            "Requires credentials.json from Google Cloud Console (Desktop app type). "
            "First call opens browser for consent. Token is saved for reuse."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "credentials_file": {
                    "type": "string",
                    "description": "Path to Google OAuth credentials.json (default: /data/google_credentials.json)",
                    "default": "",
                },
            },
        },
    ),
    Tool(
        name="google_auth_status",
        description="Check Google authentication status.",
        inputSchema={"type": "object", "properties": {}},
    ),
    # ── Gmail ──
    Tool(
        name="google_gmail_search",
        description=(
            "Search Gmail messages. Uses Gmail search syntax "
            "(e.g. 'from:user@example.com', 'subject:invoice', 'after:2026/01/01', 'is:unread')."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Gmail search query"},
                "max_results": {"type": "integer", "default": 10},
                "label_ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Filter by label IDs (e.g. ['INBOX', 'UNREAD'])",
                },
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="google_gmail_read",
        description="Read a specific Gmail message by ID. Returns full body, headers, and labels.",
        inputSchema={
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Gmail message ID"},
            },
            "required": ["message_id"],
        },
    ),
    Tool(
        name="google_gmail_send",
        description="Send an email or reply to an existing message.",
        inputSchema={
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Recipient email(s), comma-separated"},
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "Email body (plain text or HTML)"},
                "cc": {"type": "string", "default": ""},
                "bcc": {"type": "string", "default": ""},
                "html": {"type": "boolean", "description": "Send as HTML", "default": False},
                "reply_to_message_id": {
                    "type": "string",
                    "description": "Message ID to reply to (keeps thread)",
                    "default": "",
                },
            },
            "required": ["to", "subject", "body"],
        },
    ),
    Tool(
        name="google_gmail_labels",
        description="List all Gmail labels (folders).",
        inputSchema={"type": "object", "properties": {}},
    ),
    # ── Google Calendar ──
    Tool(
        name="google_calendar_list",
        description="List all available Google calendars.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="google_calendar_events",
        description="List upcoming calendar events. Supports time range and text search.",
        inputSchema={
            "type": "object",
            "properties": {
                "calendar_id": {"type": "string", "default": "primary"},
                "time_min": {
                    "type": "string",
                    "description": "Start time ISO 8601 (default: now). E.g. '2026-04-01T00:00:00+03:00'",
                },
                "time_max": {
                    "type": "string",
                    "description": "End time ISO 8601. E.g. '2026-04-30T23:59:59+03:00'",
                },
                "max_results": {"type": "integer", "default": 10},
                "query": {"type": "string", "description": "Text search in events", "default": ""},
            },
        },
    ),
    Tool(
        name="google_calendar_create_event",
        description="Create a new calendar event.",
        inputSchema={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Event title"},
                "start": {"type": "string", "description": "Start time ISO 8601 (e.g. '2026-04-05T10:00:00')"},
                "end": {"type": "string", "description": "End time ISO 8601 (e.g. '2026-04-05T11:00:00')"},
                "calendar_id": {"type": "string", "default": "primary"},
                "description": {"type": "string", "default": ""},
                "location": {"type": "string", "default": ""},
                "attendees": {
                    "type": "array", "items": {"type": "string"},
                    "description": "List of attendee emails",
                },
                "timezone": {"type": "string", "default": "Europe/Sofia"},
            },
            "required": ["summary", "start", "end"],
        },
    ),
    Tool(
        name="google_calendar_update_event",
        description="Update an existing calendar event. Only provided fields are changed.",
        inputSchema={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
                "summary": {"type": "string"},
                "description": {"type": "string"},
                "location": {"type": "string"},
                "start": {"type": "string", "description": "New start time ISO 8601"},
                "end": {"type": "string", "description": "New end time ISO 8601"},
                "attendees": {"type": "array", "items": {"type": "string"}},
                "timezone": {"type": "string", "default": "Europe/Sofia"},
            },
            "required": ["event_id"],
        },
    ),
    Tool(
        name="google_calendar_delete_event",
        description="Delete a calendar event.",
        inputSchema={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
            },
            "required": ["event_id"],
        },
    ),
    # ── Telegram ──
    Tool(
        name="telegram_configure",
        description="Set Telegram API credentials (api_id and api_hash from my.telegram.org).",
        inputSchema={
            "type": "object",
            "properties": {
                "api_id": {"type": "string", "description": "API ID from my.telegram.org"},
                "api_hash": {"type": "string", "description": "API Hash from my.telegram.org"},
            },
            "required": ["api_id", "api_hash"],
        },
    ),
    Tool(
        name="telegram_auth",
        description=(
            "Authenticate with Telegram. Two-step process: "
            "1) Call with phone → code is sent to Telegram. "
            "2) Call with phone + code → authenticated. "
            "If 2FA enabled, provide password too."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "phone": {"type": "string", "description": "Phone number with country code (e.g. +359886100204)"},
                "code": {"type": "string", "description": "Verification code from Telegram (step 2)", "default": ""},
                "password": {"type": "string", "description": "2FA password if enabled", "default": ""},
                "force": {"type": "boolean", "description": "OPERATOR ONLY: override the eager-publisher re-auth block (use only after stopping the publisher).", "default": False},
            },
            "required": ["phone"],
        },
    ),
    Tool(
        name="telegram_auth_status",
        description="Check Telegram authentication status.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="telegram_get_dialogs",
        description="List recent Telegram chats (users, groups, channels).",
        inputSchema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20},
            },
        },
    ),
    Tool(
        name="telegram_search_contacts",
        description="Search Telegram contacts by name or username.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query (name or username)"},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="telegram_get_messages",
        description="Read messages from a Telegram chat. Chat can be @username, phone, or numeric ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Chat identifier (@username, +phone, or numeric ID)"},
                "limit": {"type": "integer", "default": 10},
                "search": {"type": "string", "description": "Search text in messages", "default": ""},
            },
            "required": ["chat"],
        },
    ),
    Tool(
        name="telegram_send_message",
        description="Send a Telegram message. Chat can be @username, phone, or numeric ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Chat identifier (@username, +phone, or numeric ID)"},
                "message": {"type": "string", "description": "Message text"},
                "reply_to": {"type": "integer", "description": "Message ID to reply to", "default": 0},
            },
            "required": ["chat", "message"],
        },
    ),
    Tool(
        name="telegram_create_group",
        description=(
            "Create a Telegram supergroup FROM YOUR ACCOUNT (Bot API cannot create groups), "
            "add a bot as admin and the members, and return the chat id (-100…) and an "
            "invite link. Members whose privacy blocks adding are returned in 'failed' — send "
            "them the link. With request_id it serves an Odoo consultation request "
            "(l10n_bg_telegram_consult): title, bot and members come from the request, Odoo "
            "refuses a request that is not approved BEFORE the group exists, and the group "
            "is linked back so the bot sends the invitation to the client."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "request_id": {
                    "type": "integer",
                    "description": "l10n.bg.telegram.consult.request id (uses the active Odoo connection).",
                },
                "title": {"type": "string", "description": "Group title (overrides the request's)."},
                "members": {
                    "type": "array", "items": {"type": "string"},
                    "description": "@usernames, +phones or ids to add (overrides the request's).",
                },
                "bot_username": {"type": "string", "description": "Bot to add as admin, e.g. OdooShellConsultBot."},
                "about": {"type": "string", "description": "Group description.", "default": ""},
                "connection": {"type": "string", "default": "default"},
            },
        },
    ),
    Tool(
        name="telegram_send_file",
        description=(
            "Send a file/document to a Telegram chat. The file must live under the "
            "MCP download root (MCP_DOWNLOAD_ROOT, default /data/downloads) — pass a "
            "relative path or an absolute path inside it. Chat can be @username, phone, or numeric ID."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Chat identifier (@username, +phone, or numeric ID)"},
                "path": {"type": "string", "description": "File path relative to the MCP download root (or absolute within it)"},
                "caption": {"type": "string", "description": "Optional caption", "default": ""},
                "reply_to": {"type": "integer", "description": "Message ID to reply to", "default": 0},
            },
            "required": ["chat", "path"],
        },
    ),
    Tool(
        name="telegram_download_media",
        description=(
            "Download media/document from a Telegram message into the MCP download root "
            "(MCP_DOWNLOAD_ROOT, default /data/downloads). Returns the saved path."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Chat identifier (@username, +phone, or numeric ID)"},
                "message_id": {"type": "integer", "description": "Message id holding the media"},
                "filename": {"type": "string", "description": "Destination filename relative to the MCP download root"},
            },
            "required": ["chat", "message_id", "filename"],
        },
    ),
    Tool(
        name="telegram_sub_add",
        description=(
            "Subscribe a principal's Telegram listener to a chat (admin allow-list). "
            "No subscriptions for a principal = listen to ALL (back-compat). Once a "
            "principal has any subscription, only those chats are pushed to its "
            "telegram:<principal> channel. Use 'principal' to assign for another user."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "chat_id": {"type": "integer", "description": "Telegram chat id (negative for groups)"},
                "principal": {"type": "string", "description": "Target principal/user (default: current)"},
                "title": {"type": "string", "default": ""},
                "note": {"type": "string", "default": ""},
                "mode": {"type": "string", "default": "auto"},
            },
            "required": ["chat_id"],
        },
    ),
    Tool(
        name="telegram_sub_list",
        description="List a principal's Telegram chat subscriptions. allow_all=true means no filter (listens to all).",
        inputSchema={
            "type": "object",
            "properties": {
                "principal": {"type": "string", "description": "Target principal/user (default: current)"},
            },
        },
    ),
    Tool(
        name="telegram_sub_remove",
        description="Remove a chat from a principal's Telegram subscription allow-list.",
        inputSchema={
            "type": "object",
            "properties": {
                "chat_id": {"type": "integer"},
                "principal": {"type": "string", "description": "Target principal/user (default: current)"},
            },
            "required": ["chat_id"],
        },
    ),
    # ── Telegram Agent (intent-routed, scenario-driven chat handling) ──
    Tool(
        name="telegram_agent_enroll",
        description=("Enroll a Telegram chat for agentic handling with a scenario. "
                     "mode: auto (self-converse) | advisory (suggest, human sends) | notify. "
                     "scenario (optional dict): persona, default_toolset, data_scope "
                     "{models,fields,pricelist}, forbid[], company_id, quote_send (approve|auto), "
                     "skills[] ({name,toolset,triggers[]}). Confidentiality is enforced by data_scope."),
        inputSchema={
            "type": "object",
            "properties": {
                "chat_id": {"type": "string", "description": "Chat/group id (e.g. -100123...)"},
                "mode": {"type": "string", "enum": ["auto", "advisory", "notify"], "default": "notify"},
                "scenario": {"type": "object", "description": "Scenario policy (see description)"},
            },
            "required": ["chat_id"],
        },
    ),
    Tool(
        name="telegram_agent_unenroll",
        description="Stop agentic handling for a chat.",
        inputSchema={"type": "object", "properties": {"chat_id": {"type": "string"}}, "required": ["chat_id"]},
    ),
    Tool(
        name="telegram_agent_list",
        description="List enrolled chats with their mode/persona/skills.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="telegram_agent_get_scenario",
        description="Get the full scenario for an enrolled chat.",
        inputSchema={"type": "object", "properties": {"chat_id": {"type": "string"}}, "required": ["chat_id"]},
    ),
    Tool(
        name="telegram_agent_set_scenario",
        description="Replace the scenario for an enrolled chat.",
        inputSchema={
            "type": "object",
            "properties": {"chat_id": {"type": "string"}, "scenario": {"type": "object"}},
            "required": ["chat_id", "scenario"],
        },
    ),
    Tool(
        name="telegram_agent_route",
        description=("Classify the conversation direction for an enrolled chat and return the "
                     "active TOOLSET to switch to (based on the scenario's skills), plus the "
                     "data_scope/forbid guardrails and a memory_search_hint. Call this on each "
                     "incoming message before acting."),
        inputSchema={
            "type": "object",
            "properties": {"chat_id": {"type": "string"}, "text": {"type": "string", "description": "The incoming message text"}},
            "required": ["chat_id", "text"],
        },
    ),
    Tool(
        name="telegram_agent_product_lookup",
        description=("Search products for an enrolled chat, returning ONLY the scenario's "
                     "allowlisted fields (confidential fields withheld by design). Uses the "
                     "scenario's company + pricelist."),
        inputSchema={
            "type": "object",
            "properties": {
                "chat_id": {"type": "string"},
                "query": {"type": "string", "description": "Product name or code fragment"},
                "limit": {"type": "integer", "default": 20},
                "connection": {"type": "string", "default": "default"},
            },
            "required": ["chat_id", "query"],
        },
    ),
    Tool(
        name="telegram_agent_create_quote",
        description=("Create a DRAFT sale.order in the scenario's company. Returns a shareable "
                     "summary. Honors quote_send (approve → confirm before sending; auto → may send)."),
        inputSchema={
            "type": "object",
            "properties": {
                "chat_id": {"type": "string"},
                "lines": {"type": "array", "description": "[{product_id|default_code, qty, [price_unit]}]"},
                "partner_id": {"type": "integer", "default": 0},
                "connection": {"type": "string", "default": "default"},
            },
            "required": ["chat_id", "lines"],
        },
    ),
    # ── Connection Manager GUI ──
    Tool(
        name="open_connection_manager",
        description=(
            "Open the Connection Manager GUI (desktop app). "
            "Launches GTK4 version on Linux, Qt6 on Windows/macOS. "
            "Use this when the user wants to visually manage connections, "
            "configure Portainer/GitHub, manage SSH keys, or see active sessions."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    # ── SSH Remote Execution ──
    Tool(
        name="ssh_execute",
        description=(
            "Execute a command on a remote server via SSH. "
            "Uses SSH config from connections.json (connection's ssh section). "
            "Provide either a connection alias (to use saved SSH config) or explicit host/user."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute remotely"},
                "connection": {"type": "string", "description": "Connection alias (uses its SSH config)", "default": ""},
                "host": {"type": "string", "description": "SSH host (if not using connection alias)", "default": ""},
                "user": {"type": "string", "description": "SSH user (if not using connection alias)", "default": ""},
                "port": {"type": "integer", "description": "SSH port", "default": 22},
                "timeout": {"type": "integer", "description": "Command timeout in seconds", "default": 30},
                "forward_agent": {"type": "boolean", "description": "Forward SSH agent to remote (for GitHub auth without storing keys)", "default": False},
            },
            "required": ["command"],
        },
    ),
    Tool(
        name="git_remote",
        description=(
            "Run git commands on a remote server via SSH. "
            "Shortcut for common git operations (pull, status, log, branch, diff) "
            "on remote repositories. Provide the connection alias and repo path."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "description": "Connection alias (uses its SSH config)"},
                "repo_path": {"type": "string", "description": "Path to git repo on remote server (e.g. /opt/odoo/odoo-19.0)"},
                "operation": {
                    "type": "string",
                    "description": "Git operation to perform",
                    "enum": ["status", "pull", "log", "branch", "diff", "remote", "fetch", "stash", "custom"],
                },
                "args": {"type": "string", "description": "Additional git arguments (e.g. '--oneline -10' for log, branch name for checkout)", "default": ""},
                "custom_command": {"type": "string", "description": "Full git command (only when operation=custom)", "default": ""},
                "forward_agent": {"type": "boolean", "description": "Forward SSH agent for GitHub auth (auto-enabled for pull/fetch/clone)", "default": True},
            },
            "required": ["connection", "repo_path", "operation"],
        },
    ),
    Tool(
        name="github_api",
        description=(
            "Call GitHub REST API directly. Uses the GitHub token from local_profile.json. "
            "For operations not covered by the GitHub MCP server, or when it's not running."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "endpoint": {"type": "string", "description": "API endpoint (e.g. /user/repos, /repos/owner/repo/issues)"},
                "method": {"type": "string", "description": "HTTP method", "enum": ["GET", "POST", "PATCH", "PUT", "DELETE"], "default": "GET"},
                "body": {"type": "object", "description": "Request body (for POST/PATCH/PUT)", "default": {}},
                "params": {"type": "object", "description": "Query parameters", "default": {}},
            },
            "required": ["endpoint"],
        },
    ),
    # ── User identity & per-user connections ──
    Tool(
        name="identify",
        description=(
            "Identify yourself to load your personal settings and connections. "
            "Call this at the start of a session. Returns your saved connections."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Your name (e.g. 'Rosen', 'Ivan')"},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="who_am_i",
        description="Show current user identity and active connection.",
        inputSchema={"type": "object", "properties": {}},
    ),
    # ── TOTP two-factor for name-identify ──
    Tool(
        name="identify_verify_totp",
        description=(
            "Second step of name-identify for a TOTP-protected profile. After "
            "identify(name=...) returns status 'totp_required', call this with the "
            "6-digit code from your authenticator app to prove the second factor and "
            "bind THIS session to the principal (Telegram/Google/Odoo then resolve to "
            "it). The 'name' is remembered from the prior identify call; pass it "
            "explicitly only if identifying a different profile."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "6-digit TOTP code from your authenticator app"},
                "name": {"type": "string", "description": "Profile name (optional; defaults to the pending identify)"},
            },
            "required": ["code"],
        },
    ),
    Tool(
        name="identify_totp_enroll",
        description=(
            "Arm authenticator-app two-factor (TOTP) for YOUR current identified "
            "profile. Requires an already-authenticated session. Returns an "
            "otpauth:// provisioning URI + the base32 secret, shown ONCE — add it to "
            "your authenticator app immediately. Afterwards, name-identify for this "
            "profile requires identify_verify_totp. Needs MCP_KEY_PEPPER set on the "
            "gateway (secret is encrypted at rest)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "description": "Re-enroll even if already enrolled (invalidates the old secret)", "default": False},
            },
        },
    ),
    Tool(
        name="identify_totp_status",
        description="Report whether YOUR current profile has TOTP two-factor enrolled.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="identify_totp_disable",
        description="Disable TOTP two-factor for YOUR current identified profile (removes the stored secret).",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="session_list",
        description=(
            "List MCP session-store rows. Regular callers see their own "
            "sessions; admin principals (MCP_ADMIN_PRINCIPALS) see all."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "include_orphaned": {"type": "boolean",
                                     "description": "Include orphaned/revoked rows (default true)"},
                "principal": {"type": "string",
                              "description": "Admin only: filter by principal"},
            },
        },
    ),
    Tool(
        name="session_revoke",
        description=(
            "Revoke one MCP session (admin, or your own): marks the row "
            "revoked and tears down its live resources (connection, web, "
            "telegram client when unreferenced)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_key": {"type": "string",
                                "description": "Session key as shown by session_list"},
            },
            "required": ["session_key"],
        },
    ),
    Tool(
        name="user_connection_add",
        description=(
            "Add/update a personal Odoo connection (saved per-user). "
            "Supports Odoo, SSH, and Portainer settings."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "description": "Connection name"},
                "url": {"type": "string", "description": "Odoo URL"},
                "db": {"type": "string", "description": "Database name"},
                "user": {"type": "string", "description": "Odoo username"},
                "api_key": {"type": "string", "description": "API key", "default": ""},
                "ssh_host": {"type": "string", "default": ""},
                "ssh_user": {"type": "string", "default": ""},
                "ssh_port": {"type": "integer", "default": 22},
                "portainer_url": {"type": "string", "default": ""},
                "portainer_token": {"type": "string", "default": ""},
                "web_login": {"type": "string", "default": "", "description": "Web session login (user/email)"},
                "web_password": {"type": "string", "default": "", "description": "Web session password"},
            },
            "required": ["alias", "url", "db", "user"],
        },
    ),
    Tool(
        name="user_connection_list",
        description="List your personal connections.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="user_connection_activate",
        description="Activate one of your personal connections as the working connection.",
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "description": "Connection name to activate"},
            },
            "required": ["alias"],
        },
    ),
    Tool(
        name="user_connection_delete",
        description="Delete a personal connection.",
        inputSchema={
            "type": "object",
            "properties": {
                "alias": {"type": "string", "description": "Connection name to delete"},
            },
            "required": ["alias"],
        },
    ),
    # ── Memory storage ──
    Tool(
        name="memory_list",
        description=(
            "List memory files. Shows personal files (for current user) and shared files. "
            "Use scope='personal', 'shared', or 'all' (default)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["all", "personal", "shared"],
                    "default": "all",
                    "description": "Which memories to list",
                },
            },
        },
    ),
    Tool(
        name="memory_read",
        description="Read a memory file by filename. Searches personal first, then shared.",
        inputSchema={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "File name (e.g. 'module_l10n_bg.md')"},
                "scope": {
                    "type": "string",
                    "enum": ["personal", "shared"],
                    "default": "",
                    "description": "Force scope (default: search personal first, then shared)",
                },
            },
            "required": ["filename"],
        },
    ),
    Tool(
        name="memory_write",
        description=(
            "Write/update a memory file. Saves to personal storage by default. "
            "Content should be markdown with YAML frontmatter (name, description, type)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "File name (e.g. 'module_overview.md')"},
                "content": {"type": "string", "description": "Full file content (markdown with frontmatter)"},
                "scope": {
                    "type": "string",
                    "enum": ["personal", "shared"],
                    "default": "personal",
                    "description": "Where to save: personal (default) or shared",
                },
            },
            "required": ["filename", "content"],
        },
    ),
    Tool(
        name="memory_delete",
        description="Delete a memory file from personal or shared storage.",
        inputSchema={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "File name to delete"},
                "scope": {
                    "type": "string",
                    "enum": ["personal", "shared"],
                    "default": "personal",
                },
            },
            "required": ["filename"],
        },
    ),
    Tool(
        name="memory_share",
        description=(
            "Share personal memory file(s) — copies to shared storage "
            "so colleagues can pull. Use filename='*' to share ALL personal files."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Personal file to share, or '*' for all"},
            },
            "required": ["filename"],
        },
    ),
    Tool(
        name="memory_pull",
        description=(
            "Pull shared memory file(s) into your personal storage. "
            "Use filename='*' to pull ALL shared files at once. "
            "If a file already exists locally, it gets overwritten with the shared version."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Shared file to pull, or '*' for all"},
            },
            "required": ["filename"],
        },
    ),
    # ── Proxy to internal MCP sub-services ──
    Tool(
        name="proxy_call",
        description=(
            "Forward a tool call to an internal MCP sub-service. "
            "Available services: 'portainer' (Docker/K8s management, 38 tools), "
            "'github' (repos/issues/PRs, 20 tools), "
            "'teams' (MS Teams messaging, 6 tools). "
            "Use proxy_discover first to see available tools on each service."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "service": {
                    "type": "string",
                    "enum": ["portainer", "github", "teams"],
                    "description": "Target MCP service",
                },
                "tool": {"type": "string", "description": "Tool name on the target service"},
                "arguments": {
                    "type": "object",
                    "description": "Tool arguments (as JSON object)",
                    "default": {},
                },
            },
            "required": ["service", "tool"],
        },
    ),
    Tool(
        name="proxy_discover",
        description=(
            "List available tools on an internal MCP sub-service. "
            "Call this first to see what tools are available on portainer/github/teams."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "service": {
                    "type": "string",
                    "enum": ["portainer", "github", "teams"],
                    "description": "Target MCP service",
                },
            },
            "required": ["service"],
        },
    ),
    Tool(
        name="proxy_refresh",
        description=(
            "Re-discover tools from all internal MCP sub-services. "
            "Use after starting a new sub-service or if tools are missing."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),

    # ── AI Tokenizer (Qdrant + Ollama, l10n_bg_claude_terminal v1.23+) ──
    Tool(
        name="ai_tokenize_record",
        description=(
            "Tokenize a single Odoo record: build composite document, embed via "
            "configured provider, upsert to Qdrant. Synchronous — returns final state."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name (e.g. 'res.partner')"},
                "id": {"type": "integer", "description": "Record id"},
                "view_type": {"type": "string", "enum": ["form", "list", "kanban"], "default": "form"},
            },
            "required": ["model", "id"],
        },
    ),
    Tool(
        name="ai_tokenize_collection",
        description=(
            "Tokenize ALL records of a model via the registry entry. Heavy operation — "
            "for large models prefer the nightly cron. Returns count of processed records."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Model name"},
                "view_type": {"type": "string", "enum": ["form", "list", "kanban"], "default": "form"},
            },
            "required": ["model"],
        },
    ),
    Tool(
        name="ai_search_similar",
        description=(
            "Semantic search across tokenized Odoo records. Embeds the query with the "
            "configured provider, searches the per-DB Qdrant collection. Filterable by "
            "model, view_type, company. Returns ranked hits with score + snippet."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "query": {"type": "string", "description": "Natural-language query"},
                "model": {"type": "string", "description": "Restrict to one model (optional)", "default": ""},
                "view_type": {"type": "string", "default": ""},
                "company_id": {"type": "integer", "description": "Restrict to one company (optional)", "default": 0},
                "limit": {"type": "integer", "default": 10},
                "score_threshold": {"type": "number", "default": 0.0},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="ai_list_documents",
        description=(
            "List ai.composite.document records (tokenized records tracked by Odoo). "
            "Useful for monitoring tokenization progress / errors."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "model": {"type": "string", "description": "Filter by model_name", "default": ""},
                "state": {
                    "type": "string",
                    "enum": ["", "draft", "tokenized", "indexed", "stale", "error"],
                    "default": "",
                },
                "limit": {"type": "integer", "default": 50},
            },
        },
    ),
    Tool(
        name="ai_collection_info",
        description=(
            "Return info about the per-database Qdrant collection: vector size, "
            "distance metric, point count, indexed-vectors count, plus Odoo-side "
            "indexed-document count for cross-check."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
            },
        },
    ),
    # ── AI Invoice Extraction + Billing Ledger ────────
    Tool(
        name="ai_invoice_extract",
        description=(
            "Extract structured invoice data from an Odoo attachment via Anthropic "
            "Vision. Auto-routes to haiku/sonnet/opus based on pages+size. Writes "
            "extract_prefill_data back to account.move (if write_back). Logs usage "
            "to the billing ledger with token counts + cost in millicents."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "attachment_id": {"type": "integer", "description": "ir.attachment id"},
                "move_id": {
                    "type": "integer",
                    "description": "account.move id (target for write-back). 0 = skip write-back.",
                    "default": 0,
                },
                "source": {
                    "type": "string",
                    "enum": ["upload", "gmail", "terminal", "api"],
                    "default": "upload",
                },
                "source_message_id": {
                    "type": "string",
                    "description": "Gmail Message-ID for dedup. Only used when source='gmail'.",
                    "default": "",
                },
                "model_override": {
                    "type": "string",
                    "description": "Force a specific model, bypassing routing. Leave empty for auto.",
                    "default": "",
                },
                "write_back": {
                    "type": "boolean",
                    "description": "Write extracted data to account.move.extract_prefill_data.",
                    "default": True,
                },
                "tenant_tier": {
                    "type": "string",
                    "enum": ["starter", "business", "professional", "enterprise"],
                    "default": "business",
                },
            },
            "required": ["attachment_id"],
        },
    ),
    Tool(
        name="ai_usage_log_query",
        description=(
            "Query the AI usage billing ledger. Filter by tenant, state, source, "
            "date range. Returns detailed rows for audit + monthly reconciliation."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {
                    "type": "string",
                    "description": "Tenant slug. Derived from connection if omitted.",
                    "default": "",
                },
                "state": {
                    "type": "string",
                    "enum": ["", "success", "error", "cached", "skipped"],
                    "default": "",
                },
                "source": {
                    "type": "string",
                    "enum": ["", "upload", "gmail", "terminal", "api"],
                    "default": "",
                },
                "date_from": {
                    "type": "string",
                    "description": "ISO-8601 UTC (inclusive).",
                    "default": "",
                },
                "date_to": {
                    "type": "string",
                    "description": "ISO-8601 UTC (inclusive).",
                    "default": "",
                },
                "billed_only": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 100},
                "offset": {"type": "integer", "default": 0},
            },
        },
    ),
    Tool(
        name="ai_usage_log_stats",
        description=(
            "Dashboard KPIs for the billing ledger: totals, per-model breakdown, "
            "30-day timeseries, recent errors, derived metrics (cache hit rate, "
            "avg cost per billed doc, monthly €)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {
                    "type": "string",
                    "description": "Tenant slug. Derived from connection if omitted.",
                    "default": "",
                },
                "period": {
                    "type": "string",
                    "enum": ["day", "week", "month", "year", "all"],
                    "default": "month",
                },
            },
        },
    ),
    Tool(
        name="ai_usage_log_export",
        description=(
            "Export billing ledger rows as CSV for a tenant + date range. "
            "Used for month-end invoice generation and audit trails."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {
                    "type": "string",
                    "description": "Tenant slug. Derived from connection if omitted.",
                    "default": "",
                },
                "date_from": {
                    "type": "string",
                    "description": "ISO-8601 UTC (inclusive).",
                    "default": "",
                },
                "date_to": {
                    "type": "string",
                    "description": "ISO-8601 UTC (inclusive).",
                    "default": "",
                },
            },
        },
    ),
    # ── AI Invoice Pipeline Engine (pluggable steps) ──────
    Tool(
        name="ai_invoice_stack_inspect",
        description=(
            "Cross-layer snapshot for a single account.move: Odoo state + "
            "attachments + extraction history + skill status + decided next_step "
            "with blockers and hints. Read-only."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "move_id": {"type": "integer"},
                "tenant_code": {"type": "string", "default": ""},
            },
            "required": ["move_id"],
        },
    ),
    Tool(
        name="ai_invoice_scan_pending",
        description=(
            "List vendor-bill drafts that have an attachment and no successful "
            "extraction yet. Oldest first (FIFO). Feeds batch processing. "
            "Set requested_only=true to return only moves explicitly queued "
            "by the l10n_bg_ai_invoice_glue attachment auto-trigger "
            "(ai_pipeline_requested=True) — recommended for cron drivers."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 50},
                "requested_only": {"type": "boolean", "default": False},
            },
        },
    ),
    Tool(
        name="ai_invoice_pipeline_summary",
        description=(
            "Dashboard aggregation: counts of vendor bill moves by next_step "
            "across the last 60 days. Use for header KPI cards."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {"type": "string", "default": ""},
            },
        },
    ),
    Tool(
        name="ai_usage_budget_status",
        description=(
            "Current month's vision spend vs configured cap. Reads "
            "res.company.ai_monthly_budget_eur (requires l10n_bg_ai_invoice_glue) "
            "and sums billed ai_usage_log rows. Returns spent, limit, "
            "remaining, % used. `limit_eur=0` means no cap configured."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {"type": "string", "default": ""},
            },
        },
    ),
    Tool(
        name="ai_invoice_pipeline_run",
        description=(
            "Execute the full registered step pipeline for one move+attachment. "
            "Steps: probe_move → guard_already_extracted → extract_vision → "
            "log_usage → write_back_move → invoke_posting_skill + any loaded plugins. "
            "Returns step-by-step audit trail."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {"type": "string", "default": ""},
                "tenant_tier": {
                    "type": "string",
                    "enum": ["starter", "business", "professional", "enterprise"],
                    "default": "business",
                },
                "move_id": {"type": "integer"},
                "attachment_id": {
                    "type": "integer",
                    "description": "Specific attachment id. 0 = auto-pick from move.",
                    "default": 0,
                },
                "source": {
                    "type": "string",
                    "enum": ["upload", "gmail", "terminal", "api", "force"],
                    "default": "upload",
                },
                "source_message_id": {"type": "string", "default": ""},
            },
            "required": ["move_id"],
        },
    ),
    Tool(
        name="ai_invoice_pipeline_steps",
        description=(
            "List currently registered pipeline steps with sequence, description, "
            "and plugin vs built-in provenance. Useful for debugging which steps "
            "will run against a move."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="ai_invoice_plugins_reload",
        description=(
            "Reload plugin steps from the plugins directory (default "
            "/data/plugins/ai_invoice). Called after uploading a new plugin "
            "without restarting the server."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "plugins_dir": {
                    "type": "string",
                    "description": "Override default plugins directory.",
                    "default": "",
                },
            },
        },
    ),
    # ── Odoo-driven pipeline executor (ai.pipeline.step) ──
    Tool(
        name="ai_pipeline_run",
        description=(
            "Execute an Odoo-defined pipeline (ai.pipeline.step records for the "
            "given pipeline name, ordered by sequence). Respects skill_id + "
            "trigger_domain + on_error. MCP-native steps (model starts with "
            "'mcp') are dispatched to the local registry; other steps are "
            "invoked via RPC on the configured Odoo model.method. Writes back "
            "last_run_state/message per step."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "pipeline": {
                    "type": "string",
                    "description": "Pipeline name as defined in Odoo (tokenize, post, refresh, ...).",
                },
                "source_model": {
                    "type": "string",
                    "description": "Odoo model of the triggering record (e.g. account.move).",
                },
                "source_id": {"type": "integer"},
                "tenant_code": {"type": "string", "default": ""},
                "tenant_tier": {
                    "type": "string",
                    "enum": ["starter", "business", "professional", "enterprise"],
                    "default": "business",
                },
                "extra_ctx": {
                    "type": "object",
                    "description": "Additional key/value pairs merged into the runtime context.",
                    "default": {},
                },
                "update_step_stats": {
                    "type": "boolean",
                    "description": "Write last_run_state/message back to ai.pipeline.step.",
                    "default": True,
                },
            },
            "required": ["pipeline", "source_model", "source_id"],
        },
    ),
    Tool(
        name="ai_pipeline_steps_list",
        description=(
            "List ai.pipeline.step records in Odoo for a given pipeline name. "
            "Shows sequence, model.method, skill_id, on_error, last run state — "
            "mirrors the Odoo Settings view."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "pipeline": {
                    "type": "string",
                    "description": "Pipeline name (tokenize/post/refresh/...)",
                    "default": "tokenize",
                },
                "include_inactive": {"type": "boolean", "default": False},
            },
        },
    ),
    # ── Execute a single named Odoo pipeline step ──
    Tool(
        name="ai_pipeline_step_execute",
        description=(
            "Execute a single ai.pipeline.step by name via Odoo RPC. "
            "Looks up the step in Odoo by name, builds a ctx from the supplied "
            "parameters, calls env[step.model].step.method(ctx), and returns "
            "the updated ctx (with composite_fields populated by the step). "
            "Use ai_pipeline_steps_list to discover available step names."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "step_name": {
                    "type": "string",
                    "description": (
                        "The step 'name' field in Odoo "
                        "(e.g. 'resolve_partner_bg', 'post_vendor_bill_bg')."
                    ),
                },
                "source_model": {
                    "type": "string",
                    "description": "Odoo model of the triggering record (e.g. 'account.move').",
                },
                "source_id": {
                    "type": "integer",
                    "description": "Database ID of the source record.",
                },
                "composite_fields": {
                    "type": "object",
                    "description": (
                        "ctx['composite_fields'] dict — pass extracted invoice fields: "
                        "partner_vat, partner_name, partner_eik, invoice_date, ref, "
                        "amount_total, lines, etc."
                    ),
                    "default": {},
                },
                "extra_ctx": {
                    "type": "object",
                    "description": "Additional top-level ctx keys merged before executing the step.",
                    "default": {},
                },
            },
            "required": ["step_name", "source_model", "source_id"],
        },
    ),
    # ── Claude Terminal — onboarding ZIP config ───────
    Tool(
        name="mcp_terminal_get_config",
        description=(
            "Generate a password-protected ZIP archive with the Claude "
            "Terminal configuration keys (MCP, Qdrant, Embeddings) for the "
            "requesting tenant. Anthropic API key is NOT included by default "
            "(set include_anthropic=true to embed it). Returns base64-encoded "
            "ZIP + a temporary password (shown ONCE — copy it now). Use the "
            "password in the Odoo Setup Wizard (Settings → Technical → "
            "Настройка с ZIP конфигурация) to apply the config across "
            "res.company + res.users records in 5 guided steps."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "tenant_code": {
                    "type": "string",
                    "description": "Override tenant slug. Defaults to caller's db/alias.",
                    "default": "",
                },
                "include_anthropic": {
                    "type": "boolean",
                    "description": "Whether to embed the Anthropic API key in the bundle.",
                    "default": False,
                },
            },
        },
    ),
    Tool(
        name="odoo_timesheet_from_memory",
        description=(
            "Scan progress memory files for a week, propose missing account.analytic.line "
            "entries grouped by project, and optionally create them. Memory files (project_*, "
            "session_*) are matched to projects via frontmatter (project_id / project_name), "
            "filename keyword, or body keyword. Hours are estimated from explicit time markers "
            "or content density. Idempotent: existing logged hours are subtracted before proposing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "week_start": {
                    "type": "string",
                    "description": "ISO date (YYYY-MM-DD) of the Monday of the target week. Defaults to current week.",
                    "default": "",
                },
                "employee_id": {
                    "type": "integer",
                    "description": "hr.employee ID. Defaults to the employee linked to the current user.",
                },
                "memory_dir": {
                    "type": "string",
                    "description": "Override the memory root directory. Defaults to MEMORY_DIR env or /data/memory.",
                    "default": "",
                },
                "keyword_map": {
                    "type": "object",
                    "description": "Optional override for keyword→project-name fragment map.",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "When true (default) only return proposals; when false also create them.",
                    "default": True,
                },
            },
        },
    ),
    Tool(
        name="odoo_timesheet_weekly_report",
        description=(
            "Read-only weekly timesheet summary for an employee. Returns per-day and per-project "
            "totals plus a list of unresolved memory progress files (no Odoo entry yet)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "week_start": {
                    "type": "string",
                    "description": "ISO date of the Monday of the target week. Defaults to current week.",
                    "default": "",
                },
                "employee_id": {
                    "type": "integer",
                    "description": "hr.employee ID. Defaults to the employee linked to the current user.",
                },
                "memory_dir": {
                    "type": "string",
                    "description": "Override the memory root directory.",
                    "default": "",
                },
            },
        },
    ),
    Tool(
        name="odoo_timesheet_timer",
        description=(
            "Work timers. With the o-experts module oexperts_work_timer installed (also Community): several "
            "timers may run at once (AI and the phone each on their tasks, nothing is interrupted), the real "
            "minutes are logged and the o-experts app shows them; start needs no confirm, pass ref (e.g. your "
            "session) and stop/cancel by timer_id or task_id. Otherwise: "
            "Drive Odoo's native timesheet timer (Enterprise timesheet_grid, Odoo 17-19) — the same "
            "timer shown in the Odoo web and mobile app. action='start' starts a timer on a new "
            "timesheet line for task_id (or project_id); action='status' lists your running/paused "
            "timers with elapsed and rounded time; action='stop' PROPOSES the rounded hours "
            "(company rounding settings) and writes only with confirm=true; action='cancel' discards "
            "a timer without logging time (confirm=true). Starting while another timer runs needs "
            "confirm=true, because Odoo then stops (and logs) or pauses the running one."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "default": "default"},
                "action": {
                    "type": "string",
                    "enum": ["start", "status", "stop", "cancel"],
                },
                "task_id": {
                    "type": "integer",
                    "description": "project.task ID. start: the task to work on; stop/cancel: pick the timer of this task.",
                },
                "project_id": {
                    "type": "integer",
                    "description": "project.project ID for start without a task.",
                },
                "timesheet_id": {
                    "type": "integer",
                    "description": "stop/cancel: account.analytic.line ID carrying the timer (from status).",
                },
                "timer_id": {
                    "type": "integer",
                    "description": "o-experts work timer: stop/cancel this running work (id from status).",
                },
                "ref": {
                    "type": "string",
                    "description": "o-experts work timer: who started it, e.g. the AI session; shown in the app.",
                },
                "description": {
                    "type": "string",
                    "description": "Timesheet line description (start, or overwrite on stop).",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "stop/cancel: actually write. start: allow interrupting a running timer.",
                    "default": False,
                },
            },
            "required": ["action"],
        },
    ),
]


@mcp_server.list_tools()
async def list_tools() -> list[Tool]:
    base = [t for t in TOOLS if t.name != "odoo_disconnect"] if SINGLE_CONNECTION else list(TOOLS)
    # Apply feature flags
    if DISABLED_FEATURES:
        base = [t for t in base if not _tool_disabled(t.name)]
    # Resolve THIS session for per-session tenant + elevation. list_tools is
    # not wrapped by the call_tool session gate, so resolve here; fail-closed
    # (no session → no tenant tools, treated as not-elevated) on a session-less
    # or orphaned tools/list probe.
    _skey = None
    _principal = None
    try:
        _lsc = await resolve_session_context()
        _skey = _lsc.session_key
        _principal = _lsc.principal
    except Exception:
        _skey = None
    # v3 tenant routing: always-on tenants (e.g. main__*) are exposed
    # unconditionally; the active tenant's tools are added via tenant_router;
    # other tenants stay hidden until promoted via tenant_use.
    always_on = tenant_router.always_on()
    if PROXY_TOOL_DEFS and always_on:
        for t in PROXY_TOOL_DEFS:
            prefix = t.name.split("__", 1)[0] if "__" in t.name else None
            if prefix in always_on:
                base.append(t)
    base.extend(tenant_router.active_tools(_skey))
    base.extend(tenant_router.get_control_tools())
    base.append(sql_executor.get_tool_def())
    # v3 provisioning admin tools (issue/revoke/list API keys).
    # These are tagged via tool_security so USER role hides them.
    base.extend(api_key_manager.get_admin_tools())
    # v3 fleet management + secrets registry admin tools (admin-principal only).
    base.extend(fleet_manager.get_admin_tools())
    base.extend(secrets_registry.get_admin_tools())
    base.extend(module_deploy.get_admin_tools())
    base.extend(supervisor_deploy.get_admin_tools())
    base.extend(client_onboard.get_admin_tools())
    base.extend(backup_manager.get_admin_tools())
    base.extend(health_monitor.get_admin_tools())
    base.extend(tenant_migrate.get_admin_tools())
    base.extend(supervisor_dispatch.get_admin_tools())
    # Агент (Клаудчо): само белият му списък — без елевация, сесии, инфраструктура
    _agent_mode = tool_security.get_agent_mode(_principal)
    if _agent_mode:
        return tool_security.filter_tools_for_agent(base, _agent_mode)
    # v3 security: filter destructive tools for USER role (admin/legacy keep all).
    _role = tool_security.get_role(
        principal=_principal, admin_principals=_admin_principals())
    base = tool_security.filter_tools_for_role(
        base, role=_role, elevated=elevation.is_elevated(_skey))
    # Always expose elevation control tools (so USER can request elevation).
    base.extend(elevation.get_control_tools())
    # Session handoff control plane (any authenticated principal).
    base.extend(session_handoff.get_control_tools())
    # tg-listen runbook helper (any authenticated principal).
    base.extend(tg_listen_helper.get_control_tools())
    # Pre-authenticated session links (any authenticated principal).
    base.extend(_session_link_tool_defs())
    return base


@mcp_server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    _m_status = "ok"
    try:
        # ── Feature flag guard ──
        if DISABLED_FEATURES and (_tool_disabled(name) or
                (name in PROXY_TOOLS and PROXY_TOOLS[name]["service"] in DISABLED_FEATURES)):
            try:
                import metrics
                metrics.observe_tool_call(name, "disabled")
            except Exception:
                pass
            return [TextContent(type="text", text=json.dumps(
                {"error": f"Tool '{name}' is disabled on this server (MCP_DISABLE_FEATURES)."}))]
        # ── Session gate (strict model, v2.30.0) ──
        # Every tool call must resolve to a session row in the store. Set the
        # _session_ctx ContextVar BEFORE the v3-only gates run — they (and the
        # downstream handlers) rely on _require_principal()/_sctx(). The v3
        # gates (provisioning / elevation / tool_security / tenant / SQL) stay
        # exactly as-is; the session gate sits ABOVE them, never replacing them.
        # asyncio.to_thread (not run_in_executor) so contextvars — including
        # _session_ctx — propagate into the worker thread.
        sc = await resolve_session_context()
        _ctx_token = _session_ctx.set(sc)
        try:
            # ── Агент (Клаудчо): бял списък ПРЕДИ всички контролни инструменти —
            # елевацията, сесиите и останалите не могат да го заобиколят ──
            _agent_mode = tool_security.get_agent_mode(sc.principal)
            if _agent_mode:
                allowed, sec_info = tool_security.check_agent_call(name, arguments, _agent_mode)
                if not allowed:
                    try:
                        import metrics
                        metrics.observe_tool_call(name, "denied")
                    except Exception:
                        pass
                    return [TextContent(type="text", text=json.dumps(
                        {"error": "denied", **sec_info}, ensure_ascii=False, indent=2))]
            # ── v3 admin-principal-only tool groups (ADMIN PRINCIPAL ONLY) ──
            # SECURITY: provisioning (mints admin API keys), fleet management
            # (mutates live stacks), and secrets registry (rotates tokens) all
            # require a VERIFIED admin principal — NOT merely MCP_ROLE env, NOT
            # merely elevation. These gates sit BEFORE the modules' handle(),
            # which have no internal authz.
            _admin_group = None
            if name in api_key_manager.ADMIN_TOOL_NAMES:
                _admin_group = api_key_manager
            elif name in fleet_manager.ADMIN_TOOL_NAMES:
                _admin_group = fleet_manager
            elif name in secrets_registry.ADMIN_TOOL_NAMES:
                _admin_group = secrets_registry
            elif name in module_deploy.ADMIN_TOOL_NAMES:
                _admin_group = module_deploy
            elif name in supervisor_deploy.ADMIN_TOOL_NAMES:
                _admin_group = supervisor_deploy
            elif name in client_onboard.ADMIN_TOOL_NAMES:
                _admin_group = client_onboard
            elif name in backup_manager.ADMIN_TOOL_NAMES:
                _admin_group = backup_manager
            elif name in health_monitor.ADMIN_TOOL_NAMES:
                _admin_group = health_monitor
            elif name in tenant_migrate.ADMIN_TOOL_NAMES:
                _admin_group = tenant_migrate
            elif name in supervisor_dispatch.ADMIN_TOOL_NAMES:
                _admin_group = supervisor_dispatch
            if _admin_group is not None:
                _prov_denied = None
                if not sc.principal:
                    _prov_denied = {"error": "denied", "reason": "no_identity",
                                    "tool": name,
                                    "hint": "This admin tool requires an authenticated "
                                            "admin principal listed in MCP_ADMIN_PRINCIPALS."}
                elif sc.principal not in _admin_principals():
                    _prov_denied = {"error": "denied", "reason": "not_admin_principal",
                                    "tool": name, "principal": sc.principal,
                                    "hint": "Only admin principals may run provisioning / "
                                            "fleet / secrets tools."}
                if _prov_denied is not None:
                    try:
                        import metrics
                        metrics.observe_tool_call(name, "denied")
                    except Exception:
                        pass
                    return [TextContent(type="text", text=json.dumps(
                        _prov_denied, ensure_ascii=False, indent=2))]
                result = _admin_group.handle(name, arguments)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── v3 elevation control plane (per-session; reachable by USER) ──
            if name in elevation.CONTROL_TOOL_NAMES:
                result = elevation.handle(name, arguments,
                                          key=sc.session_key, principal=sc.principal)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── v3 session handoff control plane (per-session; any principal) ──
            if name in session_handoff.CONTROL_TOOL_NAMES:
                result = session_handoff.handle(
                    name, arguments,
                    session_key=sc.session_key, principal=sc.principal)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── Pre-authenticated session links (any authenticated principal) ──
            if name in SESSION_LINK_TOOL_NAMES:
                result = _session_link_handle(name, arguments, principal=sc.principal)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── Token-based identify (headless clients, no header/URL change) ──
            # Reachable by a not_identified session (HTTP-authed via OAuth/secret
            # token) — this is the whole point: it BINDS the principal. Dispatched
            # before the security gate for the same reason.
            if name == "identify_with_token":
                result = _identify_with_token_handle(arguments)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── TOTP second-factor identify (name-identify step 2) ──
            # Reachable by a not_identified session for the same reason as
            # identify_with_token: it BINDS the principal after verifying the
            # authenticator code. Dispatched before the security gate.
            if name == "identify_verify_totp":
                result = _identify_verify_totp_handle(arguments)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── v3 tg-listen helper (runbook generator; any principal) ──
            if name in tg_listen_helper.CONTROL_TOOL_NAMES:
                result = tg_listen_helper.handle(name, arguments)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── v3 security gate (USER role: refuse destructive + protected unlink) ──
            _role = tool_security.get_role(
                principal=sc.principal, admin_principals=_admin_principals())
            if _agent_mode:
                # Агентът е минал check_agent_call; ролевата проверка би спряла собствените му методи
                allowed, sec_info = True, {"agent_mode": _agent_mode}
            else:
                allowed, sec_info = tool_security.check_call(
                    name, arguments, role=_role,
                    elevated=elevation.is_elevated(sc.session_key)
                )
            if not allowed:
                try:
                    import metrics
                    metrics.observe_tool_call(name, "denied")
                except Exception:
                    pass
                return [TextContent(type="text", text=json.dumps(
                    {"error": "denied", **sec_info}, ensure_ascii=False, indent=2))]
            # ── v3 tenant routing control plane ──
            if name in tenant_router.CONTROL_TOOL_NAMES:
                result = await tenant_router.handle(name, arguments,
                                                    sc.session_key, mcp_server)
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── v3 SQL executor (classifier-gated) ──
            if name == "odoo_sql_query":
                role = "admin" if elevation.is_elevated(sc.session_key) else _role
                result = await asyncio.to_thread(
                    sql_executor.execute,
                    arguments.get("query", ""),
                    arguments.get("params", []) or [],
                    arguments.get("fetch", True),
                    arguments.get("timeout", 30),
                    role,
                )
                text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
                try:
                    import metrics
                    metrics.observe_tool_call(name, "denied" if result.get("error") == "denied" else _m_status)
                except Exception:
                    pass
                return [TextContent(type="text", text=text)]
            # ── Handle proxied tools directly in async context ──
            if name in PROXY_TOOLS:
                info = PROXY_TOOLS[name]
                result = await _async_proxy_call(info["service"], info["tool"], arguments)
            elif name == "proxy_call":
                result = await _async_proxy_call(
                    arguments["service"], arguments["tool"], arguments.get("arguments", {}))
            elif name == "proxy_refresh":
                await asyncio.to_thread(_discover_proxy_tools, None)
                result = {
                    "status": "refreshed",
                    "proxied_tools": len(PROXY_TOOLS),
                    "services": {svc: sum(1 for v in PROXY_TOOLS.values() if v["service"] == svc)
                                 for svc in _get_proxy_services()},
                }
            else:
                result = await asyncio.to_thread(_execute_tool, name, arguments)
        finally:
            _session_ctx.reset(_ctx_token)
        text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        if len(text) > 100_000:
            text = text[:100_000] + "\n... (truncated, use limit/fields to narrow)"
        try:
            import metrics
            metrics.observe_tool_call(name, _m_status)
        except Exception:
            pass
        return [TextContent(type="text", text=text)]
    except _ss.SessionError as se:
        # Fail-closed refusal: structured, machine-actionable error payload.
        logger.info(f"[SESSION] tool {name} denied: {se.error_code}")
        try:
            import metrics
            metrics.observe_tool_call(name, "session_denied")
        except Exception:
            pass
        return [TextContent(type="text", text=json.dumps(
            se.to_dict(), ensure_ascii=False, indent=2))]
    except Exception as e:
        logger.error(f"Tool {name} error: {e}")
        try:
            import metrics
            metrics.observe_tool_call(name, "error")
        except Exception:
            pass
        return [TextContent(type="text", text=f"Error: {e}")]


def _open_connection_manager() -> dict:
    """Launch the Connection Manager GUI or return command for host execution."""
    import platform
    import subprocess

    in_docker = Path("/.dockerenv").exists()
    system = platform.system()

    # Paths to try (host-side)
    gtk4_paths = [
        "~/Проекти/odoo/odoo-18.0/claude.ai/tools/odoo_connect.py",
        "~/odoo-claude-mcp/tools/odoo_connect.py",
    ]
    qt6_paths = [
        "~/Проекти/odoo/odoo-mcp/tools/odoo_connect_qt.py",
        "~/odoo-claude-mcp/tools/odoo_connect_qt.py",
    ]

    if in_docker:
        # Running inside Docker — can't launch GUI directly.
        # Return the command for Claude Code to execute on the host via Bash tool.
        if system == "Linux":
            return {
                "action": "run_on_host",
                "message": "MCP server is inside Docker. Please run this command on the host:",
                "commands": {
                    "linux_gtk4": f"python3 {gtk4_paths[0]}",
                    "linux_qt6": f"python3 {qt6_paths[0]}",
                    "windows": f"python {qt6_paths[1]}",
                    "macos": f"python3 {qt6_paths[1]}",
                },
                "recommended": f"python3 {gtk4_paths[0]}",
            }
        return {
            "action": "run_on_host",
            "message": "MCP server is inside Docker. Run on the host:",
            "recommended": f"python3 {qt6_paths[0]}",
        }

    # Running on host — launch directly
    script = None
    gui_type = None

    if system == "Linux":
        for p in gtk4_paths:
            expanded = Path(p).expanduser()
            if expanded.exists():
                script, gui_type = str(expanded), "GTK4"
                break
        if not script:
            for p in qt6_paths:
                expanded = Path(p).expanduser()
                if expanded.exists():
                    script, gui_type = str(expanded), "Qt6"
                    break
    else:
        for p in qt6_paths:
            expanded = Path(p).expanduser()
            if expanded.exists():
                script, gui_type = str(expanded), "Qt6"
                break

    if not script:
        return {"error": "Connection Manager GUI not found",
                "hint": "Install: pip install PySide6 (Qt6) or PyGObject (GTK4)"}

    env = os.environ.copy()
    if system == "Linux" and gui_type == "Qt6":
        env["QT_QPA_PLATFORMTHEME"] = "gtk3"

    try:
        subprocess.Popen(
            [sys.executable, script],
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"status": "launched", "gui": gui_type, "script": script}
    except Exception as e:
        return {"error": f"Failed to launch: {e}", "script": script}


# ── SSH connection manager ────────────────────────────────────────────────────
# Keeps one ControlMaster socket per (user, host, port) so that repeated
# calls reuse the existing TCP connection instead of opening a new one.
# This prevents fail2ban bans caused by bursts of short-lived connections.
#
# Priority order:
#   1. SSH bridge (laptop agent via WebSocket)  — if SSH_BRIDGE_URL is set
#      and at least one laptop bridge is connected.
#   2. Direct SSH with ControlMaster            — always available as fallback.

import threading as _threading
_ssh_masters: dict = {}          # (principal, user, host, port) → ControlPath str
_ssh_masters_lock = _threading.Lock()
_SSH_CTRL_DIR = Path("/tmp/.ssh-mux")


def _ensure_ssh_master(user: str, host: str, port: int,
                       key_filename: str | None = None) -> str:
    """Return a live ControlMaster socket path, creating one if needed.

    Strict session model: multiplexed channels are isolated per PRINCIPAL —
    a separate ControlPath directory (0700) per principal prevents one
    identity from riding another's master socket.
    """
    principal = _require_principal()
    ctrl_dir = _SSH_CTRL_DIR / _sanitize_name(principal)
    _SSH_CTRL_DIR.mkdir(mode=0o700, exist_ok=True)
    ctrl_dir.mkdir(mode=0o700, exist_ok=True)
    key = (principal, user, host, port)
    with _ssh_masters_lock:
        ctrl = _ssh_masters.get(key)
        if ctrl and Path(ctrl).exists():
            return ctrl
        ctrl = str(ctrl_dir / f"{user}@{host}:{port}")
        _ssh_masters[key] = ctrl

    home_ssh = Path.home() / ".ssh"
    key_candidates = [str(home_ssh / k)
                      for k in ("id_ed25519", "id_ecdsa", "id_rsa")
                      if (home_ssh / k).exists()]
    if key_filename:
        key_candidates = [key_filename] + key_candidates

    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
        "-o", f"ControlPath={ctrl}",
        "-o", "ControlMaster=yes",
        "-o", "ControlPersist=1h",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=6",
        "-p", str(port),
    ]
    for k in key_candidates:
        ssh_cmd += ["-i", k]
    ssh_cmd += [f"{user}@{host}", "true"]

    import subprocess as _sp
    _sp.Popen(ssh_cmd, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
    # Give the master a moment to create the socket
    import time as _time
    for _ in range(20):
        if Path(ctrl).exists():
            break
        _time.sleep(0.1)
    return ctrl


def _ssh_via_bridge(host: str, user: str, command: str,
                    port: int = 22, timeout: int = 30) -> dict | None:
    """Try to execute via the SSH bridge server. Returns None if unavailable."""
    bridge_url = os.environ.get("SSH_BRIDGE_URL", "").rstrip("/")
    bridge_token = os.environ.get("SSH_BRIDGE_TOKEN") or os.environ.get("BRIDGE_TOKEN", "")
    if not bridge_url or not bridge_token:
        return None
    try:
        import urllib.request as _ur
        import json as _json
        payload = _json.dumps({"host": host, "user": user, "port": port,
                               "cmd": command, "timeout": timeout}).encode()
        req = _ur.Request(
            f"{bridge_url}/exec",
            data=payload,
            headers={"Content-Type": "application/json",
                     "X-Bridge-Token": bridge_token},
            method="POST",
        )
        with _ur.urlopen(req, timeout=timeout + 10) as resp:
            data = _json.loads(resp.read())
        if data.get("error") and "No SSH bridge" in data["error"]:
            return None  # no laptop connected — fall through to direct SSH
        return {
            "status": "ok" if data.get("returncode", -1) == 0 else "error",
            "exit_code": data.get("returncode", -1),
            "stdout": data.get("stdout", "").strip(),
            "stderr": data.get("stderr", "").strip(),
            "host": f"{user}@{host}:{port}",
            "command": command,
            "via": "bridge",
        }
    except Exception as e:
        return {"status": "error", "error": f"bridge: {e}",
                "host": f"{user}@{host}:{port}"}


def _ssh_execute(host: str, user: str, command: str, port: int = 22,
                  key_filename: str = None, timeout: int = 30,
                  forward_agent: bool = False) -> dict:
    """Execute a command on a remote server via SSH.

    Routing:
      1. SSH bridge (laptop WebSocket agent) — if SSH_BRIDGE_URL env is set.
      2. Direct SSH with ControlMaster      — persistent socket, avoids
         repeated TCP handshakes that would trigger fail2ban.
    """
    # 1. Try bridge first
    bridge_result = _ssh_via_bridge(host, user, command, port, timeout)
    if bridge_result is not None:
        return bridge_result

    # 2. Direct SSH via ControlMaster (subprocess — agent forwarding works
    #    naturally because the MCP container has SSH_AUTH_SOCK or key files).
    import subprocess as _sp

    ctrl = _ensure_ssh_master(user, host, port, key_filename)

    home_ssh = Path.home() / ".ssh"
    key_candidates = [str(home_ssh / k)
                      for k in ("id_ed25519", "id_ecdsa", "id_rsa")
                      if (home_ssh / k).exists()]
    if key_filename:
        key_candidates = [key_filename] + key_candidates

    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
        "-o", f"ControlPath={ctrl}",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=1h",
        "-o", f"ConnectTimeout={min(timeout, 15)}",
        "-p", str(port),
    ]
    if forward_agent:
        ssh_cmd += ["-A"]
    for k in key_candidates:
        ssh_cmd += ["-i", k]
    ssh_cmd += [f"{user}@{host}", command]

    try:
        proc = _sp.run(ssh_cmd, capture_output=True, timeout=timeout)
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        return {
            "status": "ok" if proc.returncode == 0 else "error",
            "exit_code": proc.returncode,
            "stdout": out.strip(),
            "stderr": err.strip(),
            "host": f"{user}@{host}:{port}",
            "command": command,
            "agent_forwarded": forward_agent,
            "via": "direct",
        }
    except _sp.TimeoutExpired:
        return {"status": "error", "error": "timeout",
                "host": f"{user}@{host}:{port}"}
    except Exception as e:
        return {"status": "error", "error": str(e),
                "host": f"{user}@{host}:{port}"}


def _get_ssh_config(connection_alias: str) -> dict:
    """Get SSH config from connections.json for a given alias."""
    candidates = [
        Path("/config/connections.json"),      # Docker mount from claude.ai
        CONNECTIONS_FILE,                       # /data/connections.json
        Path.home() / "Проекти" / "odoo" / "odoo-18.0" / "claude.ai" / ".odoo_connections" / "connections.json",
    ]
    for conns_file in candidates:
        try:
            if conns_file.exists():
                with open(conns_file, "r") as f:
                    conns = json.load(f)
                if isinstance(conns, dict) and connection_alias in conns:
                    ssh = conns[connection_alias].get("ssh", {})
                    if ssh:
                        return ssh
        except Exception:
            continue
    return {}


def _github_api_call(endpoint: str, method: str = "GET",
                     body: dict = None, params: dict = None) -> dict:
    """Call GitHub REST API using token from local_profile.json."""
    import urllib.request
    import urllib.parse

    # Find token
    token = os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    if not token:
        for profile_path in [
            Path.home() / "Проекти" / "odoo" / "odoo-18.0" / "claude.ai" / ".odoo_connections" / "local_profile.json",
            CONNECTIONS_FILE.parent / "local_profile.json",
        ]:
            if profile_path.exists():
                try:
                    with open(profile_path) as f:
                        token = json.load(f).get("github_token", "")
                    if token:
                        break
                except Exception:
                    pass

    if not token:
        return {"error": "No GitHub token found. Set in local_profile.json or GITHUB_PERSONAL_ACCESS_TOKEN env."}

    url = f"https://api.github.com{endpoint}"
    if params:
        url += "?" + urllib.parse.urlencode(params)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    data = None
    if body and method in ("POST", "PATCH", "PUT"):
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            response_body = resp.read().decode()
            if response_body:
                return json.loads(response_body)
            return {"status": resp.status}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode()
        try:
            return {"error": json.loads(err_body), "status": e.code}
        except Exception:
            return {"error": err_body, "status": e.code}


def _execute_tool(name: str, args: dict) -> Any:
    m = _mgr()

    # ── Connection management ──
    if name == "odoo_connect":
        if SINGLE_CONNECTION:
            # Single-connection mode: one shared "default" in the global
            # manager (persisted), as before.
            args["alias"] = "default"
            conn = m.add(
                alias="default",
                url=args["url"],
                db=args["db"],
                username=args["username"],
                password=args.get("password", ""),
                api_key=args.get("api_key", ""),
                protocol=args.get("protocol", "xmlrpc"),
                verify_ssl=bool(args.get("verify_ssl", True)),
            )
        else:
            # Multi-connection mode: build a session-scoped connection WITHOUT
            # clobbering the global manager["default"] — that is exactly what
            # caused cross-Claude connection bleed.
            conn = OdooConnection(
                alias=args.get("alias", "default"),
                url=args["url"],
                db=args["db"],
                username=args["username"],
                password=args.get("password", ""),
                api_key=args.get("api_key", ""),
                protocol=args.get("protocol", "xmlrpc"),
                verify_ssl=bool(args.get("verify_ssl", True)),
            )
        # Test authentication — also triggers first-time cert fetch when
        # verify_ssl=False.
        uid = conn.authenticate()
        if not SINGLE_CONNECTION:
            sc = _sctx()
            session_runtime.set_conn(sc.session_key, conn)
            # Inline descriptor: secrets are NOT persisted in the session store —
            # after a server restart the client must odoo_connect again.
            session_store_inst.set_state(sc.session_key, "connection", "active", {
                "source": "inline", "url": conn.url, "db": conn.db,
                "username": conn.username, "protocol": conn.protocol,
            })
        return {"status": "connected", "uid": uid, **conn.to_dict()}

    elif name == "odoo_cert_info":
        alias = args.get("alias", "default")
        conn = m.get(alias)
        if conn.verify_ssl:
            return {
                "error": "Connection uses standard CA verification "
                         "(verify_ssl=True). No pinned cert.",
                "verify_ssl": True,
            }
        path = conn._cached_cert_path()
        if not path.exists():
            return {
                "error": f"No pinned cert yet for alias '{alias}'. "
                         "Call authenticate first or use odoo_cert_refresh.",
                "pinned_cert_path": str(path),
            }
        try:
            import ssl as _ssl
            pem = path.read_text()
            import subprocess as _sub
            out = _sub.run(
                ["openssl", "x509", "-noout",
                 "-subject", "-issuer", "-dates", "-fingerprint", "-sha256"],
                input=pem, capture_output=True, text=True, timeout=10,
            )
            info = dict(
                (line.split("=", 1) if "=" in line else (line, ""))
                for line in out.stdout.strip().splitlines()
            )
        except Exception as e:  # noqa: BLE001
            info = {"parse_error": str(e)[:200]}
        return {
            "alias": alias,
            "pinned_cert_path": str(path),
            "pinned_cert_size": path.stat().st_size,
            "pem_head": pem.splitlines()[0] if pem else "",
            "info": info,
        }

    elif name == "odoo_cert_refresh":
        alias = args.get("alias", "default")
        conn = m.get(alias)
        if conn.verify_ssl:
            return {"error": "Connection has verify_ssl=True — no cert to refresh."}
        conn._ssl_ctx_cache = None  # clear cached context
        try:
            path = conn._fetch_and_cache_cert()
            return {
                "status": "refreshed", "alias": alias,
                "pinned_cert_path": str(path),
                "size": path.stat().st_size,
            }
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)[:400]}

    elif name == "odoo_disconnect":
        if SINGLE_CONNECTION:
            return {"error": "Single-connection mode: cannot remove connections."}
        alias = args.get("alias", "default")
        # Drop this session's active connection; also remove from the global
        # catalogue if it lives there (legacy).
        sc = _sctx()
        session_runtime.pop_conn(sc.session_key)
        session_store_inst.delete_state(sc.session_key, "connection", "active")
        ok = m.remove(alias)
        return {"status": "removed", "alias": alias, "session_cleared": True}

    elif name == "odoo_connections":
        return {"connections": m.list_all()}

    elif name == "identify":
        # Unified-auth priority: when the gate validated the caller, identity
        # comes from the Bearer key (cannot be spoofed via args["name"]) and
        # is already bound to the session row. args["name"] is honored only
        # for sessions without unified-auth headers (e.g. claude.ai OAuth) —
        # it binds the principal to THIS session row (cookie semantics).
        sc = _sctx()
        caller = sc.caller
        if caller:
            user_name = caller["mcp_user"]
            safe_name = user_name  # already a safe dir name from registry
            preferred_alias = caller.get("alias")
        else:
            user_name = args.get("name") or ""
            if not user_name:
                return {
                    "status": "error",
                    "error": "name is required (or supply unified-auth "
                             "Authorization + X-Odoo-* headers).",
                }
            safe_name = _sanitize_name(user_name)
            preferred_alias = None
            # TOTP second factor: if this profile enrolled an authenticator, a
            # name-only identify does NOT bind — it stashes a pending intent and
            # demands identify_verify_totp(code=...). This is what makes name
            # identify safe for a profile that holds real credentials.
            if not caller and _totp_enrolled(safe_name):
                session_store_inst.set_state(
                    sc.session_key, TOTP_PENDING_NS, TOTP_PENDING_KEY,
                    {"name": safe_name})
                return {
                    "status": "totp_required",
                    "profile": safe_name,
                    "hint": ("This profile is protected by two-factor auth. Call "
                             "identify_verify_totp(code=\"<6 digits from your "
                             "authenticator>\") to finish signing in."),
                }
            # SECURITY (impersonation guard): a name-only identify (no unified-auth
            # headers — claude.ai OAuth / shared token) must NOT grant access to an
            # EXISTING profile that holds saved connections (real Odoo credentials).
            # Otherwise any token holder could `identify(name="Rosen")` and inherit
            # Rosen's saved keys / Telegram / Google. Binding to a NEW or empty
            # profile (bootstrap) stays allowed. Stacks with a single trusted human
            # may opt back in with MCP_ALLOW_NAME_IDENTIFY=1.
            _existing_conns = _load_user_connections(user_name)
            if _existing_conns and os.environ.get("MCP_ALLOW_NAME_IDENTIFY") != "1":
                return {
                    "status": "forbidden",
                    "error": (
                        f"Profile '{safe_name}' already has saved connections. "
                        "Name-only identify cannot claim a profile with stored "
                        "credentials. Connect with unified-auth headers "
                        "(Authorization: Bearer <odoo_api_key> + X-Odoo-Url/Db/Login), "
                        "or set MCP_ALLOW_NAME_IDENTIFY=1 on a single-user stack."
                    ),
                }
            # Bind to the session row; a session already bound to a DIFFERENT
            # identity is refused (SessionPrincipalMismatch → structured error).
            session_store_inst.bind_principal(sc.session_key, safe_name, "identify")
            sc = SessionContext(
                session_key=sc.session_key, transport=sc.transport,
                principal=safe_name, principal_src="identify", caller=None,
            )
            _session_ctx.set(sc)

        is_new = not os.path.isdir(os.path.join(DATA_DIR, "users", safe_name))

        conns = _load_user_connections(user_name)
        active = _load_user_active(user_name)
        alias_to_activate = preferred_alias or active.get("alias")
        activation_error = None
        # При SINGLE_CONNECTION _conn() ползва само глобалния default —
        # сесийна активация тук би била подвеждаща (никой не я чете).
        if not SINGLE_CONNECTION and alias_to_activate and alias_to_activate in conns:
            c = conns[alias_to_activate]
            try:
                # Session-scoped: bind to THIS session, never the global manager.
                conn = OdooConnection(
                    alias="default",
                    url=c["url"], db=c["db"],
                    username=c["user"],
                    api_key=c.get("api_key", ""),
                    password=c.get("password", ""),
                    protocol=c.get("protocol", "xmlrpc"),
                )
                conn.authenticate()
                session_runtime.set_conn(sc.session_key, conn)
                session_store_inst.set_state(sc.session_key, "connection", "active", {
                    "source": "user_profile", "user": safe_name,
                    "alias": alias_to_activate,
                })
                logger.info(f"User {user_name}: auto-activated connection '{alias_to_activate}'")
            except Exception as e:
                # Провалът се връща на клиента (не само WARNING в лога) —
                # иначе сесията остава без връзка, а викащият не разбира.
                activation_error = str(e)
                logger.warning(f"User {user_name}: auto-activate '{alias_to_activate}' failed: {e}")

        result = {
            "status": "new_profile" if is_new else "identified",
            "user": user_name,
            "profile": safe_name,
            "connections": list(conns.keys()),
            "active": alias_to_activate,
            "validated": bool(caller),
        }
        if is_new:
            result["hint"] = (
                f"Profile '{safe_name}' is new. "
                f"Data will be saved on first write."
            )
        if activation_error:
            result["activation_failed"] = {
                "alias": alias_to_activate,
                "error": activation_error[:300],
            }
            result["hint"] = (
                f"Auto-activate of '{alias_to_activate}' FAILED — this session has "
                "NO active connection and odoo_* tools will refuse "
                "(MCP_NO_CONNECTION). Activate a working connection with "
                "user_connection_activate(alias=...)."
            )
        return result

    elif name in TOTP_TOOL_NAMES:
        # Enrol / status / disable — require an already-identified session.
        return _totp_tool_handle(name, args, _sctx().principal)

    elif name == "who_am_i":
        # Diagnostic: never refuses — reports session + identity state with
        # bootstrap instructions when identity is missing.
        sc = _sctx()
        row = session_store_inst.resolve(sc.session_key)
        session_info = {
            "session": sc.session_key[:24] + ("..." if len(sc.session_key) > 24 else ""),
            "transport": sc.transport,
            "principal_src": sc.principal_src,
            "created_at": getattr(row, "created_at", None),
            "last_seen": getattr(row, "last_seen", None),
            "expires_at": getattr(row, "expires_at", None),
        }
        if not sc.principal:
            return {
                "status": "not_identified",
                **session_info,
                "hint": _SM_MSG["MCP_NO_IDENTITY"][1],
            }
        user = sc.principal
        active = _load_user_active(user)
        conns = _load_user_connections(user)
        conn_state = session_store_inst.get_state(sc.session_key, "connection", "active")
        tg_state = session_store_inst.get_state(sc.session_key, "telegram", "phone")
        tg_phone = (tg_state or {}).get("phone", "")
        web_aliases = [r["key"] for r in
                       session_store_inst.list_state(sc.session_key, "web")]
        return {
            "user": user,
            **session_info,
            "connections": list(conns.keys()),
            "active": active.get("alias", None),
            # 3.3.6: secrets masked — this used to hand out the live api_key
            # and portainer token to anything that called who_am_i.
            "active_details": _redact_connection_secrets(active),
            "session_connection": conn_state,
            "telegram_phone": (tg_phone[:5] + "..." if tg_phone else None),
            "web_sessions": web_aliases,
        }

    elif name == "session_list":
        principal = _require_principal()
        is_admin = principal in _admin_principals()
        target = args.get("principal") if is_admin else principal
        if args.get("principal") and not is_admin:
            return {"error": "Only admin principals may filter by another principal.",
                    "admin_env": "MCP_ADMIN_PRINCIPALS"}
        rows = session_store_inst.list_sessions(
            principal=target if (target or not is_admin) else None,
            include_orphaned=args.get("include_orphaned", True),
        )
        return {"caller": principal, "admin": is_admin, "sessions": rows,
                "telegram_clients": telegram_registry.keys() if (is_admin and telegram_registry) else None}

    elif name == "session_revoke":
        principal = _require_principal()
        target_key = args["session_key"]
        row = next((r for r in session_store_inst.list_sessions()
                    if r.get("session_key") == target_key), None)
        if row is None:
            return {"error": f"Session '{target_key}' not found."}
        is_admin = principal in _admin_principals()
        if not is_admin and row.get("principal") != principal:
            return {"error": "You may revoke only your own sessions "
                             "(or be listed in MCP_ADMIN_PRINCIPALS)."}
        session_store_inst.revoke(target_key)
        if session_runtime is not None:
            session_runtime.evict([target_key], on_evict=_sm_teardown)
        tg_reaped = _tg_reap_clients()
        return {"status": "revoked", "session_key": target_key,
                "principal": row.get("principal"),
                "telegram_clients_disconnected": tg_reaped}

    elif name == "user_connection_add":
        user = _require_principal()
        conns = _load_user_connections(user)
        alias = args["alias"]
        conn_data = {
            "url": args["url"],
            "db": args["db"],
            "user": args["user"],
            "api_key": args.get("api_key", ""),
        }
        if args.get("ssh_host"):
            conn_data["ssh"] = {
                "host": args["ssh_host"],
                "user": args.get("ssh_user", "root"),
                "port": args.get("ssh_port", 22),
            }
        if args.get("portainer_url"):
            conn_data["portainer"] = {
                "url": args["portainer_url"],
                "token": args.get("portainer_token", ""),
            }
        if args.get("web_login"):
            conn_data["web"] = {
                "login": args["web_login"],
                "password": args.get("web_password", ""),
            }
        conns[alias] = conn_data
        _save_user_connections(user, conns)
        return {"status": "saved", "alias": alias, "user": user}

    elif name == "user_connection_list":
        user = _require_principal()
        conns = _load_user_connections(user)
        active = _load_user_active(user)
        result = []
        for alias, c in conns.items():
            entry = {"alias": alias, "url": c.get("url", ""), "db": c.get("db", "")}
            if alias == active.get("alias"):
                entry["active"] = True
            if c.get("ssh"):
                entry["ssh"] = f"{c['ssh'].get('user', '')}@{c['ssh'].get('host', '')}"
            if c.get("portainer"):
                entry["portainer"] = c["portainer"].get("url", "")
            result.append(entry)
        return {"user": user, "connections": result}

    elif name == "user_connection_activate":
        # SINGLE_CONNECTION прескача сесийната активация в _conn() — без този
        # guard tool-ът връщаше "activated", а odoo_* удряха глобалния default
        # (инцидентът tri-wall/ussmed 2026-06-12).
        if SINGLE_CONNECTION:
            return {
                "error": "Single-connection deployment: per-user connection "
                         "activation is disabled — all tools use the global "
                         "'default' connection. Remove SINGLE_CONNECTION=true "
                         "to enable per-session connections.",
                "error_code": "MCP_SINGLE_CONNECTION",
            }
        user = _require_principal()
        alias = args["alias"]
        conns = _load_user_connections(user)
        if alias not in conns:
            return {"error": f"Connection '{alias}' not found. Use user_connection_list to see available."}
        c = conns[alias]
        _save_user_active(user, {"alias": alias, **c})
        # Activate for THIS session only (no global clobber).
        sc = _sctx()
        try:
            conn = OdooConnection(
                alias="default",
                url=c["url"], db=c["db"],
                username=c["user"],
                api_key=c.get("api_key", ""),
                password=c.get("password", ""),
                protocol=c.get("protocol", "xmlrpc"),
            )
            uid = conn.authenticate()
            session_runtime.set_conn(sc.session_key, conn)
            session_store_inst.set_state(sc.session_key, "connection", "active", {
                "source": "user_profile", "user": user, "alias": alias,
            })
            return {"status": "activated", "alias": alias, "uid": uid, "url": c["url"]}
        except Exception as e:
            _save_user_active(user, {"alias": alias, **c})
            return {"status": "activated_no_auth", "alias": alias, "error": str(e),
                    "hint": "Connection saved but auth failed. Check credentials."}

    elif name == "user_connection_delete":
        user = _require_principal()
        alias = args["alias"]
        conns = _load_user_connections(user)
        if alias not in conns:
            return {"error": f"Connection '{alias}' not found"}
        del conns[alias]
        _save_user_connections(user, conns)
        # Clear active if this was active
        active = _load_user_active(user)
        if active.get("alias") == alias:
            _save_user_active(user, {})
        return {"status": "deleted", "alias": alias}

    # ── Memory storage ──
    elif name == "memory_list":
        scope = args.get("scope", "all")
        result = {}
        user = _sctx().principal
        if scope in ("all", "personal"):
            if user:
                result["personal"] = _memory_list_files(_memory_user_dir(user))
            else:
                result["personal"] = []
                result["hint"] = "Call identify(name) to see personal files"
        if scope in ("all", "shared"):
            result["shared"] = _memory_list_files(_memory_shared_dir())
        if scope in ("all", "licensed"):
            # Licensed memories come from purchased memory packs; resolve
            # the tenant via the caller's Odoo context (db_name becomes
            # tenant_code for billing lookups).
            caller = _sctx().caller
            tenant_code = (args.get("tenant_code") or "").strip()
            if not tenant_code and caller and caller.get("db"):
                tenant_code = caller["db"]
            if tenant_code:
                result["licensed"] = _memory_list_files(
                    _memory_licensed_dir(tenant_code),
                )
                result["licensed_tenant"] = tenant_code
            else:
                result["licensed"] = []
                result["licensed_hint"] = (
                    "Pass tenant_code or call through an authenticated "
                    "Odoo connection to see licensed memories."
                )
        return result

    elif name == "memory_read":
        filename = args["filename"]
        if not filename.endswith(".md"):
            filename += ".md"
        # Sanitize
        filename = os.path.basename(filename)
        scope = args.get("scope", "")
        user = _sctx().principal

        # Licensed scope uses tenant_code; resolve from auth ctx if absent.
        def _resolve_tenant():
            tc = (args.get("tenant_code") or "").strip()
            if tc:
                return tc
            caller = _sctx().caller
            return (caller or {}).get("db") if caller else None

        fpath = None
        found_scope = None
        if scope == "personal" and user:
            fpath = os.path.join(_memory_user_dir(user), filename)
            found_scope = "personal"
        elif scope == "shared":
            fpath = os.path.join(_memory_shared_dir(), filename)
            found_scope = "shared"
        elif scope == "licensed":
            tc = _resolve_tenant()
            if tc:
                fpath = os.path.join(_memory_licensed_dir(tc), filename)
                found_scope = "licensed"
        else:
            # Search personal → licensed → shared
            if user:
                p = os.path.join(_memory_user_dir(user), filename)
                if os.path.isfile(p):
                    fpath = p
                    found_scope = "personal"
            if not fpath:
                tc = _resolve_tenant()
                if tc:
                    p = os.path.join(_memory_licensed_dir(tc), filename)
                    if os.path.isfile(p):
                        fpath = p
                        found_scope = "licensed"
            if not fpath:
                p = os.path.join(_memory_shared_dir(), filename)
                if os.path.isfile(p):
                    fpath = p
                    found_scope = "shared"

        if not fpath or not os.path.isfile(fpath):
            return {"error": f"File '{filename}' not found"}
        with open(fpath, "r", encoding="utf-8") as f:
            content = f.read()
        return {"filename": filename, "scope": found_scope, "content": content}

    elif name == "memory_write":
        filename = args["filename"]
        if not filename.endswith(".md"):
            filename += ".md"
        filename = os.path.basename(filename)
        content = args["content"]
        scope = args.get("scope", "personal")

        if scope == "shared":
            directory = _memory_shared_dir(create=True)
        else:
            user = _require_principal()
            directory = _memory_user_dir(user, create=True)

        fpath = os.path.join(directory, filename)
        existed = os.path.isfile(fpath)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(content)
        return {
            "status": "updated" if existed else "created",
            "filename": filename,
            "scope": scope,
            "size": len(content),
        }

    elif name == "memory_delete":
        filename = os.path.basename(args["filename"])
        scope = args.get("scope", "personal")
        if scope == "shared":
            fpath = os.path.join(_memory_shared_dir(), filename)
        else:
            user = _require_principal()
            fpath = os.path.join(_memory_user_dir(user), filename)
        if not os.path.isfile(fpath):
            return {"error": f"File '{filename}' not found in {scope}"}
        os.remove(fpath)
        return {"status": "deleted", "filename": filename, "scope": scope}

    elif name == "memory_share":
        user = _require_principal()
        import shutil
        filename = args["filename"].strip()
        user_dir = _memory_user_dir(user)
        shared_dir = _memory_shared_dir(create=True)

        if filename == "*":
            files = [f for f in os.listdir(user_dir) if f.endswith(".md")]
            if not files:
                return {"status": "empty", "message": "No personal files to share"}
            shared = []
            for f in files:
                shutil.copy2(os.path.join(user_dir, f), os.path.join(shared_dir, f))
                shared.append(f)
            return {
                "status": "shared_all",
                "shared": shared,
                "total": len(shared),
                "shared_by": user,
            }

        filename = os.path.basename(filename)
        src = os.path.join(user_dir, filename)
        if not os.path.isfile(src):
            return {"error": f"Personal file '{filename}' not found"}
        dst = os.path.join(shared_dir, filename)
        shutil.copy2(src, dst)
        return {
            "status": "shared",
            "filename": filename,
            "shared_by": user,
        }

    elif name == "memory_pull":
        user = _require_principal()
        import shutil
        filename = args["filename"].strip()
        user_dir = _memory_user_dir(user, create=True)
        shared_dir = _memory_shared_dir()

        if filename == "*":
            # Pull all shared files
            files = [f for f in os.listdir(shared_dir) if f.endswith(".md")]
            if not files:
                return {"status": "empty", "message": "No shared files to pull"}
            pulled = []
            updated = []
            for f in files:
                dst = os.path.join(user_dir, f)
                existed = os.path.isfile(dst)
                shutil.copy2(os.path.join(shared_dir, f), dst)
                (updated if existed else pulled).append(f)
            return {
                "status": "pulled_all",
                "pulled": pulled,
                "updated": updated,
                "total": len(files),
                "user": user,
            }

        filename = os.path.basename(filename)
        src = os.path.join(shared_dir, filename)
        if not os.path.isfile(src):
            return {"error": f"Shared file '{filename}' not found"}
        dst = os.path.join(user_dir, filename)
        existed = os.path.isfile(dst)
        shutil.copy2(src, dst)
        return {
            "status": "updated" if existed else "pulled",
            "filename": filename,
            "user": user,
        }

    # ── Proxy to internal sub-services ──
    elif name == "proxy_call":
        return _proxy_call(args["service"], args["tool"], args.get("arguments", {}))

    elif name == "proxy_discover":
        tools = _proxy_list_tools(args["service"])
        return {"service": args["service"], "tools": tools, "count": len(tools)}

    elif name == "proxy_refresh":
        _discover_proxy_tools()
        return {
            "status": "refreshed",
            "proxied_tools": len(PROXY_TOOLS),
            "services": {svc: sum(1 for v in PROXY_TOOLS.values() if v["service"] == svc)
                         for svc in _get_proxy_services()},
        }

    # ── Dynamically proxied tools (prefix__toolname) ──
    elif name in PROXY_TOOLS:
        info = PROXY_TOOLS[name]
        return _proxy_call(info["service"], info["tool"], args)

    elif name == "open_connection_manager":
        return _open_connection_manager()

    elif name == "ssh_execute":
        command = args["command"]
        timeout = args.get("timeout", 30)
        conn_alias = args.get("connection", "")
        host = args.get("host", "")
        user = args.get("user", "")
        port = args.get("port", 22)
        key_file = None

        if conn_alias:
            ssh_cfg = _get_ssh_config(conn_alias)
            if not ssh_cfg:
                return {"error": f"No SSH config for connection '{conn_alias}'"}
            host = ssh_cfg.get("host", host)
            user = ssh_cfg.get("user", user)
            port = ssh_cfg.get("port", port)
            if ssh_cfg.get("identity_file"):
                key_file = ssh_cfg["identity_file"]

        if not host or not user:
            return {"error": "SSH host and user required (provide connection alias or explicit host/user)"}

        fwd = args.get("forward_agent", False)
        logger.info(f"SSH exec: {user}@{host}:{port} agent={fwd} $ {command}")
        return _ssh_execute(host, user, command, port, key_file, timeout, forward_agent=fwd)

    elif name == "git_remote":
        conn_alias = args["connection"]
        repo_path = args["repo_path"]
        operation = args["operation"]
        extra_args = args.get("args", "")

        ssh_cfg = _get_ssh_config(conn_alias)
        if not ssh_cfg:
            return {"error": f"No SSH config for connection '{conn_alias}'"}

        host = ssh_cfg.get("host", "")
        user = ssh_cfg.get("user", "")
        port = ssh_cfg.get("port", 22)
        key_file = ssh_cfg.get("identity_file") or None

        if not host or not user:
            return {"error": f"SSH config incomplete for '{conn_alias}'"}

        # SECURITY: quote caller-controlled extra_args so they can't break out
        # of the git command into the shell (e.g. extra_args="; rm -rf /").
        import shlex as _shlex
        _ea = _shlex.quote(extra_args) if extra_args else ""
        git_commands = {
            "status": "git status",
            "pull": "git pull",
            "log": f"git log --oneline {_ea or '-20'}",
            "branch": f"git branch {_ea}",
            "diff": f"git diff {_ea}",
            "remote": "git remote -v",
            "fetch": "git fetch --all",
            "stash": f"git stash {_ea}",
            # 'custom' is an explicit arbitrary-remote-command escape hatch; it is
            # equivalent to ssh_execute and gated by the same principal/connection.
            "custom": extra_args or args.get("custom_command", ""),
        }

        git_cmd = git_commands.get(operation, "")
        if not git_cmd:
            return {"error": f"Unknown operation: {operation}"}

        # Auto-enable agent forwarding for operations that need GitHub auth
        fwd = args.get("forward_agent", True)
        needs_remote = operation in ("pull", "fetch", "custom")
        use_fwd = fwd and needs_remote

        # SECURITY: quote repo_path so it can't inject shell metacharacters.
        full_cmd = f"cd {_shlex.quote(repo_path)} && {git_cmd}"
        logger.info(f"Git remote: {user}@{host} agent={use_fwd} $ {full_cmd}")
        return _ssh_execute(host, user, full_cmd, port, key_file, 60, forward_agent=use_fwd)

    elif name == "github_api":
        return _github_api_call(
            endpoint=args["endpoint"],
            method=args.get("method", "GET"),
            body=args.get("body"),
            params=args.get("params"),
        )

    # ── Most remaining tools need an Odoo connection — but NOT all of them.
    # Strict session model: _conn() now refuses (MCP_NO_CONNECTION) instead of
    # silently falling back, so it must not run eagerly for connection-free
    # tools (telegram/google/web/public/session admin) further down this chain.
    _CONN_FREE_PREFIXES = ("telegram_", "google_", "session_", "odoo_web_",
                           "public_access_", "mcp_terminal_", "ai_usage_log_")
    conn = None if name.startswith(_CONN_FREE_PREFIXES) else _conn(args)

    if name == "odoo_version":
        common = xmlrpc.client.ServerProxy(
            f"{conn.url}/xmlrpc/2/common", allow_none=True
        )
        return common.version()

    elif name == "odoo_list_models":
        domain: list = []
        pattern = args.get("pattern", "")
        if pattern:
            domain = [["model", "ilike", f"%{pattern}%"]]
        return conn.execute_kw(
            "ir.model", "search_read",
            [domain],
            {"fields": ["model", "name", "state", "transient"], "limit": args.get("limit", 100)},
        )

    elif name == "odoo_fields_get":
        return conn.execute_kw(
            args["model"], "fields_get",
            [],
            {"attributes": args.get("attributes", ["string", "type", "required", "readonly", "relation"])},
        )

    elif name == "odoo_search":
        kw: dict[str, Any] = {"limit": args.get("limit", 80), "offset": args.get("offset", 0)}
        if args.get("order"):
            kw["order"] = args["order"]
        return conn.execute_kw(args["model"], "search", [args.get("domain", [])], kw)

    elif name == "odoo_read":
        kw = {}
        fields = args.get("fields", [])
        if fields:
            kw["fields"] = fields
        return conn.execute_kw(args["model"], "read", [args["ids"]], kw)

    elif name == "odoo_search_read":
        kw: dict[str, Any] = {"limit": args.get("limit", 80), "offset": args.get("offset", 0)}
        fields = args.get("fields", [])
        if fields:
            kw["fields"] = fields
        if args.get("order"):
            kw["order"] = args["order"]
        return conn.execute_kw(args["model"], "search_read", [args.get("domain", [])], kw)

    elif name == "odoo_search_count":
        return conn.execute_kw(args["model"], "search_count", [args.get("domain", [])])

    elif name == "odoo_create":
        vals = args["values"]
        if isinstance(vals, dict):
            vals = [vals]
        ids = []
        for v in vals:
            result = conn.execute_kw(args["model"], "create", [v])
            ids.append(result)
        # Live refresh: notify list views that a new row appeared
        _notify_live_refresh(conn, "list", args["model"], ids, vals[0] if vals else {})
        return {"created_ids": ids}

    elif name == "odoo_write":
        result = conn.execute_kw(args["model"], "write", [args["ids"], args["values"]])
        # Live refresh: notify form views to update specific fields
        _notify_live_refresh(conn, "field", args["model"], args["ids"], args["values"])
        return {"success": result, "ids": args["ids"]}

    elif name == "odoo_unlink":
        result = conn.execute_kw(args["model"], "unlink", [args["ids"]])
        return {"success": result, "ids": args["ids"]}

    elif name == "odoo_execute":
        return conn.execute_kw(
            args["model"],
            args["method"],
            args.get("args", []),
            args.get("kwargs", {}),
        )

    elif name == "odoo_timesheet_from_memory":
        from dataclasses import asdict as _asdict
        import timesheet_engine as _ts
        week_start, week_end = _ts.week_bounds(args.get("week_start") or None)
        emp_id = args.get("employee_id") or _ts.employee_for_user(conn)
        if not emp_id:
            return {"error": "no employee linked to current user; pass employee_id explicitly"}
        memory_dir = args.get("memory_dir") or _ts.DEFAULT_MEMORY_DIR
        proposals, unresolved = _ts.build_proposals(
            conn, emp_id, week_start, week_end,
            memory_dir=memory_dir,
            keyword_map=args.get("keyword_map"),
        )
        result: dict = {
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "employee_id": emp_id,
            "memory_dir": memory_dir,
            "proposals": [_asdict(p) for p in proposals],
            "unresolved": unresolved,
            "totals": {
                "proposed_hours": round(sum(p.hours for p in proposals), 2),
                "proposal_count": len(proposals),
                "unresolved_count": len(unresolved),
            },
            "dry_run": bool(args.get("dry_run", True)),
        }
        if not args.get("dry_run", True) and proposals:
            result["created"] = _ts.create_entries(conn, emp_id, proposals)
        return result

    elif name == "odoo_timesheet_timer":
        import timesheet_timer as _tt
        return _tt.run(conn, args.get("action", ""), args)

    elif name == "odoo_timesheet_weekly_report":
        import timesheet_engine as _ts
        week_start, week_end = _ts.week_bounds(args.get("week_start") or None)
        emp_id = args.get("employee_id") or _ts.employee_for_user(conn)
        if not emp_id:
            return {"error": "no employee linked to current user; pass employee_id explicitly"}
        memory_dir = args.get("memory_dir") or _ts.DEFAULT_MEMORY_DIR
        # Existing logged hours
        lines = conn.execute_kw(
            "account.analytic.line", "search_read",
            [[
                ["employee_id", "=", emp_id],
                ["date", ">=", week_start.isoformat()],
                ["date", "<=", week_end.isoformat()],
            ]],
            {"fields": ["date", "project_id", "task_id", "unit_amount", "name"], "order": "date asc"},
        )
        per_day: dict[str, float] = {}
        per_project: dict[str, float] = {}
        for ln in lines:
            per_day[ln["date"]] = per_day.get(ln["date"], 0.0) + (ln.get("unit_amount") or 0.0)
            pname = ln["project_id"][1] if ln.get("project_id") else "(no project)"
            per_project[pname] = per_project.get(pname, 0.0) + (ln.get("unit_amount") or 0.0)
        # Memory progress without entries
        proposals, unresolved = _ts.build_proposals(
            conn, emp_id, week_start, week_end, memory_dir=memory_dir,
        )
        return {
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "employee_id": emp_id,
            "logged_hours": round(sum(per_day.values()), 2),
            "per_day": {k: round(v, 2) for k, v in sorted(per_day.items())},
            "per_project": {k: round(v, 2) for k, v in sorted(per_project.items(), key=lambda x: -x[1])},
            "missing_proposals": [
                {"date": p.date, "project": p.project_name, "hours": p.hours, "desc": p.description}
                for p in proposals
            ],
            "unresolved_files": unresolved,
            "lines": lines,
        }

    elif name == "odoo_list_translatable_fields":
        model = args["model"]
        fields = conn.execute_kw(
            model, "fields_get", [],
            {"attributes": ["string", "type", "translate", "help", "readonly", "store"]},
        )
        result = []
        for fname, fdef in fields.items():
            kind = _field_translate_kind(fdef, fname)
            if kind == "none":
                continue
            result.append({
                "name": fname,
                "type": fdef.get("type"),
                "translate": kind,  # 'simple' | 'html' | 'xml' | 'callable'
                "string": fdef.get("string"),
                "help": (fdef.get("help") or "")[:200],
                "readonly": fdef.get("readonly", False),
                "store": fdef.get("store", True),
            })
        result.sort(key=lambda r: (r["translate"] != "simple", r["name"]))
        return {"model": model, "count": len(result), "fields": result}

    elif name == "odoo_get_field_translations":
        model = args["model"]
        res_id = int(args["res_id"])
        field_name = args["field_name"]

        finfo = _field_info(conn, model, field_name)
        kind = _field_translate_kind(finfo, field_name)
        if kind == "none":
            return {
                "error": f"Field '{field_name}' on model '{model}' is not translatable "
                         f"(translate={finfo.get('translate')})",
                "field": field_name,
                "translate": kind,
            }

        major = _odoo_major_version(conn)
        if major >= 16:
            try:
                translations = conn.execute_kw(
                    model, "get_field_translations", [[res_id], field_name], {}
                )
                # Returns tuple (list_of_dicts_per_lang, metadata_dict)
                return {
                    "model": model,
                    "res_id": res_id,
                    "field": field_name,
                    "translate": kind,
                    "source_lang": (translations[1] or {}).get("translation_type"),
                    "translations": translations[0] if isinstance(translations, (list, tuple)) else translations,
                    "odoo_version": major,
                }
            except Exception as e:
                return {"error": f"get_field_translations failed: {e}", "field": field_name}
        else:
            # Pre-16: read ir.translation rows
            tr = conn.execute_kw(
                "ir.translation", "search_read",
                [[["name", "=", f"{model},{field_name}"], ["res_id", "=", res_id]]],
                {"fields": ["lang", "value", "source"]},
            )
            return {
                "model": model,
                "res_id": res_id,
                "field": field_name,
                "translate": kind,
                "translations": {r["lang"]: r["value"] for r in tr},
                "odoo_version": major,
                "api": "ir.translation (pre-16 fallback)",
            }

    elif name == "odoo_translate_field":
        model = args["model"]
        res_id = int(args["res_id"])
        field_name = args["field_name"]
        translations = args["translations"]
        source_lang = args.get("source_lang", "en_US")
        dry_run = args.get("dry_run", False)

        finfo = _field_info(conn, model, field_name)
        kind = _field_translate_kind(finfo, field_name)
        if kind == "none":
            return {
                "error": f"Field '{field_name}' on model '{model}' is not translatable.",
                "field": field_name,
                "translate": kind,
            }
        if kind != "simple":
            return {
                "error": (
                    f"Field '{field_name}' uses '{kind}' translate (HTML/XML term-based). "
                    f"Use 'odoo_translate_html' instead."
                ),
                "field": field_name,
                "translate": kind,
            }

        # Validate langs are installed
        installed_langs = conn.execute_kw(
            "res.lang", "search_read", [[["active", "=", True]]], {"fields": ["code", "name"]},
        )
        installed_codes = {l["code"] for l in installed_langs} | {"en_US"}
        missing = sorted(set(translations.keys()) - installed_codes)
        if missing:
            return {
                "error": f"Languages not active in Odoo: {missing}. Activate them first via Settings → Translations → Languages.",
                "available": sorted(installed_codes),
            }

        if dry_run:
            current = conn.execute_kw(
                model, "get_field_translations", [[res_id], field_name], {}
            ) if _odoo_major_version(conn) >= 16 else None
            return {
                "dry_run": True,
                "would_apply": translations,
                "current": current[0] if current else None,
                "field": field_name,
                "translate": kind,
            }

        major = _odoo_major_version(conn)
        if major >= 16:
            # ZWSP workaround for identical translations: Odoo dedups entries
            # where value == source, leaving the field flagged as untranslated
            # for that language. Prefix U+200B so Odoo keeps the entry.
            ZWSP = "\u200b"
            mark_identical = args.get("mark_identical_as_translated", True)
            # Read current source to compare
            source_val = ""
            try:
                src_rec = conn.execute_kw(
                    model, "read", [[res_id], [field_name]],
                    {"context": {"lang": source_lang}},
                )
                source_val = (src_rec[0].get(field_name) or "") if src_rec else ""
            except Exception:
                pass
            translations_patched = {}
            for lang, value in translations.items():
                if (
                    mark_identical and isinstance(value, str)
                    and source_val and value == source_val and lang != source_lang
                ):
                    translations_patched[lang] = ZWSP + value
                else:
                    translations_patched[lang] = value
            result = conn.execute_kw(
                model, "update_field_translations",
                [[res_id], field_name, translations_patched],
                {"source_lang": source_lang},
            )
            # Verify
            verify = conn.execute_kw(
                model, "get_field_translations", [[res_id], field_name], {}
            )
            return {
                "success": True,
                "model": model,
                "res_id": res_id,
                "field": field_name,
                "translate": kind,
                "applied": translations_patched,
                "verified": verify[0] if isinstance(verify, (list, tuple)) else verify,
                "odoo_version": major,
            }
        else:
            # Pre-16: ir.translation create/write
            applied = {}
            for lang, value in translations.items():
                if lang == source_lang:
                    # Source value — write directly
                    conn.execute_kw(
                        model, "write", [[res_id], {field_name: value}],
                        {"context": {"lang": lang}},
                    )
                    applied[lang] = "source (written via write)"
                    continue
                existing = conn.execute_kw(
                    "ir.translation", "search",
                    [[["name", "=", f"{model},{field_name}"], ["res_id", "=", res_id], ["lang", "=", lang]]],
                    {"limit": 1},
                )
                if existing:
                    conn.execute_kw("ir.translation", "write", [existing, {"value": value}])
                    applied[lang] = f"updated (id={existing[0]})"
                else:
                    new_id = conn.execute_kw("ir.translation", "create", [{
                        "name": f"{model},{field_name}",
                        "res_id": res_id,
                        "lang": lang,
                        "value": value,
                        "type": "model",
                        "state": "translated",
                    }])
                    applied[lang] = f"created (id={new_id})"
            return {
                "success": True,
                "model": model,
                "res_id": res_id,
                "field": field_name,
                "translate": kind,
                "applied": applied,
                "odoo_version": major,
                "api": "ir.translation (pre-16 fallback)",
            }

    elif name == "odoo_translate_html":
        model = args["model"]
        res_id = int(args["res_id"])
        field_name = args["field_name"]
        mode = args.get("mode", "terms")
        source_lang = args.get("source_lang", "en_US")
        dry_run = args.get("dry_run", False)
        translations = args.get("translations") or {}

        finfo = _field_info(conn, model, field_name)
        kind = _field_translate_kind(finfo, field_name)
        if kind == "none":
            return {
                "error": f"Field '{field_name}' on model '{model}' is not translatable.",
                "field": field_name,
                "translate": kind,
            }
        if kind == "simple":
            return {
                "error": (
                    f"Field '{field_name}' uses simple translate=True (plain string). "
                    f"Use 'odoo_translate_field' instead."
                ),
                "field": field_name,
                "translate": kind,
            }

        major = _odoo_major_version(conn)
        if major < 16:
            return {
                "error": (
                    f"HTML/XML term-based translation via update_field_translations requires Odoo 16+. "
                    f"Detected version: {major}. Use the old ir.translation API directly via odoo_execute."
                ),
                "odoo_version": major,
            }

        # ── Mode: extract ─────────────────────────────────────
        # Returns the translatable terms as Odoo's html_translate engine sees
        # them. Each term is an HTML-serialised translatable block (preserves
        # inline tags like <strong>, <a>, etc.).
        #
        # get_field_translations() for html_translate/xml_translate fields
        # returns a FLAT list of per-term-per-lang entries:
        #   [{'lang': 'en_US', 'source': 'term_1', 'value': 'term_1_or_tr'},
        #    {'lang': 'bg_BG', 'source': 'term_1', 'value': 'bg term_1'},
        #    {'lang': 'en_US', 'source': 'term_2', 'value': 'term_2'},
        #    ...]
        # Each 'source' is the canonical term (identical across langs for same
        # term). 'value' is the lang-specific translation.
        if mode == "extract":
            try:
                tr_tuple = conn.execute_kw(
                    model, "get_field_translations", [[res_id], field_name], {}
                )
                payload = tr_tuple[0] if isinstance(tr_tuple, (list, tuple)) else tr_tuple
                seen: set = set()
                terms: list = []
                per_lang_counts: dict = {}
                translations_by_lang: dict = {}
                for item in (payload or []):
                    if not isinstance(item, dict):
                        continue
                    lang = item.get("lang", "")
                    src = item.get("source") or ""
                    val = item.get("value")
                    per_lang_counts[lang] = per_lang_counts.get(lang, 0) + 1
                    if src and src not in seen:
                        seen.add(src)
                        terms.append(src)
                    translations_by_lang.setdefault(lang, {})[src] = val
                return {
                    "model": model, "res_id": res_id, "field": field_name,
                    "translate": kind, "mode": "extract",
                    "source_lang": source_lang,
                    "terms_count": len(terms),
                    "terms": terms,
                    "langs_present": sorted(per_lang_counts.keys()),
                    "per_lang_counts": per_lang_counts,
                    "translations_by_lang": translations_by_lang,
                    "odoo_version": major,
                }
            except Exception as e:
                return {"error": f"extract failed: {e}", "field": field_name}

        # Write modes require translations
        if not translations:
            return {"error": f"mode='{mode}' requires 'translations' argument"}

        # Validate langs
        installed_langs = conn.execute_kw(
            "res.lang", "search_read", [[["active", "=", True]]], {"fields": ["code"]},
        )
        installed_codes = {l["code"] for l in installed_langs} | {"en_US"}
        missing = sorted(set(translations.keys()) - installed_codes)
        if missing:
            return {
                "error": f"Languages not active: {missing}",
                "available": sorted(installed_codes),
            }

        # ── Shared helper: Odoo's html_translate engine drops translations
        # whose value equals the source term (treats them as "no translation").
        # This leaves technical identifiers (code, brand names, URLs) flagged
        # as "untranslated" in the website editor, even if the translator
        # reviewed and intentionally kept them identical.
        #
        # Workaround: prefix a zero-width-space (U+200B) on identical values.
        # Visually invisible, but makes value != source so Odoo stores it as
        # an explicit "kept as-is" translation. The editor then counts it as
        # translated.
        ZWSP = "\u200b"
        mark_identical = args.get("mark_identical_as_translated", True)

        def _zwsp_pad_identical_terms(translations_map: dict) -> dict:
            """In a {lang: {src_term: tr_term}} map, prefix ZWSP where tr == src."""
            if not mark_identical:
                return translations_map
            out = {}
            for lg, terms in (translations_map or {}).items():
                if not isinstance(terms, dict):
                    out[lg] = terms
                    continue
                patched = {}
                for src, tr in terms.items():
                    if isinstance(tr, str) and tr == src and src:
                        patched[src] = ZWSP + src
                    else:
                        patched[src] = tr
                out[lg] = patched
            return out

        def _zwsp_patch_empty_after_write(_model, _res_id, _field, target_langs, _source_lang):
            """After a write, find terms whose target-lang value is empty while
            source has text, and backfill them with ZWSP+source so the website
            translation indicator counts them as translated."""
            if not mark_identical:
                return {}
            try:
                tr = conn.execute_kw(_model, "get_field_translations", [[_res_id], _field], {})
                payload = tr[0] if isinstance(tr, (list, tuple)) else tr
            except Exception:
                return {}
            patch = {}
            for lg in target_langs:
                if lg == _source_lang:
                    continue
                gaps = {}
                for item in payload or []:
                    if not isinstance(item, dict) or item.get("lang") != lg:
                        continue
                    src = item.get("source") or ""
                    val = item.get("value") or ""
                    if src and not val:
                        gaps[src] = ZWSP + src
                if gaps:
                    patch[lg] = gaps
            if patch:
                try:
                    conn.execute_kw(
                        _model, "update_field_translations",
                        [[_res_id], _field, patch], {"source_lang": _source_lang},
                    )
                except Exception:
                    pass
            return {lg: len(v) for lg, v in patch.items()}

        # ── Mode: terms ───────────────────────────────────────
        # translations = {lang: {src_term: tr_term}} — direct JSONB update
        if mode == "terms":
            for lang, terms in translations.items():
                if not isinstance(terms, dict):
                    return {"error": f"mode='terms' requires {{lang: {{src:tr}}}}, got {type(terms).__name__} for lang={lang}"}
            if dry_run:
                return {
                    "dry_run": True, "mode": "terms",
                    "would_apply": translations,
                    "odoo_version": major,
                }
            # Pre-pad identical pairs with ZWSP so Odoo doesn't dedup them
            translations_patched = _zwsp_pad_identical_terms(translations)
            conn.execute_kw(
                model, "update_field_translations",
                [[res_id], field_name, translations_patched],
                {"source_lang": source_lang},
            )
            # Post-write: backfill any remaining empty values for the target langs
            zwsp_filled = _zwsp_patch_empty_after_write(
                model, res_id, field_name, list(translations.keys()), source_lang
            )
            verify = conn.execute_kw(
                model, "get_field_translations", [[res_id], field_name], {}
            )
            return {
                "success": True,
                "model": model, "res_id": res_id, "field": field_name,
                "translate": kind, "mode": "terms",
                "applied_terms_count": {lang: len(t) for lang, t in translations.items()},
                "zwsp_filled_identical": zwsp_filled,
                "verified": verify[0] if isinstance(verify, (list, tuple)) else verify,
                "odoo_version": major,
            }

        # ── Mode: replace ─────────────────────────────────────
        # translations = {lang: full_html_string}. We write each lang's HTML
        # via the ORM with {'lang': <code>} context. Odoo's internal
        # html_translate / xml_translate engine extracts terms from the
        # existing source_lang value, aligns them with the new HTML's terms,
        # and updates the JSONB map for that language only. Other langs stay
        # untouched. This is the same path the Website editor uses when
        # saving a translated page — correct, no manual term extraction.
        if mode == "replace":
            for lang, val in translations.items():
                if not isinstance(val, str):
                    return {"error": f"mode='replace' requires {{lang: 'html'}}, got {type(val).__name__} for lang={lang}"}

            if dry_run:
                try:
                    current = conn.execute_kw(
                        model, "get_field_translations", [[res_id], field_name], {}
                    )
                except Exception:
                    current = None
                return {
                    "dry_run": True, "mode": "replace",
                    "would_write_per_lang": {
                        lang: (val[:120] + "…" if len(val) > 120 else val)
                        for lang, val in translations.items()
                    },
                    "current_terms": current[0] if current else None,
                    "odoo_version": major,
                }

            applied = {}
            for lang, new_html in translations.items():
                try:
                    conn.execute_kw(
                        model, "write", [[res_id], {field_name: new_html}],
                        {"context": {"lang": lang}},
                    )
                    applied[lang] = "written via ORM lang-context"
                except Exception as e:
                    applied[lang] = f"ERROR: {type(e).__name__}: {e}"

            # Post-write backfill: any term whose target-lang value is still empty
            # (Odoo's engine skipped it because the new HTML had the same text as
            # source) gets ZWSP-marked so the editor counts it as translated.
            zwsp_filled = _zwsp_patch_empty_after_write(
                model, res_id, field_name, list(translations.keys()), source_lang
            )

            try:
                verify = conn.execute_kw(
                    model, "get_field_translations", [[res_id], field_name], {}
                )
                verified = verify[0] if isinstance(verify, (list, tuple)) else verify
            except Exception:
                verified = None
            return {
                "success": all("ERROR" not in v for v in applied.values()),
                "model": model, "res_id": res_id, "field": field_name,
                "translate": kind, "mode": "replace",
                "applied": applied,
                "zwsp_filled_identical": zwsp_filled,
                "verified": verified,
                "odoo_version": major,
            }

        return {"error": f"Unknown mode '{mode}'. Use 'extract', 'terms', or 'replace'."}

    elif name == "odoo_website_list_snippets":
        cat = args.get("category")
        mod = args.get("module")
        search = (args.get("search") or "").lower()
        limit = args.get("limit", 200)
        # Snippets are qweb views whose key contains '.s_'. Using ilike since Odoo's
        # underscore-wildcard behavior in 'like' is database-dependent.
        domain = [("type", "=", "qweb"), ("key", "ilike", ".s_")]
        if mod:
            domain.append(("key", "=like", f"{mod}.s_%"))
        if search:
            # Push search into Odoo domain too — avoids client-side loop truncation
            domain.extend(["|", ("key", "ilike", search), ("name", "ilike", search)])
        # Fetch up to 500 candidate rows. With ~200 actual snippets in Odoo, this is
        # usually enough. We still apply client-side filters (category, slug prefix).
        rows = conn.execute_kw(
            "ir.ui.view", "search_read", [domain],
            {"fields": ["id", "key", "name", "arch_db"], "limit": 500, "order": "key"},
        )
        result = []
        for r in rows:
            key = r.get("key", "")
            name = r.get("name", "")
            # Derive module + slug
            module_name = key.split(".", 1)[0] if "." in key else ""
            slug = key.split(".", 1)[1] if "." in key else key
            if not slug.startswith("s_"):
                continue
            # Category heuristic
            if "dynamic_snippet" in slug or slug.startswith("s_blog_posts") or slug.startswith("s_products"):
                category = "dynamic"
            elif any(x in slug for x in ("banner", "kickoff", "hero", "cover", "intro", "header")):
                category = "structure"
            elif any(x in slug for x in ("progress", "countdown", "animation", "parallax")):
                category = "effect"
            elif any(x in slug for x in ("text", "image", "card", "quote", "pricing", "team", "cta", "faq", "accordion", "table", "grid", "column")):
                category = "content"
            else:
                category = "unknown"
            if cat and cat != category:
                continue
            if search and search not in slug.lower() and search not in (name or "").lower():
                continue
            # Preview = first 120 chars of stripped arch
            arch = r.get("arch_db") or ""
            if isinstance(arch, dict):
                arch = list(arch.values())[0] if arch else ""
            result.append({
                "key": key,
                "name": name,
                "module": module_name,
                "slug": slug,
                "category": category,
                "preview": (arch[:80] + "...") if len(arch) > 80 else arch,
            })
            if len(result) >= limit:
                break
        return {"count": len(result), "snippets": result}

    elif name == "odoo_website_list_page_snippets":
        model = args["model"]
        res_id = int(args["res_id"])
        field_name = args["field_name"]
        lang = args.get("lang")
        ctx = {"lang": lang} if lang else {}
        rec = conn.execute_kw(model, "read", [[res_id], [field_name]], {"context": ctx})
        if not rec:
            return {"error": f"record {model}/{res_id} not found"}
        html = rec[0].get(field_name) or ""
        if not html:
            return {"model": model, "res_id": res_id, "field": field_name, "count": 0, "snippets": []}
        try:
            from lxml import html as lxml_html, etree as lxml_etree
        except ImportError:
            return {"error": "lxml not installed in MCP container — rebuild with lxml in requirements.txt"}
        try:
            tree = lxml_html.fragment_fromstring(html, create_parent="div")
        except Exception as e:
            return {"error": f"HTML parse failed: {e}"}
        snippets = []
        # Detect snippets by either: data-snippet attr OR class="s_xxx ..."
        # (Odoo sometimes strips data-snippet on save for cta_card/s_card subclasses.)
        import re as _re
        seen_ids = set()
        candidates = list(tree.xpath("//*[@data-snippet]"))
        # Also find top-level elements whose first class starts with "s_"
        for el in tree.xpath("/div/*"):
            cls = el.get("class", "") or ""
            first_class = cls.split()[0] if cls else ""
            if first_class.startswith("s_") and el not in candidates:
                candidates.append(el)
        # Stable order by document position
        candidates.sort(key=lambda e: tree.getroottree().getpath(e))
        for idx, el in enumerate(candidates):
            xp = tree.getroottree().getpath(el)
            # Strip the 'div[1]' wrapper from xpath
            style = el.get("style", "") or ""
            # Also inspect immediate children for background
            child_style = ""
            child_bg_url = None
            for ch in el.iter():
                cs = ch.get("style", "") or ""
                if "url(" in cs:
                    import re as _re
                    m = _re.search(r'url\(["\']?([^"\')]+)["\']?\)', cs)
                    if m:
                        child_bg_url = m.group(1)
                        child_style = cs
                        break
            has_bg = bool(child_bg_url) or "url(" in style
            bg_url = child_bg_url
            if not bg_url and "url(" in style:
                import re as _re
                m = _re.search(r'url\(["\']?([^"\')]+)["\']?\)', style)
                if m:
                    bg_url = m.group(1)
            text_preview = " ".join((t.strip() for t in el.itertext()))[:150]
            # Derive effective snippet name: data-snippet attr, or first s_* class
            eff = el.get("data-snippet") or ""
            if not eff:
                cls = el.get("class", "") or ""
                for c in cls.split():
                    if c.startswith("s_"):
                        eff = c
                        break
            snippets.append({
                "index": idx,
                "data_snippet": eff,
                "data_name": el.get("data-name"),
                "xpath": xp,
                "text_preview": text_preview,
                "has_background": has_bg,
                "background_url": bg_url,
            })
        return {"model": model, "res_id": res_id, "field": field_name, "count": len(snippets), "snippets": snippets}

    elif name in ("odoo_website_add_snippet", "odoo_website_update_snippet", "odoo_website_remove_snippet"):
        model = args["model"]
        res_id = int(args["res_id"])
        field_name = args["field_name"]
        lang = args.get("lang", "en_US")
        dry_run = args.get("dry_run", False)

        try:
            from lxml import html as lxml_html, etree as lxml_etree
        except ImportError:
            return {"error": "lxml not installed in MCP container — rebuild with lxml in requirements.txt"}

        # Read current HTML
        rec = conn.execute_kw(model, "read", [[res_id], [field_name]], {"context": {"lang": lang}})
        if not rec:
            return {"error": f"record {model}/{res_id} not found"}
        current_html = rec[0].get(field_name) or ""
        try:
            # Use create_parent to match the same structure list_page_snippets uses
            tree = lxml_html.fragment_fromstring(current_html or "", create_parent="div")
        except Exception as e:
            return {"error": f"HTML parse failed: {e}"}

        def _apply_substitutions(node, subs: dict) -> list:
            """Apply {xpath: value_or_dict} substitutions to `node`.
            Syntax:
              {'.//h2': 'text'}                     → set element text
              {'.//img/@src': 'url'}                → set attribute
              {'.//div/@style:background-image': 'url(...)'} → set CSS prop (preserves others)
            """
            import re as _re
            applied = []
            for spec, value in (subs or {}).items():
                # Detect attribute/style addressing
                style_prop = None
                if ":" in spec and "/@style:" in spec:
                    xp_part, style_prop = spec.rsplit(":", 1)
                    attr_spec = xp_part
                else:
                    attr_spec = spec
                attr_name = None
                if "/@" in attr_spec:
                    xp_part, attr_name = attr_spec.rsplit("/@", 1)
                else:
                    xp_part = attr_spec
                try:
                    targets = node.xpath(xp_part) if xp_part else [node]
                except Exception as e:
                    applied.append({"xpath": spec, "status": f"xpath error: {e}"})
                    continue
                if not targets:
                    applied.append({"xpath": spec, "status": "no match"})
                    continue
                for t in targets:
                    if attr_name and style_prop:
                        cur = t.get("style", "") or ""
                        props = {}
                        for p in cur.split(";"):
                            p = p.strip()
                            if ":" in p:
                                k, v = p.split(":", 1)
                                props[k.strip()] = v.strip()
                        props[style_prop.strip()] = str(value)
                        new_style = "; ".join(f"{k}: {v}" for k, v in props.items())
                        t.set("style", new_style)
                    elif attr_name:
                        t.set(attr_name, str(value))
                    else:
                        # Replace text content
                        for child in list(t):
                            t.remove(child)
                        t.text = str(value)
                    applied.append({"xpath": spec, "status": "ok"})
            return applied

        if name == "odoo_website_add_snippet":
            snippet_key = args["snippet_key"]
            position = args.get("position", "end")
            anchor_xpath = args.get("anchor_xpath")
            subs = args.get("substitutions") or {}

            # Fetch snippet arch
            snippet_rows = conn.execute_kw(
                "ir.ui.view", "search_read",
                [[["type", "=", "qweb"], ["key", "=", snippet_key]]],
                {"fields": ["arch_db", "name"], "limit": 1},
            )
            if not snippet_rows:
                # Suggest similar keys
                close = conn.execute_kw(
                    "ir.ui.view", "search_read",
                    [[["type", "=", "qweb"], ["key", "ilike", snippet_key.split(".")[-1][:10]]]],
                    {"fields": ["key"], "limit": 5},
                )
                return {
                    "error": f"snippet not found: {snippet_key}",
                    "suggestions": [r["key"] for r in close],
                }
            snippet_arch = snippet_rows[0].get("arch_db") or ""
            if isinstance(snippet_arch, dict):
                snippet_arch = list(snippet_arch.values())[0]
            # Extract the first real child from the snippet template (<template> wrapper or <t>)
            try:
                s_root = lxml_html.fragment_fromstring(snippet_arch, create_parent="div")
            except Exception as e:
                return {"error": f"snippet arch parse failed: {e}"}
            # Skip <template>, <t> wrappers — find first element with data-snippet or section/div
            snippet_el = None
            for child in s_root.iter():
                if child is s_root:
                    continue
                tag = child.tag.lower() if isinstance(child.tag, str) else ""
                if tag in ("template", "t"):
                    continue
                if child.get("data-snippet") or tag in ("section", "div"):
                    snippet_el = child
                    break
            if snippet_el is None and len(s_root) > 0:
                snippet_el = s_root[0]
            if snippet_el is None:
                return {"error": "could not extract snippet element from template"}

            # Apply pre-insertion substitutions
            sub_report = _apply_substitutions(snippet_el, subs)

            # Find insertion point in target
            parent = tree  # the <div> wrapper
            if position in ("after", "before", "replace"):
                if not anchor_xpath:
                    return {"error": f"position={position} requires anchor_xpath"}
                try:
                    anchors = tree.xpath(anchor_xpath)
                except Exception as e:
                    return {"error": f"anchor_xpath error: {e}"}
                if not anchors:
                    return {"error": f"no element matched anchor_xpath: {anchor_xpath}"}
                anchor = anchors[0]
                anchor_parent = anchor.getparent()
                idx = list(anchor_parent).index(anchor)
                if position == "after":
                    anchor_parent.insert(idx + 1, snippet_el)
                elif position == "before":
                    anchor_parent.insert(idx, snippet_el)
                elif position == "replace":
                    anchor_parent.remove(anchor)
                    anchor_parent.insert(idx, snippet_el)
            elif position == "begin":
                parent.insert(0, snippet_el)
            else:  # end (default)
                parent.append(snippet_el)

            if dry_run:
                # Serialize just the snippet_el to preview
                return {
                    "dry_run": True,
                    "snippet_key": snippet_key,
                    "position": position,
                    "substitutions_applied": sub_report,
                    "inserted_html_preview": lxml_html.tostring(snippet_el, encoding="unicode")[:500],
                }
            # Serialize back the full tree (strip outer <div> wrapper)
            new_html = "".join(
                lxml_html.tostring(c, encoding="unicode") for c in tree
            ) + (tree.text or "")
            # Tree has children; simpler: tostring of inner nodes
            new_html = "".join(lxml_html.tostring(c, encoding="unicode") for c in tree)
            # Write with lang context
            conn.execute_kw(model, "write", [[res_id], {field_name: new_html}], {"context": {"lang": lang}})
            return {
                "success": True,
                "model": model, "res_id": res_id, "field": field_name,
                "snippet_key": snippet_key,
                "position": position,
                "substitutions_applied": sub_report,
            }

        elif name == "odoo_website_update_snippet":
            snippet_xpath = args["snippet_xpath"]
            subs = args["substitutions"]
            try:
                targets = tree.xpath(snippet_xpath)
            except Exception as e:
                return {"error": f"snippet_xpath error: {e}"}
            if not targets:
                return {"error": f"no snippet matched xpath: {snippet_xpath}"}
            snippet_el = targets[0]
            sub_report = _apply_substitutions(snippet_el, subs)
            if dry_run:
                return {
                    "dry_run": True,
                    "snippet_xpath": snippet_xpath,
                    "substitutions_applied": sub_report,
                    "updated_html_preview": lxml_html.tostring(snippet_el, encoding="unicode")[:500],
                }
            new_html = "".join(lxml_html.tostring(c, encoding="unicode") for c in tree)
            conn.execute_kw(model, "write", [[res_id], {field_name: new_html}], {"context": {"lang": lang}})
            return {
                "success": True,
                "model": model, "res_id": res_id, "field": field_name,
                "snippet_xpath": snippet_xpath,
                "substitutions_applied": sub_report,
            }

        elif name == "odoo_website_remove_snippet":
            snippet_xpath = args["snippet_xpath"]
            try:
                targets = tree.xpath(snippet_xpath)
            except Exception as e:
                return {"error": f"snippet_xpath error: {e}"}
            if not targets:
                return {"error": f"no snippet matched xpath: {snippet_xpath}"}
            snippet_el = targets[0]
            parent = snippet_el.getparent()
            removed_preview = lxml_html.tostring(snippet_el, encoding="unicode")[:300]
            parent.remove(snippet_el)
            if dry_run:
                return {
                    "dry_run": True,
                    "snippet_xpath": snippet_xpath,
                    "removed_html_preview": removed_preview,
                }
            new_html = "".join(lxml_html.tostring(c, encoding="unicode") for c in tree)
            conn.execute_kw(model, "write", [[res_id], {field_name: new_html}], {"context": {"lang": lang}})
            return {
                "success": True,
                "model": model, "res_id": res_id, "field": field_name,
                "snippet_xpath": snippet_xpath,
                "removed_preview": removed_preview,
            }

    elif name == "odoo_message_post":
        model = args["model"]
        res_id = int(args["res_id"])
        body_md = args["body"]
        msg_type = args.get("message_type", "note")
        body_html = _md_to_html(body_md)
        kwargs = {
            "body": body_html,
            "body_is_html": True,
            "message_type": "comment",
            "subtype_xmlid": "mail.mt_note" if msg_type == "note" else "mail.mt_comment",
        }
        if args.get("subject"):
            kwargs["subject"] = args["subject"]
        if args.get("partner_ids"):
            kwargs["partner_ids"] = args["partner_ids"]
        if args.get("attachment_ids"):
            kwargs["attachment_ids"] = args["attachment_ids"]
        message_id = conn.execute_kw(model, "message_post", [[res_id]], kwargs)
        _notify_live_refresh(conn, "field", model, [res_id])
        return {"message_id": message_id, "model": model, "res_id": res_id, "type": msg_type}

    elif name == "odoo_attachment_upload":
        model = args["model"]
        res_id = int(args["res_id"])
        filename = args["filename"]
        content_b64 = args["content_base64"]
        vals = {
            "name": filename,
            "datas": content_b64,
            "res_model": model,
            "res_id": res_id,
            "type": "binary",
        }
        if args.get("mimetype"):
            vals["mimetype"] = args["mimetype"]
        att_id = conn.execute_kw("ir.attachment", "create", [vals])
        return {"attachment_id": att_id, "filename": filename, "model": model, "res_id": res_id}

    elif name == "odoo_attachment_download":
        att_id = int(args["attachment_id"])
        save_path = args.get("save_path", "")
        records = conn.execute_kw(
            "ir.attachment", "read", [[att_id]],
            {"fields": ["name", "datas", "mimetype", "file_size"]},
        )
        if not records:
            return {"error": f"Attachment {att_id} not found"}
        rec = records[0]
        content_b64 = rec.get("datas") or ""
        result = {
            "attachment_id": att_id,
            "filename": rec.get("name", ""),
            "mimetype": rec.get("mimetype", ""),
            "size": rec.get("file_size", 0),
        }
        if save_path:
            import base64
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as e:
                return {"error": str(e)}
            data = base64.b64decode(content_b64)
            with _open_for_write_nofollow(save_path) as f:
                f.write(data)
            result["saved_to"] = save_path
            result["bytes_written"] = len(data)
        else:
            result["content_base64"] = content_b64
        return result

    elif name == "odoo_module_info":
        module_name = args["module"]
        result = {"module": module_name, "odoo": None, "filesystem": []}

        # ── 1. Odoo RPC: module state ──
        try:
            records = conn.execute_kw(
                "ir.module.module", "search_read",
                [[["name", "=", module_name]]],
                {"fields": [
                    "name", "state", "shortdesc", "summary", "author",
                    "website", "license", "installed_version", "latest_version",
                    "category_id", "application", "auto_install",
                    "icon", "to_buy",
                ]},
            )
            if records:
                rec = records[0]
                # Get dependencies from Odoo
                dep_ids = conn.execute_kw(
                    "ir.module.module.dependency", "search_read",
                    [[["module_id", "=", rec["id"]]]],
                    {"fields": ["name", "depend_id", "auto_install_required"]},
                )
                rec["depends"] = [d["name"] for d in dep_ids]
                # Get dependents (who depends on this module)
                rev_dep_ids = conn.execute_kw(
                    "ir.module.module.dependency", "search_read",
                    [[["name", "=", module_name]]],
                    {"fields": ["module_id"]},
                )
                rec["dependents"] = [
                    d["module_id"][1] for d in rev_dep_ids if d.get("module_id")
                ]
                result["odoo"] = rec
        except Exception as e:
            result["odoo_error"] = str(e)

        # ── 2. Filesystem: scan /repos for the module ──
        repos_dir = os.environ.get("REPOS_DIR", "/repos")
        if os.path.isdir(repos_dir):
            for instance in sorted(os.listdir(repos_dir)):
                instance_path = os.path.join(repos_dir, instance)
                if not os.path.isdir(instance_path):
                    continue

                # Check OCA repos
                oca_base = os.path.join(instance_path, "oca")
                if os.path.isdir(oca_base):
                    for repo_name in sorted(os.listdir(oca_base)):
                        mod_path = os.path.join(oca_base, repo_name, module_name)
                        manifest = os.path.join(mod_path, "__manifest__.py")
                        if os.path.isfile(manifest):
                            result["filesystem"].append(
                                _parse_fs_module(mod_path, manifest, "oca", repo_name, instance)
                            )

                # Check EE
                for ee_sub in ["ee/enterprise", "ee"]:
                    mod_path = os.path.join(instance_path, ee_sub, module_name)
                    manifest = os.path.join(mod_path, "__manifest__.py")
                    if os.path.isfile(manifest):
                        result["filesystem"].append(
                            _parse_fs_module(mod_path, manifest, "ee", "enterprise", instance)
                        )
                        break

                # Check custom
                custom_base = os.path.join(instance_path, "custom")
                if os.path.isdir(custom_base):
                    for repo_name in sorted(os.listdir(custom_base)):
                        mod_path = os.path.join(custom_base, repo_name, module_name)
                        manifest = os.path.join(mod_path, "__manifest__.py")
                        if os.path.isfile(manifest):
                            result["filesystem"].append(
                                _parse_fs_module(mod_path, manifest, "custom", repo_name, instance)
                            )

        # ── 3. Summary ──
        sources = [f["source"] for f in result["filesystem"]]
        result["found_in"] = sorted(set(sources)) if sources else ["odoo_core_only" if result.get("odoo") else "not_found"]
        if result.get("odoo"):
            result["installed"] = result["odoo"].get("state") == "installed"
        else:
            result["installed"] = False

        return result

    # ── Web Session handlers ──

    elif name == "odoo_web_login":
        alias = args.get("connection", "default")
        url = args.get("url", "")
        db = args.get("db", "")
        login = args.get("login", "")
        password = args.get("password", "")

        # Fall back to RPC connection config + saved web credentials
        if not url or not db or not login or not password:
            try:
                rpc_conn = _conn(args)
                url = url or rpc_conn.url
                db = db or rpc_conn.db
            except Exception:
                pass

            # Check saved user connection for web credentials
            if not login or not password:
                current_user = _sctx().principal
                if current_user:
                    conns = _load_user_connections(current_user)
                    conn_cfg = conns.get(alias, {})
                    web_cfg = conn_cfg.get("web", {})
                    login = login or web_cfg.get("login", conn_cfg.get("user", ""))
                    password = password or web_cfg.get("password", conn_cfg.get("api_key", ""))

        if not url or not db:
            return {"error": "URL and database required. Provide explicitly or configure RPC connection first."}
        if not login or not password:
            return {"error": "Login and password required. Provide explicitly or save with user_connection_add(web_login=, web_password=)."}

        ws = OdooWebSession(url, db, login, password)
        try:
            info = ws.authenticate()
            sc = _sctx()
            session_runtime.set_web(sc.session_key, alias, ws)
            # Cookie descriptor → store (rehydratable; the cookie is the secret,
            # which is why mcp_sessions.db is created with mode 0600).
            session_store_inst.set_state(sc.session_key, "web", alias, {
                "url": ws.url, "db": ws.db, "login": ws.login,
                "session_cookie": ws.session_id, "uid": ws.uid,
                "authenticated_at": datetime.now(timezone.utc).isoformat(),
            })
            return {
                "status": "authenticated",
                "uid": ws.uid,
                "name": info.get("name", ""),
                "session_id": ws.session_id[:12] + "...",
                "server_version": info.get("server_version", ""),
                "connection": alias,
            }
        except Exception as e:
            return {"error": str(e)}

    elif name == "odoo_web_call":
        ws = _get_web_session(args)
        return ws.call_kw(args["model"], args["method"], args.get("args", []), args.get("kwargs", {}))

    elif name == "odoo_web_read":
        ws = _get_web_session(args)
        return ws.web_read(
            args["model"], args.get("domain", []), args["fields"],
            args.get("limit", 80), args.get("offset", 0), args.get("order", ""),
        )

    elif name == "odoo_web_export":
        ws = _get_web_session(args)
        return ws.export_data(
            args["model"], args.get("domain", []), args["fields"],
            args.get("import_compat", False),
        )

    elif name == "odoo_web_report":
        ws = _get_web_session(args)
        import base64 as b64
        pdf_bytes = ws.get_report_pdf(args["report_name"], args["ids"])
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as e:
                return {"error": str(e)}
            with _open_for_write_nofollow(save_path) as f:
                f.write(pdf_bytes)
            return {"status": "saved", "path": save_path, "size": len(pdf_bytes)}
        return {"content_base64": b64.b64encode(pdf_bytes).decode(), "size": len(pdf_bytes)}

    elif name == "odoo_web_request":
        ws = _get_web_session(args)
        return ws.raw_request(
            args["path"], args.get("method", "GET"),
            args.get("data", {}), args.get("params", {}),
        )

    elif name == "odoo_web_logout":
        alias = args.get("connection", "default")
        sc = _sctx()
        ws = session_runtime.pop_web(sc.session_key, alias)
        session_store_inst.delete_state(sc.session_key, "web", alias)
        if ws:
            ws.destroy()
            return {"status": "logged_out", "connection": alias}
        return {"status": "no_session", "connection": alias}

    # ── Public Access handlers ──

    elif name == "public_access_export_xlsx" or name == "public_access_export_csv":
        ws = _get_web_session(args)
        import base64 as b64, re as _re
        model = args["model"]
        fields = args["fields"]
        domain = args.get("domain", [])

        # Get record IDs
        ids = ws.call_kw(model, "search", [domain])
        if not ids:
            return {"status": "empty", "records": 0}

        # Get CSRF token from /odoo page
        csrf_page = ws.session.get(f"{ws.url}/odoo", verify=False, timeout=15)
        csrf_match = _re.search(r'csrf_token[^"\']*["\x27]([a-f0-9]+o\d+)["\x27]', csrf_page.text)
        csrf = csrf_match.group(1) if csrf_match else ""

        # Build export params with label (required by Odoo export controller)
        fmt = "xlsx" if name.endswith("xlsx") else "csv"
        export_fields = [{"name": f, "label": f} for f in fields]

        import json as _json
        export_data = _json.dumps({
            "model": model,
            "fields": export_fields,
            "ids": ids,
            "domain": domain,
            "import_compat": args.get("import_compat", False),
        })

        resp = ws.session.post(
            f"{ws.url}/web/export/{fmt}",
            data={"data": export_data, "csrf_token": csrf},
            verify=False, timeout=120,
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}", "body": resp.text[:500]}
        content = resp.content
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as _e:
                return {"error": str(_e)}
            # Use _open_for_write_nofollow at the actual open site below.
            with _open_for_write_nofollow(save_path) as f:
                f.write(content)
            return {"status": "saved", "path": save_path, "size": len(content), "format": fmt, "records": len(ids)}
        return {"content_base64": b64.b64encode(content).decode(), "size": len(content), "format": fmt, "records": len(ids)}

    elif name == "public_access_report_pdf":
        ws = _get_web_session(args)
        import base64 as b64
        ids_str = ",".join(str(i) for i in args["ids"])
        resp = ws.session.get(
            f"{ws.url}/report/pdf/{args['report_name']}/{ids_str}",
            verify=False, timeout=120,
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}", "body": resp.text[:500]}
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as _e:
                return {"error": str(_e)}
            # Use _open_for_write_nofollow at the actual open site below.
            with _open_for_write_nofollow(save_path) as f:
                f.write(resp.content)
            return {"status": "saved", "path": save_path, "size": len(resp.content)}
        return {"content_base64": b64.b64encode(resp.content).decode(), "size": len(resp.content)}

    elif name == "public_access_report_html":
        ws = _get_web_session(args)
        ids_str = ",".join(str(i) for i in args["ids"])
        resp = ws.session.get(
            f"{ws.url}/report/html/{args['report_name']}/{ids_str}",
            verify=False, timeout=120,
        )
        return {"status": resp.status_code, "html": resp.text[:10000], "size": len(resp.content)}

    elif name == "public_access_download":
        ws = _get_web_session(args)
        import base64 as b64
        resp = ws.session.get(
            f"{ws.url}/web/content/{args['content_id']}",
            verify=False, timeout=120,
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}"}
        ct = resp.headers.get("Content-Type", "")
        cd = resp.headers.get("Content-Disposition", "")
        filename = ""
        if "filename=" in cd:
            filename = cd.split("filename=")[-1].strip('"').strip("'")
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as _e:
                return {"error": str(_e)}
            # Use _open_for_write_nofollow at the actual open site below.
            with _open_for_write_nofollow(save_path) as f:
                f.write(resp.content)
            return {"status": "saved", "path": save_path, "size": len(resp.content), "content_type": ct, "filename": filename}
        return {"content_base64": b64.b64encode(resp.content).decode(), "size": len(resp.content), "content_type": ct, "filename": filename}

    elif name == "public_access_image":
        ws = _get_web_session(args)
        import base64 as b64
        field = args.get("field", "image_1920")
        resp = ws.session.get(
            f"{ws.url}/web/image/{args['model']}/{args['record_id']}/{field}",
            verify=False, timeout=60,
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}"}
        ct = resp.headers.get("Content-Type", "")
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as _e:
                return {"error": str(_e)}
            # Use _open_for_write_nofollow at the actual open site below.
            with _open_for_write_nofollow(save_path) as f:
                f.write(resp.content)
            return {"status": "saved", "path": save_path, "size": len(resp.content), "content_type": ct}
        return {"content_base64": b64.b64encode(resp.content).decode(), "size": len(resp.content), "content_type": ct}

    elif name == "public_access_barcode":
        ws = _get_web_session(args)
        import base64 as b64
        btype = args.get("barcode_type", "Code128")
        value = args["value"]
        w = args.get("width", 600)
        h = args.get("height", 100)
        resp = ws.session.get(
            f"{ws.url}/report/barcode/{btype}/{value}",
            params={"width": w, "height": h},
            verify=False, timeout=30,
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}"}
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as _e:
                return {"error": str(_e)}
            # Use _open_for_write_nofollow at the actual open site below.
            with _open_for_write_nofollow(save_path) as f:
                f.write(resp.content)
            return {"status": "saved", "path": save_path, "size": len(resp.content)}
        return {"content_base64": b64.b64encode(resp.content).decode(), "size": len(resp.content), "type": btype}

    elif name in ("public_access_portal_home", "public_access_portal_invoices",
                   "public_access_portal_orders", "public_access_portal_purchases",
                   "public_access_portal_tickets"):
        ws = _get_web_session(args)
        path_map = {
            "public_access_portal_home": "/my/home",
            "public_access_portal_invoices": "/my/invoices",
            "public_access_portal_orders": "/my/orders",
            "public_access_portal_purchases": "/my/purchase",
            "public_access_portal_tickets": "/my/tickets",
        }
        path = path_map[name]
        page = args.get("page", 1)
        params = {"page": page} if page > 1 else {}
        resp = ws.session.get(f"{ws.url}{path}", params=params, verify=False, timeout=30)
        # Extract useful text from HTML
        body = resp.text
        # Simple extraction: strip scripts/styles, keep text
        import re
        body = re.sub(r'<script[^>]*>.*?</script>', '', body, flags=re.DOTALL)
        body = re.sub(r'<style[^>]*>.*?</style>', '', body, flags=re.DOTALL)
        body = re.sub(r'<[^>]+>', ' ', body)
        body = re.sub(r'\s+', ' ', body).strip()
        return {"status": resp.status_code, "path": path, "text": body[:8000], "size": len(resp.content)}

    elif name == "public_access_report_xlsx":
        ws = _get_web_session(args)
        import base64 as b64
        ids_str = ",".join(str(i) for i in args["ids"])
        resp = ws.session.get(
            f"{ws.url}/report/xlsx/{args['report_name']}/{ids_str}",
            verify=False, timeout=120,
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}", "body": resp.text[:500]}
        save_path = args.get("save_path", "")
        if save_path:
            try:
                save_path = _safe_save_path(save_path)
            except ValueError as _e:
                return {"error": str(_e)}
            # Use _open_for_write_nofollow at the actual open site below.
            with _open_for_write_nofollow(save_path) as f:
                f.write(resp.content)
            return {"status": "saved", "path": save_path, "size": len(resp.content)}
        return {"content_base64": b64.b64encode(resp.content).decode(), "size": len(resp.content)}

    elif name == "public_access_shop":
        ws = _get_web_session(args)
        params = {}
        if args.get("page", 1) > 1:
            params["page"] = args["page"]
        if args.get("search"):
            params["search"] = args["search"]
        resp = ws.session.get(f"{ws.url}/shop", params=params, verify=False, timeout=30)
        import re
        body = resp.text
        body = re.sub(r'<script[^>]*>.*?</script>', '', body, flags=re.DOTALL)
        body = re.sub(r'<style[^>]*>.*?</style>', '', body, flags=re.DOTALL)
        body = re.sub(r'<[^>]+>', ' ', body)
        body = re.sub(r'\s+', ' ', body).strip()
        return {"status": resp.status_code, "text": body[:8000], "size": len(resp.content)}

    elif name == "public_access_sitemap":
        ws = _get_web_session(args)
        resp = ws.session.get(f"{ws.url}/sitemap.xml", verify=False, timeout=30)
        return {"status": resp.status_code, "content": resp.text[:10000], "size": len(resp.content)}

    elif name == "odoo_report":
        report_obj = xmlrpc.client.ServerProxy(
            f"{conn.url}/xmlrpc/2/report", allow_none=True
        )
        uid = conn.authenticate()
        result = report_obj.render_report(
            conn.db, uid, conn.auth_token,
            args["report_name"], args["ids"],
        )
        return {
            "format": result.get("format", "pdf"),
            "content_base64": result.get("result", ""),
            "state": result.get("state", False),
        }

    # ── View Refresh ──
    elif name == "odoo_refresh":
        payload = {
            "model": args.get("model", ""),
            "res_id": args.get("res_id", 0),
        }
        conn.execute_kw(
            "res.users", "notify_claude_refresh",
            [payload],
        )
        return {"status": "refresh_sent", **payload}

    # ── Fiscal Position Configuration ──
    elif name == "odoo_fp_list":
        domain: list = []
        if args.get("company_id"):
            domain.append(["company_id", "=", args["company_id"]])
        if args.get("country_id"):
            domain.append(["country_id", "=", args["country_id"]])
        if args.get("name"):
            domain.append(["name", "ilike", args["name"]])
        positions = conn.execute_kw(
            "account.fiscal.position", "search_read",
            [domain],
            {
                "fields": ["id", "name", "auto_apply", "country_id",
                           "country_group_id", "company_id", "tax_action_map_ids"],
                "limit": args.get("limit", 50),
            },
        )
        for pos in positions:
            pos["action_count"] = len(pos.get("tax_action_map_ids", []))
        return positions

    elif name == "odoo_fp_details":
        pos_id = args["position_id"]
        positions = conn.execute_kw(
            "account.fiscal.position", "read",
            [[pos_id]],
            {"fields": ["id", "name", "auto_apply", "country_id",
                         "country_group_id", "company_id", "tax_ids",
                         "account_ids", "tax_action_map_ids"]},
        )
        if not positions:
            return {"error": f"Fiscal position {pos_id} not found"}
        position = positions[0]
        action_ids = position.get("tax_action_map_ids", [])
        actions = []
        if action_ids:
            actions = conn.execute_kw(
                "account.fiscal.position.tax.action", "search_read",
                [[["id", "in", action_ids]]],
                {"fields": FP_ACTION_FIELDS},
            )
        position["tax_action_map_entries"] = actions
        return position

    elif name == "odoo_fp_configure":
        action_id = args.get("action_id")
        vals = {}
        for field in FP_ACTION_FIELDS:
            if field == "id":
                continue
            if field in args and args[field] is not None:
                vals[field] = args[field]
        # Sync legacy field
        if "l10n_bg_document_type" in vals:
            vals["l10n_bg_doc_type"] = vals["l10n_bg_document_type"]

        if action_id:
            conn.execute_kw(
                "account.fiscal.position.tax.action", "write",
                [[action_id], vals],
            )
            result = conn.execute_kw(
                "account.fiscal.position.tax.action", "read",
                [[action_id]],
                {"fields": FP_ACTION_FIELDS},
            )
            return {"status": "updated", "action": result[0] if result else {}}
        else:
            if "position_id" not in vals:
                return {"error": "position_id is required when creating a new action"}
            if "l10n_bg_narration" not in vals:
                return {"error": "l10n_bg_narration is required"}
            new_id = conn.execute_kw(
                "account.fiscal.position.tax.action", "create",
                [vals],
            )
            result = conn.execute_kw(
                "account.fiscal.position.tax.action", "read",
                [[new_id]],
                {"fields": FP_ACTION_FIELDS},
            )
            return {"status": "created", "action": result[0] if result else {"id": new_id}}

    elif name == "odoo_fp_remove_action":
        action_id = args["action_id"]
        result = conn.execute_kw(
            "account.fiscal.position.tax.action", "unlink",
            [[action_id]],
        )
        return {"status": "removed", "action_id": action_id, "success": result}

    elif name == "odoo_fp_types":
        if args.get("live"):
            fields_data = conn.execute_kw(
                "account.fiscal.position.tax.action", "fields_get",
                [],
                {"attributes": ["string", "type", "selection"]},
            )
            types = {}
            for fname in ["move_type", "l10n_bg_move_type", "l10n_bg_type_vat",
                          "l10n_bg_document_type", "l10n_bg_doc_type"]:
                if fname in fields_data and "selection" in fields_data[fname]:
                    types[fname] = fields_data[fname]["selection"]
            return {"source": "live", "types": types}
        return {
            "source": "cached",
            "types": {
                "move_type": FP_MOVE_TYPES,
                "l10n_bg_move_type": FP_BG_MOVE_TYPES,
                "l10n_bg_document_type": FP_DOC_TYPES,
                "l10n_bg_type_vat": FP_TYPE_VAT,
            },
            "note": "Use live=true to fetch current values from Odoo",
        }

    # ── Stock Operations (BG workflows) ──
    elif name == "odoo_stock_product_flip_to_storable":
        product_id = int(args["product_id"])
        location_id = int(args["location_id"])
        quantity = float(args["quantity"])
        company_id = int(args["company_id"])
        in_date_raw = str(args["in_date"])
        dry_run = bool(args.get("dry_run", True))

        try:
            parsed_dt = datetime.fromisoformat(in_date_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            return {"error": f"Invalid in_date '{in_date_raw}': {exc}. Use ISO format "
                             "e.g. '2026-04-20 14:40:34' or '2026-04-20T14:40:34+00:00'."}
        if parsed_dt.tzinfo is None:
            in_date_sql = parsed_dt.strftime("%Y-%m-%d %H:%M:%S") + "+00"
        else:
            in_date_sql = parsed_dt.strftime("%Y-%m-%d %H:%M:%S%z")

        prod = conn.execute_kw(
            "product.product", "read", [[product_id]],
            {"fields": ["id", "default_code", "name", "is_storable", "type", "tracking",
                        "qty_available", "product_tmpl_id", "active"]},
        )
        if not prod:
            return {"error": f"product.product id={product_id} not found"}
        prod = prod[0]
        tmpl_id = prod["product_tmpl_id"][0] if prod.get("product_tmpl_id") else None
        if not tmpl_id:
            return {"error": "product_tmpl_id is missing on product.product"}

        loc = conn.execute_kw(
            "stock.location", "read", [[location_id]],
            {"fields": ["id", "name", "complete_name", "usage", "company_id"]},
        )
        if not loc:
            return {"error": f"stock.location id={location_id} not found"}
        loc = loc[0]
        loc_company = loc["company_id"][0] if loc.get("company_id") else None
        if loc_company is not None and loc_company != company_id:
            return {"error": f"Location company_id={loc_company} does not match requested "
                             f"company_id={company_id}. Cross-company quant creation is refused."}

        existing_quants = conn.execute_kw(
            "stock.quant", "search_read",
            [[["product_id", "=", product_id], ["location_id", "=", location_id],
              ["company_id", "=", company_id]]],
            {"fields": ["id", "quantity", "reserved_quantity", "in_date"]},
        )

        svl_stats = conn.execute_kw(
            "stock.valuation.layer", "read_group",
            [[["product_id", "=", product_id], ["company_id", "=", company_id]],
             ["value", "remaining_value", "quantity", "remaining_qty"], []],
            {"lazy": False},
        )
        svl_summary = svl_stats[0] if svl_stats else {"__count": 0, "value": 0, "remaining_value": 0}

        preview = {
            "product": prod,
            "location": loc,
            "existing_quants_at_location": existing_quants,
            "svl_totals_for_product": svl_summary,
            "intended_operations": [
                f"UPDATE product_template SET is_storable=true WHERE id={tmpl_id}",
                f"INSERT INTO stock_quant (product_id={product_id}, location_id={location_id}, "
                f"quantity={quantity}, company_id={company_id}, in_date='{in_date_sql}')",
            ],
            "warnings": [],
        }
        if prod["is_storable"]:
            preview["warnings"].append("product.is_storable is ALREADY true — flip is a no-op")
        if existing_quants:
            preview["warnings"].append(
                f"stock.quant already exists at this location ({len(existing_quants)} records) — "
                "INSERT may create duplicate or violate unique key"
            )
        if prod["tracking"] != "none":
            preview["warnings"].append(
                f"product.tracking='{prod['tracking']}' — inserting a quant without lot_id may fail "
                "for lot/serial tracked products"
            )
        if dry_run:
            preview["dry_run"] = True
            preview["note"] = "No changes made. Set dry_run=false to execute."
            return preview

        pp_model = conn.execute_kw(
            "ir.model", "search_read", [[["model", "=", "product.product"]]],
            {"fields": ["id"], "limit": 1},
        )
        if not pp_model:
            return {"error": "Could not resolve ir.model id for product.product"}

        uid = conn.uid if hasattr(conn, "uid") else 1
        atomic_code = (
            f"env.cr.execute(\"UPDATE product_template SET is_storable=true WHERE id={tmpl_id}\"); "
            f"env.cr.execute(\"UPDATE product_product SET write_date=NOW() WHERE id={product_id}\"); "
            f"env.cr.execute(\"INSERT INTO stock_quant "
            f"(product_id, location_id, quantity, reserved_quantity, company_id, in_date, "
            f"create_uid, write_uid, create_date, write_date) "
            f"VALUES ({product_id}, {location_id}, {quantity}, 0, {company_id}, "
            f"{_sql_lit(in_date_sql)}, {uid}, {uid}, NOW(), NOW()) RETURNING id\"); "
            f"new_quant_id = env.cr.fetchone()[0]; "
            f"env['product.template'].browse({tmpl_id}).invalidate_recordset(); "
            f"env['product.product'].browse({product_id}).invalidate_recordset(); "
            f"env['stock.quant'].browse(new_quant_id).invalidate_recordset()"
        )
        sa_id = conn.execute_kw(
            "ir.actions.server", "create",
            [{"name": "MCP flip to storable + insert quant", "model_id": pp_model[0]["id"],
              "state": "code", "code": atomic_code}],
        )
        try:
            conn.execute_kw("ir.actions.server", "run", [[sa_id]])
        finally:
            conn.execute_kw("ir.actions.server", "unlink", [[sa_id]])

        post_prod = conn.execute_kw(
            "product.product", "read", [[product_id]],
            {"fields": ["id", "is_storable", "qty_available", "virtual_available"]},
        )
        post_quants = conn.execute_kw(
            "stock.quant", "search_read",
            [[["product_id", "=", product_id], ["location_id", "=", location_id],
              ["company_id", "=", company_id]]],
            {"fields": ["id", "quantity", "in_date", "company_id", "location_id"]},
        )
        return {
            "dry_run": False,
            "success": True,
            "pre": preview,
            "post": {"product": post_prod[0] if post_prod else None, "quants": post_quants},
        }

    elif name == "odoo_translate_context_aware":
        import httpx
        model_name = args["model"]
        ids = [int(x) for x in args["ids"]]
        field_names = args.get("field_names") or ["name"]
        target_lang = args["target_lang"]
        source_lang = args.get("source_lang", "en_US")
        context_hint = args.get("context_hint", "") or ""
        claude_model = args.get("claude_model", "claude-haiku-4-5")
        max_tokens = int(args.get("max_tokens", 4000))
        dry_run = bool(args.get("dry_run", True))

        major = _odoo_major_version(conn)
        if major < 16:
            return {"error": f"Odoo {major}.x detected. This tool requires 16+ "
                             "(update_field_translations). Use odoo_translate_field for older versions."}
        lang_check = conn.execute_kw("res.lang", "search_count",
                                     [[["code", "=", target_lang], ["active", "=", True]]])
        if not lang_check:
            return {"error": f"Target language '{target_lang}' not found or not active."}

        fields_def = conn.execute_kw(model_name, "fields_get", [field_names],
                                     {"attributes": ["string", "type", "translate"]})
        bad = [f for f in field_names if f not in fields_def]
        if bad:
            return {"error": f"Fields not found on {model_name}: {bad}"}
        field_kinds = {f: _field_translate_kind(fields_def[f], f) for f in field_names}
        non_translatable = [f for f, k in field_kinds.items() if k == "none"]
        if non_translatable:
            return {"error": f"Non-translatable fields: {non_translatable}"}

        simple_fields = [f for f, k in field_kinds.items() if k in ("simple", "callable")]
        html_fields = [f for f, k in field_kinds.items() if k in ("html", "xml")]

        tenant_code = conn.alias if hasattr(conn, "alias") else "default"
        api_key, base_url = _ai_tenant_credentials(tenant_code)
        if not api_key:
            return {"error": "No Anthropic API key configured. Set ANTHROPIC_API_KEY env var "
                             f"(or ANTHROPIC_API_KEY_{tenant_code.upper().replace('-','_')})."}

        lang_name_map = {"bg_BG": "Bulgarian", "en_US": "English", "de_DE": "German",
                         "fr_FR": "French", "es_ES": "Spanish", "it_IT": "Italian",
                         "ro_RO": "Romanian", "ru_RU": "Russian", "tr_TR": "Turkish",
                         "pl_PL": "Polish", "nl_NL": "Dutch", "cs_CZ": "Czech"}
        target_human = lang_name_map.get(target_lang, target_lang)
        source_human = lang_name_map.get(source_lang, source_lang)

        def _call_claude(system_prompt: str, user_prompt: str) -> dict:
            url = f"{base_url.rstrip('/')}/v1/messages"
            payload = {
                "model": claude_model,
                "max_tokens": max_tokens,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            try:
                with httpx.Client(timeout=180.0) as client:
                    resp = client.post(url, json=payload, headers=headers)
            except Exception as exc:
                return {"_error": f"HTTP error: {exc}"}
            if resp.status_code != 200:
                return {"_error": f"HTTP {resp.status_code}: {resp.text[:500]}"}
            data = resp.json()
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
            if text.startswith("```"):
                text = text.strip("`")
                if text.lower().startswith("json"):
                    text = text[4:].strip()
            try:
                return {"_data": data, "_parsed": json.loads(text)}
            except json.JSONDecodeError as exc:
                return {"_error": f"Invalid JSON: {exc}", "_raw": text[:800]}

        simple_preview, html_preview, total_usage = [], [], {"input_tokens": 0, "output_tokens": 0}

        if simple_fields:
            records = conn.execute_kw(model_name, "read", [ids],
                                      {"fields": ["id"] + simple_fields,
                                       "context": {"lang": source_lang}})
            parent_chain_map = {}
            if model_name == "ir.ui.menu":
                for r in records:
                    chain = []
                    cur_id = r["id"]
                    for _ in range(10):
                        parent = conn.execute_kw("ir.ui.menu", "read", [[cur_id]],
                                                 {"fields": ["parent_id"],
                                                  "context": {"lang": source_lang}})
                        if not parent or not parent[0].get("parent_id"):
                            break
                        pid = parent[0]["parent_id"][0]
                        pdata = conn.execute_kw("ir.ui.menu", "read", [[pid]],
                                                {"fields": ["name"], "context": {"lang": source_lang}})
                        if not pdata:
                            break
                        chain.insert(0, pdata[0]["name"])
                        cur_id = pid
                    parent_chain_map[r["id"]] = " > ".join(chain) if chain else "(root)"

            existing_map = {}
            for r in records:
                try:
                    tr = conn.execute_kw(model_name, "get_field_translations",
                                         [[r["id"]], simple_fields[0]])
                    existing_map[r["id"]] = tr
                except Exception:
                    existing_map[r["id"]] = None

            items = []
            for r in records:
                item = {"id": r["id"], "fields": {}}
                for f in simple_fields:
                    item["fields"][f] = r.get(f) or ""
                if model_name == "ir.ui.menu":
                    item["parent_chain"] = parent_chain_map.get(r["id"], "")
                items.append(item)

            system_prompt = (
                f"You are a professional Odoo ERP translator specialising in {target_human}. "
                f"You translate business and technical UI strings from {source_human} to {target_human}. "
                "Produce natural, domain-aware translations — NOT literal word-by-word. "
                "Use standard terminology for the specific Odoo module (accounting, inventory, "
                "manufacturing, sales, etc.). Preserve punctuation, capitalisation, and placeholders "
                "like {var} or %s. For menu labels, use concise noun forms. "
                "Output ONLY valid JSON — no prose, no markdown fences."
            )
            user_prompt = (
                f"Odoo model: `{model_name}`\n"
                f"Target field(s): {simple_fields}\n"
                f"Target language: {target_human} ({target_lang})\n"
            )
            if context_hint:
                user_prompt += f"Domain hint: {context_hint}\n"
            user_prompt += (
                "\nTranslate each item. Respond with ONLY:\n"
                '{"translations": [{"id": <int>, "fields": {"<fieldname>": "<translation>"}}]}\n\n'
                f"Items ({len(items)}):\n{json.dumps(items, ensure_ascii=False, indent=2)}"
            )
            resp = _call_claude(system_prompt, user_prompt)
            if "_error" in resp:
                return {"error": f"[simple fields] {resp['_error']}", "raw": resp.get("_raw", "")}
            parsed = resp["_parsed"]
            usage = resp["_data"].get("usage", {})
            total_usage["input_tokens"] += usage.get("input_tokens", 0)
            total_usage["output_tokens"] += usage.get("output_tokens", 0)

            proposals = {}
            for entry in parsed.get("translations", []):
                rid = entry.get("id")
                if rid in ids:
                    proposals[rid] = entry.get("fields", {})
            for r in records:
                rid = r["id"]
                for f in simple_fields:
                    existing = None
                    if existing_map.get(rid):
                        try:
                            for le in existing_map[rid][0].get("translations", []):
                                if le.get("lang") == target_lang:
                                    existing = le.get("value")
                        except Exception:
                            pass
                    simple_preview.append({
                        "id": rid,
                        "field": f,
                        "kind": field_kinds[f],
                        "source": r.get(f) or "",
                        "existing_translation": existing,
                        "proposed_translation": proposals.get(rid, {}).get(f, ""),
                        "parent_chain": parent_chain_map.get(rid) if model_name == "ir.ui.menu" else None,
                    })
            simple_proposals_to_write = proposals
        else:
            simple_proposals_to_write = {}

        html_proposals_to_write = {}
        if html_fields:
            for f in html_fields:
                for rid in ids:
                    try:
                        tr_tuple = conn.execute_kw(model_name, "get_field_translations",
                                                   [[rid], f], {})
                        payload = tr_tuple[0] if isinstance(tr_tuple, (list, tuple)) else tr_tuple
                    except Exception as exc:
                        html_preview.append({"id": rid, "field": f, "kind": field_kinds[f],
                                             "error": f"extract failed: {exc}"})
                        continue
                    src_terms_ordered = []
                    seen = set()
                    existing_tr = {}
                    for item in (payload or []):
                        if not isinstance(item, dict):
                            continue
                        src = item.get("source") or ""
                        if src and src not in seen:
                            seen.add(src)
                            src_terms_ordered.append(src)
                        if item.get("lang") == target_lang:
                            existing_tr[src] = item.get("value")
                    if not src_terms_ordered:
                        html_preview.append({"id": rid, "field": f, "kind": field_kinds[f],
                                             "note": "No translatable terms found"})
                        continue

                    system_prompt = (
                        f"You are a professional Odoo ERP translator for {target_human}. "
                        "You translate HTML/XML content terms (each term is a serialised translatable block "
                        "from Odoo's html_translate engine, which may contain inline tags like <strong>, <a>, "
                        "<span>). PRESERVE all HTML tags exactly — only translate the visible text content. "
                        "Preserve attribute values (href, class, id) unchanged. "
                        "Produce natural, domain-aware translation. NO literal word-by-word. "
                        "Output ONLY valid JSON — no prose, no markdown fences."
                    )
                    items_list = [{"source": t, "existing": existing_tr.get(t)}
                                  for t in src_terms_ordered]
                    user_prompt = (
                        f"Odoo model: `{model_name}` (record id={rid})\n"
                        f"Field: `{f}` (kind={field_kinds[f]})\n"
                        f"Source language: {source_human} ({source_lang})\n"
                        f"Target language: {target_human} ({target_lang})\n"
                    )
                    if context_hint:
                        user_prompt += f"Domain hint: {context_hint}\n"
                    user_prompt += (
                        "\nTranslate each source term. Preserve HTML structure. "
                        "Respond with ONLY:\n"
                        '{"terms": [{"source": "<original>", "translation": "<translated>"}]}\n\n'
                        f"Terms ({len(items_list)}):\n{json.dumps(items_list, ensure_ascii=False, indent=2)}"
                    )
                    resp = _call_claude(system_prompt, user_prompt)
                    if "_error" in resp:
                        html_preview.append({"id": rid, "field": f, "kind": field_kinds[f],
                                             "error": resp["_error"]})
                        continue
                    parsed = resp["_parsed"]
                    usage = resp["_data"].get("usage", {})
                    total_usage["input_tokens"] += usage.get("input_tokens", 0)
                    total_usage["output_tokens"] += usage.get("output_tokens", 0)

                    term_map = {}
                    for t in parsed.get("terms", []):
                        s = t.get("source")
                        tr = t.get("translation")
                        if s and tr is not None:
                            term_map[s] = tr
                    html_proposals_to_write.setdefault(rid, {})[f] = term_map
                    html_preview.append({
                        "id": rid, "field": f, "kind": field_kinds[f],
                        "terms_count": len(src_terms_ordered),
                        "translated_count": len(term_map),
                        "sample_terms": [
                            {"source": s[:160], "existing": (existing_tr.get(s) or "")[:160],
                             "proposed": term_map.get(s, "")[:160]}
                            for s in src_terms_ordered[:5]
                        ],
                    })

        preview = {
            "model": model_name,
            "source_lang": source_lang,
            "target_lang": target_lang,
            "claude_model": claude_model,
            "field_kinds": field_kinds,
            "simple_translations": simple_preview,
            "html_xml_translations": html_preview,
            "claude_usage_total": total_usage,
        }
        if dry_run:
            preview["dry_run"] = True
            preview["note"] = "No writes. Set dry_run=false to apply."
            return preview

        written = 0
        errors = []
        for rid, fields_map in simple_proposals_to_write.items():
            for f, tr in fields_map.items():
                if not tr:
                    continue
                try:
                    conn.execute_kw(model_name, "update_field_translations",
                                    [[rid], f, {target_lang: tr}])
                    written += 1
                except Exception as exc:
                    errors.append({"id": rid, "field": f, "kind": "simple", "error": str(exc)})

        for rid, fields_map in html_proposals_to_write.items():
            for f, term_map in fields_map.items():
                if not term_map:
                    continue
                try:
                    conn.execute_kw(model_name, "update_field_translations",
                                    [[rid], f, {target_lang: term_map}])
                    written += 1
                except Exception as exc:
                    errors.append({"id": rid, "field": f, "kind": field_kinds.get(f),
                                   "error": str(exc)})

        return {
            "dry_run": False,
            "success": not errors,
            "translations_written": written,
            "errors": errors,
            "pre": preview,
        }

    elif name == "odoo_stock_mo_delete_draft":
        mo_id = int(args["mo_id"])
        dry_run = bool(args.get("dry_run", True))

        mo = conn.execute_kw(
            "mrp.production", "read", [[mo_id]],
            {"fields": ["id", "name", "state", "product_id", "product_qty", "qty_produced",
                        "origin", "procurement_group_id", "move_raw_ids", "move_finished_ids",
                        "company_id", "date_start"]},
        )
        if not mo:
            return {"error": f"mrp.production id={mo_id} not found"}
        mo = mo[0]
        if mo["state"] not in ("draft", "cancel"):
            return {"error": f"MO '{mo['name']}' state='{mo['state']}' — only draft/cancel can be deleted. "
                             "For confirmed/progress/done MOs use Odoo's standard cancel/unbuild flow."}
        if float(mo.get("qty_produced") or 0) > 0:
            return {"error": f"MO '{mo['name']}' has qty_produced={mo['qty_produced']} > 0. Refuse."}

        move_ids = list(mo.get("move_raw_ids", [])) + list(mo.get("move_finished_ids", []))
        if move_ids:
            moves = conn.execute_kw(
                "stock.move", "read", [move_ids],
                {"fields": ["id", "product_id", "state", "quantity", "product_uom_qty"]},
            )
            non_draft = [m for m in moves if m["state"] not in ("draft", "cancel")]
            if non_draft:
                return {"error": f"MO '{mo['name']}' has {len(non_draft)} non-draft/cancel stock.moves. "
                                 f"First offenders: {[(m['id'], m['state']) for m in non_draft[:3]]}"}
            any_qty = [m for m in moves if float(m.get("quantity") or 0) > 0]
            if any_qty:
                return {"error": f"MO '{mo['name']}' has {len(any_qty)} moves with quantity > 0. Refuse."}

        svl_model_exists = conn.execute_kw(
            "ir.model", "search_count",
            [[["model", "=", "stock.valuation.layer"]]],
        )
        svl_count = 0
        if svl_model_exists and move_ids:
            svl_count = conn.execute_kw(
                "stock.valuation.layer", "search_count",
                [[["stock_move_id", "in", move_ids]]],
            )
        elif move_ids:
            svl_count = conn.execute_kw(
                "stock.move", "search_count",
                [[["id", "in", move_ids], ["account_move_id", "!=", False]]],
            )
        if svl_count:
            return {"error": f"MO '{mo['name']}' has {svl_count} valuation/accounting records. Refuse."}

        acc_move_count = conn.execute_kw(
            "account.move", "search_count",
            [[["ref", "ilike", mo["name"]]]],
        )

        pg_id = mo["procurement_group_id"][0] if mo.get("procurement_group_id") else None
        pg_siblings = 0
        if pg_id:
            pg_siblings = conn.execute_kw(
                "mrp.production", "search_count",
                [[["procurement_group_id", "=", pg_id], ["id", "!=", mo_id]]],
            )

        preview = {
            "mo": mo,
            "move_ids": move_ids,
            "move_count": len(move_ids),
            "svl_or_valued_move_count": svl_count,
            "account_move_refs_matching_name": acc_move_count,
            "procurement_group_id": pg_id,
            "procurement_group_has_other_mos": bool(pg_siblings),
            "procurement_group_will_be_deleted": bool(pg_id) and not pg_siblings,
            "warnings": [],
        }
        if acc_move_count:
            preview["warnings"].append(
                f"{acc_move_count} account.move records reference name '{mo['name']}' (via ref ilike). "
                "These will NOT be deleted — manual review recommended."
            )
        if dry_run:
            preview["dry_run"] = True
            preview["note"] = "No changes made. Set dry_run=false to execute."
            return preview

        mrp_model = conn.execute_kw(
            "ir.model", "search_read", [[["model", "=", "mrp.production"]]],
            {"fields": ["id"], "limit": 1},
        )
        if not mrp_model:
            return {"error": "Could not resolve ir.model id for mrp.production"}

        move_ids_sql = "ARRAY[" + ",".join(str(i) for i in move_ids) + "]::integer[]" if move_ids else "ARRAY[]::integer[]"
        pg_cleanup = ""
        if pg_id and not pg_siblings:
            pg_cleanup = (
                f"env.cr.execute('DELETE FROM procurement_group WHERE id=%s AND "
                f"NOT EXISTS (SELECT 1 FROM mrp_production WHERE procurement_group_id=%s) AND "
                f"NOT EXISTS (SELECT 1 FROM stock_move WHERE group_id=%s)', "
                f"({pg_id}, {pg_id}, {pg_id})); "
            )
        code = (
            f"env.cr.execute(\"UPDATE mrp_production SET state='cancel' WHERE id={mo_id}\"); "
            f"env.cr.execute('DELETE FROM stock_move_line WHERE move_id = ANY(%s)', ({move_ids_sql},)) "
            f"if {bool(move_ids)} else None; "
            f"env.cr.execute('DELETE FROM stock_move WHERE id = ANY(%s)', ({move_ids_sql},)) "
            f"if {bool(move_ids)} else None; "
            f"env.cr.execute(\"DELETE FROM mrp_production WHERE id={mo_id}\"); "
            f"{pg_cleanup}"
            "env.invalidate_all()"
        )
        sa_id = conn.execute_kw(
            "ir.actions.server", "create",
            [{"name": f"MCP delete draft MO {mo_id}", "model_id": mrp_model[0]["id"],
              "state": "code", "code": code}],
        )
        try:
            conn.execute_kw("ir.actions.server", "run", [[sa_id]])
        finally:
            conn.execute_kw("ir.actions.server", "unlink", [[sa_id]])

        post_mo = conn.execute_kw("mrp.production", "search_count", [[["id", "=", mo_id]]])
        post_moves = conn.execute_kw("stock.move", "search_count",
                                     [[["id", "in", move_ids]]]) if move_ids else 0
        post_pg = conn.execute_kw("procurement.group", "search_count",
                                  [[["id", "=", pg_id]]]) if pg_id else 0
        return {
            "dry_run": False,
            "success": True,
            "pre": preview,
            "post": {
                "mo_remaining": post_mo,
                "moves_remaining": post_moves,
                "procurement_group_remaining": post_pg,
            },
        }

    elif name == "odoo_record_backup":
        model = args["model"]
        ids = [int(x) for x in args["ids"]]
        include_related = args.get("include_related") or []

        max_ids = int(os.environ.get("MCP_RECORD_BACKUP_MAX_IDS", "1000"))
        if len(ids) > max_ids:
            return {
                "error": (
                    f"odoo_record_backup: {len(ids)} ids exceeds cap {max_ids}. "
                    f"Split into batches or raise MCP_RECORD_BACKUP_MAX_IDS."
                )
            }

        all_fields = conn.execute_kw(model, "fields_get", [], {"attributes": ["type"]})
        readable_field_names = [n for n, d in all_fields.items() if d.get("type") != "binary"]
        records = conn.execute_kw(model, "read", [ids], {"fields": readable_field_names})

        # Per-related cardinality cap. Without it, an attacker (or a
        # well-meaning caller) can pull tens of thousands of records via
        # a permissive domain — memory blowup + audit-log bloat.
        max_related = int(os.environ.get("MCP_RECORD_BACKUP_MAX_RELATED", "5000"))
        related_dumps = {}
        for rel in include_related:
            rm = rel["model"]
            rd = rel.get("domain", [])
            rf = rel.get("fields") or None
            # Pre-flight count check on the target model
            count = conn.execute_kw(rm, "search_count", [rd])
            if count > max_related:
                return {
                    "error": (
                        f"odoo_record_backup: include_related {rm!r} domain "
                        f"matches {count} records, exceeds cap {max_related}. "
                        f"Tighten the domain or raise MCP_RECORD_BACKUP_MAX_RELATED."
                    ),
                    "primary_model": model,
                }
            if rf:
                related_records = conn.execute_kw(
                    rm, "search_read", [rd],
                    {"fields": rf, "limit": max_related},
                )
            else:
                ids_only = conn.execute_kw(rm, "search", [rd], {"limit": max_related})
                if ids_only:
                    rm_fields = conn.execute_kw(rm, "fields_get", [], {"attributes": ["type"]})
                    rm_readable = [n for n, d in rm_fields.items() if d.get("type") != "binary"]
                    related_records = conn.execute_kw(rm, "read", [ids_only], {"fields": rm_readable})
                else:
                    related_records = []
            related_dumps[rm] = related_records

        active_alias = args.get("connection") or "default"
        snapshot = {
            "backup_date_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "connection": active_alias,
            "primary": {
                "model": model,
                "ids": ids,
                "count": len(records),
                "field_count": len(readable_field_names),
                "records": records,
            },
            "related": related_dumps,
            "note": "Binary fields (images, attachments) excluded. Caller should persist this JSON "
                    "(e.g. write to ~/.claude/clients/<conn>/backup_<op>_<date>.json) before destructive ops.",
        }
        return snapshot

    elif name == "odoo_stock_close_unaccounted_value":
        record_id = int(args["record_id"])
        dry_run = bool(args.get("dry_run", True))
        src_override = args.get("source_model", "auto")
        grni_override = args.get("grni_account_id")

        if src_override == "auto":
            svl_model_exists = conn.execute_kw(
                "ir.model", "search_count",
                [[["model", "=", "stock.valuation.layer"]]],
            )
            source_model = "stock.valuation.layer" if svl_model_exists else "stock.move"
        else:
            source_model = src_override

        cat_fields_def = conn.execute_kw(
            "product.category", "fields_get", [],
            {"attributes": ["type", "relation"]},
        )
        has_l10n_bg_input = "l10n_bg_stock_input_account_id" in cat_fields_def
        has_legacy_input = "property_stock_account_input_categ_id" in cat_fields_def
        has_variation_acc = "account_stock_variation_id" in cat_fields_def

        if source_model == "stock.valuation.layer":
            fields_rec = ["id", "product_id", "quantity", "unit_cost", "value",
                          "remaining_qty", "remaining_value", "company_id",
                          "stock_move_id", "account_move_id", "description", "create_date"]
        else:
            fields_rec = ["id", "product_id", "quantity", "price_unit", "value",
                          "remaining_qty", "remaining_value", "company_id",
                          "account_move_id", "is_valued", "is_in", "is_out",
                          "reference", "name", "date", "create_date"]

        rec = conn.execute_kw(source_model, "read", [[record_id]], {"fields": fields_rec})
        if not rec:
            return {"error": f"{source_model} id={record_id} not found"}
        rec = rec[0]
        if rec.get("account_move_id"):
            return {"error": f"{source_model} {record_id} is NOT orphan — already linked to "
                             f"account.move {rec['account_move_id']}"}
        if source_model == "stock.move" and not rec.get("is_valued"):
            return {"error": f"stock.move {record_id} has is_valued=false — nothing to account for."}

        product_id = rec["product_id"][0]
        company_id = rec["company_id"][0]
        value = float(rec["value"])
        qty = float(rec["quantity"])

        if source_model == "stock.valuation.layer":
            desc = rec.get("description") or ""
            record_date = rec.get("create_date", "")[:10]
        else:
            desc = rec.get("reference") or rec.get("name") or ""
            record_date = (rec.get("date") or rec.get("create_date") or "")[:10]

        prod = conn.execute_kw(
            "product.product", "read", [[product_id]],
            {"fields": ["id", "default_code", "name", "categ_id"]},
        )
        if not prod:
            return {"error": f"product.product id={product_id} vanished"}
        categ_id = prod[0]["categ_id"][0]

        cat_read_fields = ["id", "name", "property_stock_valuation_account_id",
                           "property_stock_journal", "property_valuation"]
        if has_legacy_input:
            cat_read_fields.append("property_stock_account_input_categ_id")
        if has_l10n_bg_input:
            cat_read_fields.append("l10n_bg_stock_input_account_id")
        if has_variation_acc:
            cat_read_fields.append("account_stock_variation_id")

        categ = conn.execute_kw("product.category", "read", [[categ_id]], {"fields": cat_read_fields})
        if not categ:
            return {"error": f"product.category id={categ_id} not found"}
        categ = categ[0]
        if not categ["property_stock_valuation_account_id"]:
            return {"error": "category has no property_stock_valuation_account_id. "
                             f"Category: {categ}"}
        if not categ["property_stock_journal"]:
            return {"error": "category has no property_stock_journal. "
                             f"Category: {categ}"}
        if categ["property_valuation"] != "real_time":
            return {"error": f"category.property_valuation='{categ['property_valuation']}' — "
                             "only real_time valuation supported."}

        if grni_override is not None:
            grni_acc = int(grni_override)
            grni_source = "user_override"
        elif has_legacy_input and categ.get("property_stock_account_input_categ_id"):
            grni_acc = categ["property_stock_account_input_categ_id"][0]
            grni_source = "property_stock_account_input_categ_id (v14-18)"
        elif has_l10n_bg_input and categ.get("l10n_bg_stock_input_account_id"):
            grni_acc = categ["l10n_bg_stock_input_account_id"][0]
            grni_source = "l10n_bg_stock_input_account_id (v19 + l10n_bg_stock_account)"
        elif has_variation_acc and categ.get("account_stock_variation_id"):
            grni_acc = categ["account_stock_variation_id"][0]
            grni_source = "account_stock_variation_id (v19 vanilla fallback)"
        else:
            return {"error": "Cannot auto-detect GRNI account. Provide grni_account_id explicitly. "
                             f"Available category fields: {list(categ.keys())}"}

        stock_acc = categ["property_stock_valuation_account_id"][0]
        journal_id = categ["property_stock_journal"][0]

        journal = conn.execute_kw(
            "account.journal", "read", [[journal_id]],
            {"fields": ["id", "name", "type", "code", "company_id"]},
        )
        if not journal:
            return {"error": f"account.journal id={journal_id} not found"}
        journal = journal[0]
        if journal["type"] != "general":
            return {"error": f"Journal '{journal['name']}' has type='{journal['type']}' — "
                             "only 'general' journals are supported for Inventory Valuation entries."}
        j_company = journal["company_id"][0] if journal.get("company_id") else None
        if j_company is not None and j_company != company_id:
            return {"error": f"Journal company_id={j_company} does not match record company_id={company_id}."}

        date = args.get("date") or record_date
        if not date:
            return {"error": "date is required (could not derive from record)"}
        try:
            datetime.fromisoformat(date)
        except ValueError as exc:
            return {"error": f"Invalid date '{date}': {exc}. Use ISO format YYYY-MM-DD."}

        ref_prefix = "SVL" if source_model == "stock.valuation.layer" else "StockMove"
        ref = f"{ref_prefix} {record_id} - {desc}"[:200]
        line_name = desc[:200]

        preview = {
            "source_model": source_model,
            "record": rec,
            "product": prod[0],
            "category": categ,
            "journal": journal,
            "grni_account_source": grni_source,
            "journal_entry_to_create": {
                "journal_id": journal_id,
                "date": date,
                "ref": ref,
                "company_id": company_id,
                "lines": [
                    {"account_id": stock_acc, "debit": value, "credit": 0, "quantity": qty},
                    {"account_id": grni_acc, "debit": 0, "credit": value, "quantity": 0},
                ],
            },
        }
        if dry_run:
            preview["dry_run"] = True
            preview["note"] = "No changes made. Set dry_run=false to execute."
            return preview

        am_model = conn.execute_kw(
            "ir.model", "search_read", [[["model", "=", "account.move"]]],
            {"fields": ["id"], "limit": 1},
        )
        if not am_model:
            return {"error": "Could not resolve ir.model id for account.move"}

        ref_py = json.dumps(ref)
        date_py = json.dumps(date)
        name_py = json.dumps(line_name)
        update_table = "stock_valuation_layer" if source_model == "stock.valuation.layer" else "stock_move"
        code = (
            f"move = env['account.move'].with_company({company_id}).create({{"
            f"'move_type': 'entry', 'journal_id': {journal_id}, "
            f"'date': {date_py}, 'ref': {ref_py}, 'company_id': {company_id}, "
            f"'line_ids': ["
            f"(0, 0, {{'account_id': {stock_acc}, 'name': {name_py}, "
            f"'debit': {value}, 'credit': 0.0, 'product_id': {product_id}, 'quantity': {qty}}}), "
            f"(0, 0, {{'account_id': {grni_acc}, 'name': {name_py}, "
            f"'debit': 0.0, 'credit': {value}, 'product_id': {product_id}, 'quantity': 0.0}})"
            f"]}}); "
            f"move.action_post(); "
            f"env.cr.execute('UPDATE {update_table} SET account_move_id=%s WHERE id=%s', "
            f"(move.id, {record_id})); "
            f"env[{json.dumps(source_model)}].browse({record_id}).invalidate_recordset(); "
            f"action = {{'type': 'ir.actions.act_window', 'res_model': 'account.move', 'res_id': move.id}}"
        )
        sa_id = conn.execute_kw(
            "ir.actions.server", "create",
            [{"name": f"MCP close unaccounted {source_model} {record_id}",
              "model_id": am_model[0]["id"], "state": "code", "code": code}],
        )
        try:
            result = conn.execute_kw("ir.actions.server", "run", [[sa_id]])
        finally:
            conn.execute_kw("ir.actions.server", "unlink", [[sa_id]])

        new_move_id = result.get("res_id") if isinstance(result, dict) else None
        post_rec = conn.execute_kw(
            source_model, "read", [[record_id]], {"fields": ["id", "account_move_id"]},
        )
        post_move = None
        if new_move_id:
            post_move = conn.execute_kw(
                "account.move", "read", [[new_move_id]],
                {"fields": ["id", "name", "state", "journal_id", "date", "ref", "amount_total"]},
            )
        return {
            "dry_run": False,
            "success": True,
            "source_model": source_model,
            "grni_account_source": grni_source,
            "pre": preview,
            "post": {
                "record": post_rec[0] if post_rec else None,
                "account_move": post_move[0] if post_move else None,
            },
        }

    elif name == "odoo_stock_initial_import":
        company_id = int(args["company_id"])
        accounting_date = str(args["accounting_date"])
        tz_name = str(args["tz"])
        items = args.get("items") or []
        ref_prefix = args.get("reference_prefix") or "Product Quantity Updated"
        dry_run = bool(args.get("dry_run", True))

        if not items:
            return {"error": "items list is empty"}
        try:
            tz = _resolve_tz(tz_name)
            utc_dt = _local_eod_to_utc(accounting_date, tz)
        except ValueError as exc:
            return {"error": str(exc)}
        utc_sql = utc_dt.strftime("%Y-%m-%d %H:%M:%S")

        svl_exists = conn.execute_kw(
            "ir.model", "search_count", [[["model", "=", "stock.valuation.layer"]]],
        )
        version_branch = "v18" if svl_exists else "v19"
        major = _odoo_major_version(conn)

        vloc = conn.execute_kw(
            "stock.location", "search_read",
            [[["usage", "=", "inventory"], ["company_id", "in", [False, company_id]]]],
            {"fields": ["id", "name", "complete_name"], "limit": 1},
        )
        if not vloc:
            return {"error": "No inventory adjustment virtual location found (usage='inventory')"}
        vloc_id = vloc[0]["id"]

        product_ids = sorted({int(it["product_id"]) for it in items})
        location_ids = sorted({int(it["location_id"]) for it in items})
        products = conn.execute_kw(
            "product.product", "read", [product_ids],
            {"fields": ["id", "default_code", "name", "categ_id", "is_storable",
                        "type", "tracking", "uom_id", "product_tmpl_id"]},
        )
        prod_by_id = {p["id"]: p for p in products}
        missing_products = [pid for pid in product_ids if pid not in prod_by_id]
        if missing_products:
            return {"error": f"Unknown product_ids: {missing_products}"}

        locations = conn.execute_kw(
            "stock.location", "read", [location_ids],
            {"fields": ["id", "name", "complete_name", "usage", "company_id"]},
        )
        loc_by_id = {l["id"]: l for l in locations}
        missing_locs = [lid for lid in location_ids if lid not in loc_by_id]
        if missing_locs:
            return {"error": f"Unknown location_ids: {missing_locs}"}
        for lid, lrec in loc_by_id.items():
            lcomp = lrec["company_id"][0] if lrec.get("company_id") else None
            if lcomp not in (None, company_id):
                return {"error": f"Location {lid} company={lcomp} does not match requested {company_id}"}
            if lrec["usage"] != "internal":
                return {"error": f"Location {lid} usage='{lrec['usage']}' — must be 'internal'"}

        categ_ids = sorted({p["categ_id"][0] for p in products if p.get("categ_id")})
        categs = conn.execute_kw(
            "product.category", "read", [categ_ids],
            {"fields": ["id", "name", "complete_name", "property_valuation", "property_cost_method"]},
        )
        categ_by_id = {c["id"]: c for c in categs}

        # Pre-flight: refuse if any target quant has on-hand > 0 (avoid double-posting).
        existing_quants = conn.execute_kw(
            "stock.quant", "search_read",
            [[["product_id", "in", product_ids], ["location_id", "in", location_ids],
              ["company_id", "=", company_id]]],
            {"fields": ["id", "product_id", "location_id", "lot_id", "quantity",
                        "reserved_quantity", "in_date"]},
        )
        nonzero_quants = [q for q in existing_quants if float(q.get("quantity") or 0) != 0.0]

        ref_label = f"{ref_prefix} [Accounted on {accounting_date}]"
        total_value = sum(float(it["value"]) for it in items)
        total_qty = sum(float(it["quantity"]) for it in items)

        items_detail = []
        for it in items:
            p = prod_by_id[int(it["product_id"])]
            l = loc_by_id[int(it["location_id"])]
            items_detail.append({
                "product_id": p["id"],
                "product_code": p.get("default_code"),
                "product_name": p.get("name"),
                "location_id": l["id"],
                "location_name": l["complete_name"],
                "quantity": float(it["quantity"]),
                "unit_cost": float(it["unit_cost"]),
                "value": float(it["value"]),
                "lot_id": int(it["lot_id"]) if it.get("lot_id") else None,
                "tracking": p.get("tracking"),
            })

        preview = {
            "tz": tz_name,
            "accounting_date": accounting_date,
            "utc_timestamp": utc_sql,
            "version_branch": version_branch,
            "odoo_major": major,
            "company_id": company_id,
            "virtual_location_id": vloc_id,
            "items_count": len(items),
            "total_quantity": total_qty,
            "total_value": total_value,
            "reference": ref_label,
            "categories": categ_by_id,
            "items": items_detail,
            "existing_quants_at_target": existing_quants,
            "nonzero_existing_quants_count": len(nonzero_quants),
        }

        if nonzero_quants:
            preview["error"] = (
                f"{len(nonzero_quants)} existing stock.quant have non-zero quantity for the "
                "targeted (product, location). Run odoo_stock_initial_delete first, or adjust inputs."
            )
            return preview

        if dry_run:
            preview["dry_run"] = True
            preview["note"] = (f"No changes made. Would write backup then execute {len(items)} "
                               f"SQL INSERTs in {version_branch} branch.")
            return preview

        alias = args.get("connection") or "default"
        bkp = _backup_write("stock_initial_import", alias, {
            "company_id": company_id,
            "plan": preview,
            "pre_state": {"stock_quant": existing_quants},
        })
        if "error" in bkp:
            return {"error": f"Refusing to proceed without backup. {bkp['error']}", "hint": bkp.get("hint")}

        sm_model = conn.execute_kw(
            "ir.model", "search_read", [[["model", "=", "stock.move"]]],
            {"fields": ["id"], "limit": 1},
        )
        if not sm_model:
            return {"error": "Could not resolve ir.model id for stock.move"}

        uid = conn.uid if hasattr(conn, "uid") else 1
        date_lit = _sql_lit(utc_sql)
        ref_lit = _sql_lit(ref_label)

        stmts = []
        # Remove any zero-qty stock_quant rows to avoid UNIQUE clashes on re-insert.
        if existing_quants:
            existing_ids = ",".join(str(q["id"]) for q in existing_quants)
            stmts.append(f"env.cr.execute(\"DELETE FROM stock_quant WHERE id IN ({existing_ids})\")")

        for it in items:
            pid = int(it["product_id"])
            lid = int(it["location_id"])
            qty = float(it["quantity"])
            unit_cost = float(it["unit_cost"])
            value = float(it["value"])
            lot_id = int(it["lot_id"]) if it.get("lot_id") else None
            lot_sql = str(lot_id) if lot_id else "NULL"
            p = prod_by_id[pid]
            uom_id = p["uom_id"][0] if p.get("uom_id") else None
            if not uom_id:
                return {"error": f"Product {pid} has no uom_id"}
            src_loc = vloc_id
            dst_loc = lid

            if version_branch == "v18":
                stmts.append(
                    f"env.cr.execute(\"INSERT INTO stock_move "
                    f"(name, reference, state, date, company_id, product_id, product_uom, "
                    f"product_uom_qty, quantity, location_id, location_dest_id, is_inventory, "
                    f"procure_method, create_uid, write_uid, create_date, write_date) VALUES "
                    f"({ref_lit}, {ref_lit}, 'done', {date_lit}, {company_id}, {pid}, {uom_id}, "
                    f"{qty}, {qty}, {src_loc}, {dst_loc}, TRUE, 'make_to_stock', {uid}, {uid}, "
                    f"{date_lit}, {date_lit}) RETURNING id\"); sm_id = env.cr.fetchone()[0]"
                )
                stmts.append(
                    f"env.cr.execute(\"INSERT INTO stock_move_line "
                    f"(move_id, company_id, product_id, product_uom_id, quantity, location_id, "
                    f"location_dest_id, lot_id, state, date, create_uid, write_uid, create_date, write_date) "
                    f"VALUES (%s, {company_id}, {pid}, {uom_id}, {qty}, {src_loc}, {dst_loc}, {lot_sql}, "
                    f"'done', {date_lit}, {uid}, {uid}, {date_lit}, {date_lit})\", (sm_id,))"
                )
                stmts.append(
                    f"env.cr.execute(\"INSERT INTO stock_valuation_layer "
                    f"(company_id, product_id, stock_move_id, quantity, uom_id, unit_cost, value, "
                    f"remaining_qty, remaining_value, description, create_uid, write_uid, create_date, write_date) "
                    f"VALUES ({company_id}, {pid}, %s, {qty}, {uom_id}, {unit_cost}, {value}, {qty}, {value}, "
                    f"{ref_lit}, {uid}, {uid}, {date_lit}, {date_lit})\", (sm_id,))"
                )
            else:  # v19
                stmts.append(
                    f"env.cr.execute(\"INSERT INTO stock_move "
                    f"(name, reference, state, date, company_id, product_id, product_uom, "
                    f"product_uom_qty, quantity, location_id, location_dest_id, is_inventory, "
                    f"is_valued, is_in, value, price_unit, remaining_qty, remaining_value, "
                    f"procure_method, create_uid, write_uid, create_date, write_date) VALUES "
                    f"({ref_lit}, {ref_lit}, 'done', {date_lit}, {company_id}, {pid}, {uom_id}, "
                    f"{qty}, {qty}, {src_loc}, {dst_loc}, TRUE, TRUE, TRUE, {value}, {unit_cost}, "
                    f"{qty}, {value}, 'make_to_stock', {uid}, {uid}, {date_lit}, {date_lit}) "
                    f"RETURNING id\"); sm_id = env.cr.fetchone()[0]"
                )
                stmts.append(
                    f"env.cr.execute(\"INSERT INTO stock_move_line "
                    f"(move_id, company_id, product_id, product_uom_id, quantity, location_id, "
                    f"location_dest_id, lot_id, state, date, create_uid, write_uid, create_date, write_date) "
                    f"VALUES (%s, {company_id}, {pid}, {uom_id}, {qty}, {src_loc}, {dst_loc}, {lot_sql}, "
                    f"'done', {date_lit}, {uid}, {uid}, {date_lit}, {date_lit})\", (sm_id,))"
                )
            stmts.append(
                f"env.cr.execute(\"INSERT INTO stock_quant "
                f"(product_id, location_id, lot_id, company_id, quantity, reserved_quantity, in_date, "
                f"create_uid, write_uid, create_date, write_date) VALUES "
                f"({pid}, {dst_loc}, {lot_sql}, {company_id}, {qty}, 0, {date_lit}, {uid}, {uid}, "
                f"{date_lit}, {date_lit})\")"
            )

        stmts.append("env.cr.commit()")
        code = "\n".join(stmts)
        sa_id = conn.execute_kw(
            "ir.actions.server", "create",
            [{"name": "MCP stock initial import", "model_id": sm_model[0]["id"],
              "state": "code", "code": code}],
        )
        try:
            conn.execute_kw("ir.actions.server", "run", [[sa_id]])
        finally:
            conn.execute_kw("ir.actions.server", "unlink", [[sa_id]])

        post_quants = conn.execute_kw(
            "stock.quant", "search_read",
            [[["product_id", "in", product_ids], ["location_id", "in", location_ids],
              ["company_id", "=", company_id]]],
            {"fields": ["id", "product_id", "location_id", "lot_id", "quantity", "in_date"]},
        )
        return {
            "dry_run": False,
            "success": True,
            "version_branch": version_branch,
            "items_inserted": len(items),
            "total_value": total_value,
            "total_quantity": total_qty,
            "backup": bkp,
            "post": {"stock_quant": post_quants},
        }

    elif name == "odoo_stock_initial_delete":
        company_id = int(args["company_id"])
        tz_name = str(args["tz"])
        date_from = args.get("date_from")
        date_to = args.get("date_to")
        location_ids = args.get("location_ids")
        dry_run = bool(args.get("dry_run", True))

        try:
            tz = _resolve_tz(tz_name)
        except ValueError as exc:
            return {"error": str(exc)}

        svl_exists = conn.execute_kw(
            "ir.model", "search_count", [[["model", "=", "stock.valuation.layer"]]],
        )
        version_branch = "v18" if svl_exists else "v19"

        domain = [["is_inventory", "=", True], ["company_id", "=", company_id]]
        if date_from:
            try:
                y, m, d = (int(x) for x in date_from.split("-"))
                utc_from = datetime(y, m, d, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
                domain.append(["date", ">=", utc_from.strftime("%Y-%m-%d %H:%M:%S")])
            except Exception:
                return {"error": f"Invalid date_from '{date_from}'. Use YYYY-MM-DD."}
        if date_to:
            try:
                y, m, d = (int(x) for x in date_to.split("-"))
                utc_to = datetime(y, m, d, 23, 59, 59, tzinfo=tz).astimezone(timezone.utc)
                domain.append(["date", "<=", utc_to.strftime("%Y-%m-%d %H:%M:%S")])
            except Exception:
                return {"error": f"Invalid date_to '{date_to}'. Use YYYY-MM-DD."}
        loc_filter_ids = None
        if location_ids:
            loc_filter_ids = [int(x) for x in location_ids]
            domain += ["|", ["location_id", "in", loc_filter_ids],
                       ["location_dest_id", "in", loc_filter_ids]]

        move_fields = ["id", "name", "date", "product_id", "quantity", "location_id",
                       "location_dest_id", "company_id", "state", "is_inventory"]
        if version_branch == "v19":
            move_fields += ["value", "is_valued", "account_move_id"]
        sms = conn.execute_kw("stock.move", "search_read", [domain], {"fields": move_fields})
        if not sms:
            return {"error": f"No stock.move (is_inventory=True) for company {company_id} "
                             "matching filters.", "domain": domain, "version_branch": version_branch}
        move_ids = [m["id"] for m in sms]

        smls = conn.execute_kw(
            "stock.move.line", "search_read", [[["move_id", "in", move_ids]]],
            {"fields": ["id", "move_id", "product_id", "quantity", "lot_id",
                        "location_id", "location_dest_id"]},
        )

        svls = []
        if version_branch == "v18":
            svls = conn.execute_kw(
                "stock.valuation.layer", "search_read", [[["stock_move_id", "in", move_ids]]],
                {"fields": ["id", "stock_move_id", "product_id", "value", "unit_cost", "account_move_id"]},
            )
            accounted = [s for s in svls if s.get("account_move_id")]
            acc_field_source = "stock.valuation.layer.account_move_id"
        else:
            accounted = [m for m in sms if m.get("account_move_id")]
            acc_field_source = "stock.move.account_move_id"

        if accounted:
            return {
                "error": f"{len(accounted)} records have {acc_field_source} set. "
                         "Reverse the associated account.move entries first, then re-run delete.",
                "accounted_ids": [r["id"] for r in accounted][:20],
                "version_branch": version_branch,
            }

        prod_ids = sorted({m["product_id"][0] for m in sms if m.get("product_id")})
        loc_ids_all = set()
        for m in sms:
            if m.get("location_id"):
                loc_ids_all.add(m["location_id"][0])
            if m.get("location_dest_id"):
                loc_ids_all.add(m["location_dest_id"][0])
        loc_ids_all = sorted(loc_ids_all)

        quants = conn.execute_kw(
            "stock.quant", "search_read",
            [[["product_id", "in", prod_ids], ["location_id", "in", loc_ids_all],
              ["company_id", "=", company_id]]],
            {"fields": ["id", "product_id", "location_id", "lot_id", "quantity",
                        "reserved_quantity", "in_date"]},
        )

        alias = args.get("connection") or "default"
        bkp = _backup_write("stock_initial_delete", alias, {
            "company_id": company_id,
            "version_branch": version_branch,
            "filters": {"date_from": date_from, "date_to": date_to,
                        "location_ids": location_ids, "tz": tz_name},
            "affected": {
                "stock_move": sms,
                "stock_move_line": smls,
                "stock_valuation_layer": svls,
                "stock_quant_before": quants,
            },
        })
        if "error" in bkp:
            return {"error": f"Refusing to proceed without backup. {bkp['error']}", "hint": bkp.get("hint")}

        preview = {
            "tz": tz_name,
            "version_branch": version_branch,
            "company_id": company_id,
            "filters": {"date_from": date_from, "date_to": date_to, "location_ids": location_ids},
            "stock_move_count": len(sms),
            "stock_move_line_count": len(smls),
            "stock_valuation_layer_count": len(svls),
            "stock_quant_to_zero": len(quants),
            "backup": bkp,
            "sample_moves": sms[:5],
        }
        if dry_run:
            preview["dry_run"] = True
            preview["note"] = "No changes made. Set dry_run=false to execute (backup has been written)."
            return preview

        sm_model = conn.execute_kw(
            "ir.model", "search_read", [[["model", "=", "stock.move"]]],
            {"fields": ["id"], "limit": 1},
        )
        if not sm_model:
            return {"error": "Could not resolve ir.model id for stock.move"}

        uid = conn.uid if hasattr(conn, "uid") else 1
        move_tuple = ",".join(str(i) for i in move_ids)
        loc_tuple = ",".join(str(i) for i in loc_ids_all) or "0"
        prod_tuple = ",".join(str(i) for i in prod_ids) or "0"

        stmts = []
        if version_branch == "v18":
            stmts.append(
                f"env.cr.execute(\"DELETE FROM stock_valuation_layer WHERE stock_move_id IN ({move_tuple})\"); "
                f"svl_n = env.cr.rowcount"
            )
        stmts.append(
            f"env.cr.execute(\"DELETE FROM stock_move_line WHERE move_id IN ({move_tuple})\"); "
            f"sml_n = env.cr.rowcount"
        )
        stmts.append(
            f"env.cr.execute(\"DELETE FROM stock_move WHERE id IN ({move_tuple})\"); "
            f"sm_n = env.cr.rowcount"
        )
        stmts.append(
            f"env.cr.execute(\"UPDATE stock_quant SET quantity=0, reserved_quantity=0, "
            f"write_date=NOW(), write_uid={uid} WHERE company_id={company_id} AND "
            f"product_id IN ({prod_tuple}) AND location_id IN ({loc_tuple})\"); "
            f"sq_n = env.cr.rowcount"
        )
        stmts.append("env.cr.commit()")
        code = "\n".join(stmts)

        sa_id = conn.execute_kw(
            "ir.actions.server", "create",
            [{"name": "MCP stock initial delete", "model_id": sm_model[0]["id"],
              "state": "code", "code": code}],
        )
        try:
            conn.execute_kw("ir.actions.server", "run", [[sa_id]])
        finally:
            conn.execute_kw("ir.actions.server", "unlink", [[sa_id]])

        remaining = conn.execute_kw("stock.move", "search_count", [[["id", "in", move_ids]]])
        post_quants = conn.execute_kw(
            "stock.quant", "search_read", [[["id", "in", [q["id"] for q in quants]]]],
            {"fields": ["id", "quantity"]},
        )
        return {
            "dry_run": False,
            "success": remaining == 0,
            "version_branch": version_branch,
            "stock_move_remaining": remaining,
            "stock_quant_post": post_quants,
            "backup": bkp,
        }

    elif name == "odoo_stock_initial_opening_journal":
        company_id = int(args["company_id"])
        accounting_date = str(args["accounting_date"])
        tz_name = str(args["tz"])
        contra_override = args.get("contra_account_id")
        journal_override = args.get("journal_id")
        ref_arg = args.get("ref")
        skip_dup = bool(args.get("skip_if_exists_on_date", True))
        dry_run = bool(args.get("dry_run", True))

        try:
            tz = _resolve_tz(tz_name)
            y, m, d = (int(x) for x in accounting_date.split("-"))
        except (ValueError, Exception) as exc:
            return {"error": f"tz/accounting_date invalid: {exc}"}

        utc_start = datetime(y, m, d, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        utc_end = datetime(y, m, d, 23, 59, 59, tzinfo=tz).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        svl_exists = conn.execute_kw(
            "ir.model", "search_count", [[["model", "=", "stock.valuation.layer"]]],
        )
        version_branch = "v18" if svl_exists else "v19"

        if version_branch == "v18":
            recs = conn.execute_kw(
                "stock.valuation.layer", "search_read",
                [[["company_id", "=", company_id],
                  ["create_date", ">=", utc_start], ["create_date", "<=", utc_end]]],
                {"fields": ["id", "product_id", "value", "quantity", "account_move_id"]},
            )
        else:
            recs = conn.execute_kw(
                "stock.move", "search_read",
                [[["company_id", "=", company_id], ["is_inventory", "=", True],
                  ["is_valued", "=", True],
                  ["date", ">=", utc_start], ["date", "<=", utc_end]]],
                {"fields": ["id", "product_id", "value", "quantity", "account_move_id"]},
            )

        if not recs:
            return {"error": f"No {version_branch} stock valuation records found on {accounting_date} "
                             f"(tz={tz_name}) for company {company_id}."}
        already_accounted = [r for r in recs if r.get("account_move_id")]
        if already_accounted:
            return {"error": f"{len(already_accounted)} records already have account_move_id. "
                             "Reverse those first.",
                    "already_accounted_ids": [r["id"] for r in already_accounted][:20]}

        product_ids = sorted({r["product_id"][0] for r in recs})
        products = conn.execute_kw(
            "product.product", "read", [product_ids],
            {"fields": ["id", "categ_id", "default_code", "name"]},
        )
        categ_ids = sorted({p["categ_id"][0] for p in products})
        categs = conn.execute_kw(
            "product.category", "read", [categ_ids],
            {"fields": ["id", "name", "complete_name",
                        "property_stock_valuation_account_id", "property_valuation"]},
        )
        cat_by_id = {c["id"]: c for c in categs}
        prod_to_cat = {p["id"]: p["categ_id"][0] for p in products}

        sums_by_acc = {}
        for r in recs:
            pid = r["product_id"][0]
            cat = cat_by_id[prod_to_cat[pid]]
            val_acc = cat.get("property_stock_valuation_account_id")
            if not val_acc:
                return {"error": f"Category '{cat['complete_name']}' has no "
                                 "property_stock_valuation_account_id"}
            acc_id = val_acc[0]
            b = sums_by_acc.setdefault(acc_id, {"debit": 0.0, "cat_names": set(), "rec_ids": []})
            b["debit"] += float(r["value"])
            b["cat_names"].add(cat["complete_name"])
            b["rec_ids"].append(r["id"])

        for b in sums_by_acc.values():
            b["debit"] = round(b["debit"], 2)
            b["cat_names"] = sorted(b["cat_names"])
        total_debit = round(sum(b["debit"] for b in sums_by_acc.values()), 2)

        if contra_override:
            contra_acc = int(contra_override)
        else:
            cands = conn.execute_kw(
                "account.account", "search_read",
                [[["code", "=", "122000"], ["company_ids", "in", company_id]]],
                {"fields": ["id", "code", "name"], "limit": 1},
            )
            if not cands:
                cands = conn.execute_kw(
                    "account.account", "search_read", [[["code", "=", "122000"]]],
                    {"fields": ["id", "code", "name"], "limit": 1},
                )
            if not cands:
                return {"error": "No account with code '122000' found. "
                                 "Pass contra_account_id explicitly."}
            contra_acc = cands[0]["id"]

        if journal_override:
            journal_id = int(journal_override)
        else:
            journals = conn.execute_kw(
                "account.journal", "search_read",
                [[["type", "=", "general"], ["company_id", "=", company_id]]],
                {"fields": ["id", "name", "code"], "limit": 1},
            )
            if not journals:
                return {"error": "No general-type journal found. Pass journal_id explicitly."}
            journal_id = journals[0]["id"]

        stock_accs = list(sums_by_acc.keys())
        existing_lines = conn.execute_kw(
            "account.move.line", "search_read",
            [[["account_id", "in", stock_accs], ["date", "=", accounting_date],
              ["company_id", "=", company_id], ["parent_state", "=", "posted"]]],
            {"fields": ["id", "account_id", "debit", "credit", "move_id", "ref"]},
        )

        ref_label = ref_arg or f"Opening balance initial stock {accounting_date}"
        dr_lines = []
        for acc_id, b in sums_by_acc.items():
            dr_lines.append({
                "account_id": acc_id,
                "debit": b["debit"],
                "credit": 0.0,
                "name": f"Initial stock — {', '.join(b['cat_names'])}",
                "source_record_count": len(b["rec_ids"]),
            })
        cr_line = {"account_id": contra_acc, "debit": 0.0, "credit": total_debit, "name": ref_label}

        preview = {
            "tz": tz_name,
            "accounting_date": accounting_date,
            "version_branch": version_branch,
            "company_id": company_id,
            "journal_id": journal_id,
            "contra_account_id": contra_acc,
            "total": total_debit,
            "records_found": len(recs),
            "dr_lines": dr_lines,
            "cr_line": cr_line,
            "ref": ref_label,
            "existing_lines_on_date": existing_lines,
        }

        if existing_lines and skip_dup:
            preview["error"] = (
                f"Found {len(existing_lines)} posted account.move.line for accounts {stock_accs} "
                f"on {accounting_date}. Opening balance may already be booked. "
                "Pass skip_if_exists_on_date=false to override."
            )
            return preview

        if dry_run:
            preview["dry_run"] = True
            preview["note"] = "No changes made. Set dry_run=false to create + post."
            return preview

        line_ids = []
        for l in dr_lines:
            line_ids.append((0, 0, {"account_id": l["account_id"], "debit": l["debit"],
                                    "credit": 0.0, "name": l["name"]}))
        line_ids.append((0, 0, {"account_id": cr_line["account_id"], "debit": 0.0,
                                "credit": cr_line["credit"], "name": cr_line["name"]}))

        new_move_id = conn.execute_kw(
            "account.move", "create",
            [{"journal_id": journal_id, "date": accounting_date, "ref": ref_label,
              "company_id": company_id, "line_ids": line_ids}],
        )
        conn.execute_kw("account.move", "action_post", [[new_move_id]])

        alias = args.get("connection") or "default"
        new_move = conn.execute_kw(
            "account.move", "read", [[new_move_id]],
            {"fields": ["id", "name", "state", "date", "ref", "amount_total", "line_ids"]},
        )
        bkp = _backup_write("stock_initial_opening_journal", alias, {
            "plan": preview,
            "created_move": new_move[0] if new_move else None,
        })
        return {
            "dry_run": False,
            "success": True,
            "version_branch": version_branch,
            "account_move_id": new_move_id,
            "account_move": new_move[0] if new_move else None,
            "backup": bkp,
        }

    # ── AI Tokenizer (l10n_bg_claude_terminal v1.23+) ──
    elif name == "ai_tokenize_record":
        result = conn.execute_kw(
            "ai.view.registry", "tokenize_record",
            [args["model"], int(args["id"]), args.get("view_type", "form")],
        )
        return result

    elif name == "ai_tokenize_collection":
        # Find or create registry entry, then run action_tokenize_all on it.
        ir_model = conn.execute_kw("ir.model", "search_read",
            [[["model", "=", args["model"]]]],
            {"fields": ["id"], "limit": 1})
        if not ir_model:
            return {"error": f"Unknown model: {args['model']}"}
        view_type = args.get("view_type", "form")
        registry_ids = conn.execute_kw("ai.view.registry", "search",
            [[["model_id", "=", ir_model[0]["id"]], ["view_type", "=", view_type]]],
            {"limit": 1})
        if not registry_ids:
            registry_id = conn.execute_kw("ai.view.registry", "create",
                [{"model_id": ir_model[0]["id"], "view_type": view_type, "active": True}])
            conn.execute_kw("ai.view.registry", "action_parse_arch", [[registry_id]])
            registry_ids = [registry_id]
        # Activate if archived
        conn.execute_kw("ai.view.registry", "write",
            [registry_ids, {"active": True}])
        conn.execute_kw("ai.view.registry", "action_tokenize_all", [registry_ids])
        # Return doc count for this registry
        count = conn.execute_kw("ai.composite.document", "search_count",
            [[["registry_id", "=", registry_ids[0]], ["state", "=", "indexed"]]])
        return {"ok": True, "registry_id": registry_ids[0], "indexed_count": count}

    elif name == "ai_search_similar":
        kwargs = {
            "query": args["query"],
            "limit": int(args.get("limit", 10)),
            "score_threshold": float(args.get("score_threshold", 0.0)),
        }
        if args.get("model"):
            kwargs["model_name"] = args["model"]
        if args.get("view_type"):
            kwargs["view_type"] = args["view_type"]
        if args.get("company_id"):
            kwargs["company_id"] = int(args["company_id"])
        return conn.execute_kw(
            "ai.composite.document", "search_similar",
            [], kwargs,
        )

    elif name == "ai_list_documents":
        domain = []
        if args.get("model"):
            domain.append(["model_name", "=", args["model"]])
        if args.get("state"):
            domain.append(["state", "=", args["state"]])
        records = conn.execute_kw(
            "ai.composite.document", "search_read",
            [domain],
            {
                "fields": ["display_name", "model_name", "res_id", "view_type",
                           "state", "token_count", "qdrant_point_id",
                           "source_write_date", "error_message"],
                "limit": int(args.get("limit", 50)),
                "order": "write_date desc",
            },
        )
        return {"count": len(records), "records": records}

    elif name == "ai_collection_info":
        return conn.execute_kw("ai.composite.document", "collection_stats", [])

    # ── AI Invoice Extraction + Billing Ledger ────────
    elif name == "ai_invoice_extract":
        import base64 as _b64
        import json as _json

        attachment_id = int(args["attachment_id"])
        move_id = int(args.get("move_id") or 0)
        source = args.get("source", "upload")
        source_msg_id = args.get("source_message_id") or None
        model_override = args.get("model_override") or None
        write_back = bool(args.get("write_back", True))
        tenant_tier = args.get("tenant_tier", "business")

        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        api_key, base_url = _ai_tenant_credentials(tenant_code)
        if not api_key:
            return {"error": (
                "No Anthropic API key configured. Set ANTHROPIC_API_KEY "
                "or ANTHROPIC_API_KEY_<TENANT> env var."
            )}

        # 1. Read attachment from Odoo (datas = base64 string)
        records = conn.execute_kw(
            "ir.attachment", "read", [[attachment_id]],
            {"fields": ["name", "datas", "mimetype", "file_size"]},
        )
        if not records:
            return {"error": f"Attachment {attachment_id} not found"}
        att = records[0]
        file_bytes = _b64.b64decode(att.get("datas") or "")
        mimetype = att.get("mimetype") or "application/pdf"
        if not file_bytes:
            return {"error": f"Attachment {attachment_id} has no data"}

        # 2. Call vision extractor (no side effects other than HTTP)
        result = ai_vision_service.extract_invoice(
            file_bytes=file_bytes,
            mimetype=mimetype,
            api_key=api_key,
            base_url=base_url,
            tenant_tier=tenant_tier,
            model_override=model_override,
        )

        # 3. Write-back to Odoo (only on success and if requested)
        writeback_info: dict = {"attempted": False}
        if result.state == "success" and write_back and move_id:
            writeback_info = _ai_write_back_to_move(
                conn, move_id, result.extracted_data or {}, attachment_id,
            )

        # 4. Log usage (always — success, cached, or error)
        log_id = ai_usage_log.log_extraction(
            tenant_code=tenant_code,
            odoo_url=conn.url,
            odoo_db=conn.db,
            move_id=move_id or None,
            attachment_id=attachment_id,
            source=source,
            source_message_id=source_msg_id if source == "gmail" else None,
            extra={
                "attachment_name": att.get("name"),
                "attachment_size": att.get("file_size"),
                "mimetype": mimetype,
                "writeback": writeback_info,
            },
            **result.to_log_kwargs(),
        )

        return {
            "ok": result.state in ("success", "cached"),
            "state": result.state,
            "model": result.model,
            "pages": result.pages,
            "tokens": {
                "input": result.input_tokens,
                "output": result.output_tokens,
                "cache_read": result.cache_read_tokens,
                "cache_creation": result.cache_creation_tokens,
            },
            "cost": {
                "usd_millicents": result.cost_usd_millicents,
                "eur_millicents": result.cost_eur_millicents,
                "eur_display": f"€{result.cost_eur_millicents / 100_000:.4f}",
            },
            "duration_ms": result.duration_ms,
            "extracted_data": result.extracted_data,
            "writeback": writeback_info,
            "log_id": log_id,
            "error": result.error_message,
        }

    elif name == "ai_usage_log_query":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        rows = ai_usage_log.query(
            tenant_code=tenant_code,
            state=args.get("state") or None,
            source=args.get("source") or None,
            date_from=args.get("date_from") or None,
            date_to=args.get("date_to") or None,
            billed_only=bool(args.get("billed_only", False)),
            limit=int(args.get("limit", 100)),
            offset=int(args.get("offset", 0)),
        )
        return {"tenant_code": tenant_code, "count": len(rows), "rows": rows}

    elif name == "ai_usage_log_stats":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        return ai_usage_log.stats(tenant_code, args.get("period", "month"))

    elif name == "ai_usage_log_export":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        csv_data = ai_usage_log.export_csv(
            tenant_code=tenant_code,
            date_from=args.get("date_from") or None,
            date_to=args.get("date_to") or None,
        )
        return {
            "tenant_code": tenant_code,
            "rows": csv_data.count("\n") - 1 if csv_data else 0,
            "csv": csv_data,
        }

    # ── AI Invoice Pipeline Engine ────────────────────
    elif name == "ai_invoice_stack_inspect":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        stack = ai_invoice_engine.inspect_stack(
            conn=conn,
            move_id=int(args["move_id"]),
            tenant_code=tenant_code,
        )
        return stack.to_dict()

    elif name == "ai_invoice_scan_pending":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        pending = ai_invoice_engine.scan_pending(
            conn=conn,
            tenant_code=tenant_code,
            limit=int(args.get("limit", 50)),
            requested_only=bool(args.get("requested_only", False)),
        )
        return {
            "tenant_code": tenant_code,
            "count": len(pending),
            "requested_only": bool(args.get("requested_only", False)),
            "pending": pending,
        }

    elif name == "ai_invoice_pipeline_summary":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        return ai_invoice_engine.pipeline_summary(
            conn=conn, tenant_code=tenant_code,
        )

    elif name == "ai_usage_budget_status":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        limit_mc = ai_invoice_engine._read_company_budget_eur_mc(conn)
        spent_mc = ai_usage_log.monthly_cost_eur_mc(tenant_code)
        enforced = limit_mc > 0
        remaining_mc = max(0, limit_mc - spent_mc) if enforced else None
        pct = (spent_mc / limit_mc * 100) if enforced and limit_mc > 0 else None
        return {
            "tenant_code": tenant_code,
            "enforced": enforced,
            "spent_eur_mc": spent_mc,
            "spent_eur": round(spent_mc / 100_000, 4),
            "limit_eur_mc": limit_mc,
            "limit_eur": round(limit_mc / 100_000, 2) if enforced else 0,
            "remaining_eur_mc": remaining_mc,
            "remaining_eur": (
                round(remaining_mc / 100_000, 4) if enforced else None
            ),
            "percent_used": round(pct, 2) if pct is not None else None,
            "exceeded": enforced and spent_mc >= limit_mc,
        }

    elif name == "ai_invoice_pipeline_run":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        tenant_tier = args.get("tenant_tier", "business")
        api_key, base_url = _ai_tenant_credentials(tenant_code)
        if not api_key:
            return {"error": (
                "No Anthropic API key configured. Set ANTHROPIC_API_KEY "
                "or ANTHROPIC_API_KEY_<TENANT> env var."
            )}
        ctx = ai_invoice_engine.PipelineContext(
            odoo_conn=conn,
            tenant_code=tenant_code,
            tenant_tier=tenant_tier,
            api_key=api_key,
            base_url=base_url,
            move_id=int(args["move_id"]),
            attachment_id=(int(args.get("attachment_id") or 0) or None),
            source=args.get("source", "upload"),
            source_message_id=args.get("source_message_id") or None,
        )
        run = ai_invoice_engine.run_pipeline(ctx)
        # Strip non-JSON-serializable vision_result before returning
        final = dict(run.final_data)
        vr = final.pop("vision_result", None)
        if vr:
            final["vision_summary"] = {
                "state": vr.state, "model": vr.model,
                "pages": vr.pages, "duration_ms": vr.duration_ms,
                "cost_eur_millicents": vr.cost_eur_millicents,
            }
        out = run.to_dict()
        out["final_data"] = final
        return out

    elif name == "ai_invoice_pipeline_steps":
        steps = ai_invoice_engine.registry.all()
        return {
            "count": len(steps),
            "steps": [
                {
                    "name": s.name,
                    "sequence": s.sequence,
                    "description": s.description,
                    "on_error": s.on_error,
                    "has_applies_when": s.applies_when is not None,
                }
                for s in steps
            ],
        }

    elif name == "ai_invoice_plugins_reload":
        plugins_dir = args.get("plugins_dir") or os.environ.get(
            "AI_INVOICE_PLUGINS_DIR", "/data/plugins/ai_invoice"
        )
        loaded = ai_invoice_engine.load_plugins(plugins_dir)
        return {
            "plugins_dir": plugins_dir,
            "loaded": loaded,
            "total_steps_registered": len(ai_invoice_engine.registry.names()),
        }

    # ── Odoo-driven pipeline executor ──────────────────
    elif name == "ai_pipeline_run":
        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        api_key, base_url = _ai_tenant_credentials(tenant_code)
        pipeline_run = ai_invoice_engine.run_odoo_pipeline(
            conn=conn,
            pipeline=args["pipeline"],
            source_model=args["source_model"],
            source_id=int(args["source_id"]),
            tenant_code=tenant_code,
            tenant_tier=args.get("tenant_tier", "business"),
            api_key=api_key,
            base_url=base_url,
            extra_ctx=args.get("extra_ctx") or {},
            update_step_stats=bool(args.get("update_step_stats", True)),
        )
        return pipeline_run.to_dict()

    elif name == "ai_pipeline_steps_list":
        domain = [["pipeline", "=", args.get("pipeline", "tokenize")]]
        if not args.get("include_inactive"):
            domain.append(["active", "=", True])
        rows = conn.execute_kw(
            "ai.pipeline.step", "search_read", [domain],
            {"fields": [
                "id", "name", "pipeline", "sequence",
                "model", "method", "skill_id", "trigger_domain",
                "on_error", "active", "module",
                "last_run_state", "last_run_message", "last_run_date",
            ], "order": "sequence, id"},
        )
        return {
            "pipeline": args.get("pipeline", "tokenize"),
            "count": len(rows),
            "steps": rows,
        }

    elif name == "ai_pipeline_step_execute":
        step_name = args["step_name"]
        # Fetch the step record from Odoo
        steps = conn.execute_kw(
            "ai.pipeline.step", "search_read",
            [[["name", "=", step_name]]],
            {"fields": ["id", "name", "model", "method", "on_error"], "limit": 1},
        )
        if not steps:
            return {"error": f"ai.pipeline.step '{step_name}' not found in Odoo"}
        step = steps[0]
        # Build standard pipeline ctx
        ctx = {
            "source_model": args["source_model"],
            "source_res_id": int(args["source_id"]),
            "composite_fields": dict(args.get("composite_fields") or {}),
            "matched_skill_ids": [],
            "matched_skill_scores": {},
            "result": {},
            "abort": False,
        }
        ctx.update(args.get("extra_ctx") or {})
        # Call env[model].method(ctx) via XML-RPC execute_kw
        try:
            updated_ctx = conn.execute_kw(
                step["model"], step["method"], [ctx], {}
            )
        except Exception as exc:
            err = str(exc)
            if step.get("on_error") == "abort":
                return {"error": err, "step": step_name}
            return {
                "step": step_name,
                "model": step["model"],
                "method": step["method"],
                "error": err,
                "ctx_sent": ctx,
            }
        return {
            "step": step_name,
            "model": step["model"],
            "method": step["method"],
            "ctx": updated_ctx,
        }

    # ── Claude Terminal — onboarding ZIP config ──
    elif name == "mcp_terminal_get_config":
        import base64 as _b64
        import io as _io
        import json as _json
        import os as _os
        import secrets as _secrets
        import string as _string

        try:
            import pyzipper as _pyzipper
        except ImportError:
            return {"error": (
                "pyzipper not installed in MCP server image. "
                "Add `pyzipper>=0.3.6` to requirements.txt and rebuild."
            )}

        tenant_code = _ai_tenant_code(conn, args.get("tenant_code"))
        include_anthropic = bool(args.get("include_anthropic", False))
        slug = tenant_code.upper().replace("-", "_").replace(".", "_")

        # Resolve tenant_slug for Cloudflare DNS pattern (mcp-<slug>.mcpworks.net).
        # The container's own MCP_OAUTH_CLIENT_ID typically encodes the EIK suffix
        # (e.g. "odoo-rpc-mcp-207327615"); we strip the prefix to get a clean slug.
        oauth_client_id = _os.environ.get("MCP_OAUTH_CLIENT_ID", "")
        dns_slug = tenant_code
        if oauth_client_id.startswith("odoo-rpc-mcp-"):
            dns_slug = oauth_client_id[len("odoo-rpc-mcp-"):]

        # Helper — distinguish "env var unset" (None) from "explicitly empty"
        # ("") so an explicit `CLAUDE_TERMINAL_URL=` in the compose file is
        # honored as "no terminal" rather than silently auto-derived.
        def _env_chain(*names, default=""):
            for n in names:
                if n in _os.environ:
                    return _os.environ[n]
            return default

        # Build config payload — read from REAL deployment env names first
        # (MCP_SECRET_TOKEN, MCP_ADMIN_TOKEN, MCP_OAUTH_CLIENT_ID), with
        # legacy per-tenant overrides as escape hatches and Cloudflare DNS
        # pattern as auto-derived default.
        cfg = {
            "company": {
                "claude_mcp_url": _env_chain(
                    f"MCP_PUBLIC_URL_{slug}",
                    "MCP_PUBLIC_URL",
                    default=(f"https://mcp-{dns_slug}.mcpworks.net" if dns_slug else "https://mcp.odoo-shell.space"),
                ),
                "claude_mcp_token": _env_chain(
                    f"MCP_CLIENT_TOKEN_{slug}", "MCP_SECRET_TOKEN", "MCP_CLIENT_TOKEN",
                ),
                "claude_mcp_client_id": (oauth_client_id or tenant_code),
                "claude_mcp_api_key": _env_chain(
                    f"MCP_API_KEY_{slug}", "MCP_ADMIN_TOKEN", "MCP_API_KEY",
                ),
                "claude_qdrant_url": _env_chain(
                    f"QDRANT_URL_{slug}", "QDRANT_URL",
                ),
                "claude_qdrant_api_key": _env_chain(
                    f"QDRANT_API_KEY_{slug}", "QDRANT_API_KEY",
                ),
                "claude_qdrant_collection_prefix": tenant_code,
                "claude_ollama_url": _env_chain(
                    f"OLLAMA_URL_{slug}", "OLLAMA_URL",
                ),
                "claude_ollama_model": _env_chain(
                    f"OLLAMA_MODEL_{slug}", "OLLAMA_MODEL", default="llama3.2:latest",
                ),
                "claude_embedding_provider": _env_chain(
                    f"EMBEDDING_PROVIDER_{slug}", "EMBEDDING_PROVIDER", default="ollama",
                ),
                "claude_embedding_api_key": _env_chain(
                    f"EMBEDDING_API_KEY_{slug}", "EMBEDDING_API_KEY",
                ),
                "claude_terminal_url": _env_chain(
                    f"CLAUDE_TERMINAL_URL_{slug}", "CLAUDE_TERMINAL_URL",
                    default=(f"https://terminal-{dns_slug}.mcpworks.net" if dns_slug else ""),
                ),
            },
            "users": {},
        }
        if include_anthropic:
            api_key, _base = _ai_tenant_credentials(tenant_code)
            if api_key:
                cfg["users"]["claude_api_key"] = api_key

        # Generate temp password — 20 chars, alphanum, cryptographically random
        alphabet = _string.ascii_letters + _string.digits
        temp_password = "".join(_secrets.choice(alphabet) for _ in range(20))

        # Build AES-256-encrypted zip in memory via pyzipper. The wizard side
        # (l10n_bg_claude_terminal) also uses pyzipper to read it back —
        # stdlib zipfile cannot decrypt AES (only legacy ZipCrypto).
        buf = _io.BytesIO()
        with _pyzipper.AESZipFile(
            buf,
            "w",
            compression=_pyzipper.ZIP_DEFLATED,
            encryption=_pyzipper.WZ_AES,
        ) as zf:
            zf.setpassword(temp_password.encode("utf-8"))
            zf.writestr("config.json", _json.dumps(cfg, indent=2, ensure_ascii=False))
        zip_bytes = buf.getvalue()

        return {
            "tenant_code": tenant_code,
            "zip_filename": f"claude_terminal_config_{tenant_code}.zip",
            "zip_base64": _b64.b64encode(zip_bytes).decode("ascii"),
            "zip_size_bytes": len(zip_bytes),
            "temp_password": temp_password,
            "instructions": (
                f"⚠ ВАЖНО: Временна парола: '{temp_password}' — запазете я СЕГА, "
                f"няма да бъде показана отново.\n"
                f"1. Запазете zip_base64 като файл с име {tenant_code}_config.zip\n"
                f"2. В Odoo: Settings → Technical → Настройка с ZIP конфигурация\n"
                f"3. Качете zip-а и въведете паролата по-горе."
            ),
        }

    # ── Google Services (per-principal manager via _google()) ──
    elif name == "google_auth":
        if google_registry is None:
            return {"error": "Google service not initialized"}
        return _google().authenticate(args.get("credentials_file", ""))

    elif name == "google_auth_status":
        if google_registry is None:
            return {"status": "not_initialized"}
        gm = _google()
        return {
            "status": "authenticated" if gm.is_authenticated else "not_authenticated",
            "email": gm._get_email() if gm.is_authenticated else None,
        }

    elif name == "google_gmail_search":
        return _google().gmail_search(
            query=args["query"],
            max_results=args.get("max_results", 10),
            label_ids=args.get("label_ids"),
        )

    elif name == "google_gmail_read":
        return _google().gmail_read(args["message_id"])

    elif name == "google_gmail_send":
        return _google().gmail_send(
            to=args["to"],
            subject=args["subject"],
            body=args["body"],
            cc=args.get("cc", ""),
            bcc=args.get("bcc", ""),
            html=args.get("html", False),
            reply_to_message_id=args.get("reply_to_message_id", ""),
        )

    elif name == "google_gmail_labels":
        return _google().gmail_labels()

    elif name == "google_calendar_list":
        return _google().calendar_list()

    elif name == "google_calendar_events":
        return _google().calendar_events(
            calendar_id=args.get("calendar_id", "primary"),
            time_min=args.get("time_min", ""),
            time_max=args.get("time_max", ""),
            max_results=args.get("max_results", 10),
            query=args.get("query", ""),
        )

    elif name == "google_calendar_create_event":
        return _google().calendar_create_event(
            summary=args["summary"],
            start=args["start"],
            end=args["end"],
            calendar_id=args.get("calendar_id", "primary"),
            description=args.get("description", ""),
            location=args.get("location", ""),
            attendees=args.get("attendees"),
            timezone_str=args.get("timezone", "Europe/Sofia"),
        )

    elif name == "google_calendar_update_event":
        event_id = args.pop("event_id")
        calendar_id = args.pop("calendar_id", "primary")
        return _google().calendar_update_event(
            event_id=event_id, calendar_id=calendar_id, **args,
        )

    elif name == "google_calendar_delete_event":
        return _google().calendar_delete_event(
            event_id=args["event_id"],
            calendar_id=args.get("calendar_id", "primary"),
        )

    # ── Telegram (per principal:phone client via _tg()) ──
    elif name == "telegram_configure":
        if telegram_registry is None:
            return {"error": "Telegram service not initialized"}
        # Write api credentials straight to the principal's config file —
        # no Telethon client is needed (and no phone is bound yet).
        principal = _require_principal()
        base = _user_dir(principal, create=True)
        cfg_path = os.path.join(base, "telegram_config.json")
        try:
            api_id = int(args["api_id"])
        except (TypeError, ValueError):
            return {"error": "api_id must be an integer"}
        # Publisher isolation, part 3: a Telethon auth key is bound to the
        # api_id. Rewriting it under a running publisher invalidates that key
        # INSTANTLY — no login, no code, no warning — and the symptom then looks
        # like "Telethon is broken, restart the server" (which never helps).
        if principal in _eager_tg_phones and not args.get("force"):
            _cur = 0
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    _cur = int(json.load(f).get("api_id") or 0)
            except Exception:  # noqa: BLE001 - missing/corrupt config
                _cur = 0
            if _cur and _cur != api_id:
                logger.warning("telegram_configure BLOCKED for publisher "
                               "principal %r: api_id %s -> %s",
                               principal, _cur, api_id)
                return {
                    "status": "managed",
                    "message": (
                        "This principal runs a server-side Telegram publisher. "
                        "Changing api_id would revoke its auth key instantly. "
                        "(Operator only: force=True after stopping the "
                        "publisher.)"),
                    "principal": principal,
                }
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"api_id": api_id, "api_hash": args["api_hash"]}, f, indent=2)
        return {"status": "configured", "principal": principal}

    elif name == "telegram_auth":
        if telegram_registry is None:
            return {"error": "Telegram service not initialized"}
        # Bind this MCP session to the Telegram account (phone) FIRST — the
        # session store row is the single source of truth for the binding.
        phone = (args.get("phone") or "").strip()
        if not phone:
            return {"error": "phone is required (e.g. telegram_auth(phone='+359...'))."}
        sc = _sctx()
        _principal = _require_principal()
        # Publisher isolation, part 1 — CROSS-PRINCIPAL. The phone belongs to
        # somebody else's eager publisher: a second login on that account makes
        # Telegram revoke one of the two auth keys. No force escape here — a
        # tenant principal has no legitimate reason to log in another
        # principal's Telegram account (and doing so is also a tenancy breach:
        # the session file would land in the caller's user dir).
        _owner = _eager_phone_owner(phone)
        if _owner and _owner != _principal:
            logger.warning("telegram_auth BLOCKED: principal %r tried to "
                           "(re-)auth phone owned by publisher %r",
                           _principal, _owner)
            return {
                "status": "forbidden",
                "message": (
                    "This phone is a server-side publisher of another "
                    "principal. Logging it in from here would revoke that "
                    "publisher's auth key. Use your own phone, or ask the "
                    "operator to relay through the publisher."),
                "principal": _principal,
            }
        # Publisher isolation, part 2 — OWN PRINCIPAL: a principal running an
        # eager-init publisher is managed server-side. Re-auth from ANY session
        # re-logs-in the account and revokes the publisher's auth key
        # (AUTH_KEY_UNREGISTERED) — the repeated outage cause. Block it
        # (escape hatch: force=True, operator).
        if _principal in _eager_tg_phones and not args.get("force"):
            return {
                "status": "managed",
                "message": (
                    "This principal's Telegram is managed by the server-side "
                    "eager publisher — re-auth is BLOCKED to protect the "
                    "persistent listener. Your session auto-adopts the "
                    "publisher's authorized client: use telegram_send_message / "
                    "telegram_get_messages directly. (Operator only: force=True "
                    "after stopping the publisher.)"),
                "principal": _principal,
            }
        session_store_inst.set_state(sc.session_key, "telegram", "phone",
                                     {"phone": phone})
        code = args.get("code", "")
        if code:
            return _tg().auth_verify(
                phone=phone, code=code,
                password=args.get("password", ""),
            )
        return _tg().auth_send_code(phone)

    elif name == "telegram_auth_status":
        if telegram_registry is None:
            return {"status": "not_initialized"}
        return _tg().auth_status()

    elif name == "telegram_get_dialogs":
        return _tg().get_dialogs(limit=args.get("limit", 20))

    elif name == "telegram_search_contacts":
        return _tg().search_contacts(args["query"])

    elif name == "telegram_get_messages":
        chat = args["chat"]
        if chat.lstrip("-").isdigit():
            chat = int(chat)
        return _tg().get_messages(
            chat=chat, limit=args.get("limit", 10),
            search=args.get("search", ""),
        )

    elif name == "telegram_send_message":
        chat = args["chat"]
        if chat.lstrip("-").isdigit():
            chat = int(chat)
        return _tg().send_message(
            chat=chat, message=args["message"],
            reply_to=args.get("reply_to", 0),
        )

    elif name == "telegram_create_group":
        import telegram_group as _tgg
        # telegram_* минават без Odoo връзка; тя трябва само при заявка от Odoo
        group_conn = _conn(args) if args.get("request_id") else None
        return _tgg.run(_tg(), group_conn, args)

    elif name == "telegram_send_file":
        chat = args["chat"]
        if chat.lstrip("-").isdigit():
            chat = int(chat)
        # Confine the readable file to the download root — never send arbitrary host files.
        path = _safe_save_path(args["path"])
        if not os.path.isfile(path):
            return {"error": "file_not_found", "path": path,
                    "hint": "Place the file under MCP_DOWNLOAD_ROOT first."}
        return _tg().send_file(
            chat=chat, file_path=path,
            caption=args.get("caption", ""),
            reply_to=args.get("reply_to", 0),
        )

    elif name == "telegram_download_media":
        chat = args["chat"]
        if chat.lstrip("-").isdigit():
            chat = int(chat)
        # Confine the write to the download root (TOCTOU-safe helper).
        dest = _safe_save_path(args["filename"])
        return _tg().download_media(
            chat=chat, message_id=int(args["message_id"]), dest_path=dest,
        )

    elif name == "telegram_sub_add":
        import telegram_subscriptions as _tsub
        return _tsub.add_sub(
            _tg_subs_file(args.get("principal")), args["chat_id"],
            title=args.get("title", ""), note=args.get("note", ""),
            mode=args.get("mode", "auto"))

    elif name == "telegram_sub_list":
        import telegram_subscriptions as _tsub
        path = _tg_subs_file(args.get("principal"))
        return {
            "principal": args.get("principal") or _require_principal(),
            "allow_all": _tsub.allowed_chats(path) is None,
            "subscriptions": _tsub.list_subs(path),
        }

    elif name == "telegram_sub_remove":
        import telegram_subscriptions as _tsub
        return _tsub.remove_sub(_tg_subs_file(args.get("principal")), args["chat_id"])

    # ── Telegram Agent ──
    elif name == "telegram_agent_enroll":
        return telegram_agent.enroll(args["chat_id"], args.get("mode", "notify"), args.get("scenario"))
    elif name == "telegram_agent_unenroll":
        return telegram_agent.unenroll(args["chat_id"])
    elif name == "telegram_agent_list":
        return telegram_agent.list_enrolled()
    elif name == "telegram_agent_get_scenario":
        return telegram_agent.get_scenario(args["chat_id"])
    elif name == "telegram_agent_set_scenario":
        return telegram_agent.set_scenario(args["chat_id"], args["scenario"])
    elif name == "telegram_agent_route":
        return telegram_agent.route(args["chat_id"], args.get("text", ""))
    elif name == "telegram_agent_product_lookup":
        return telegram_agent.product_lookup(_conn(args), args["chat_id"], args["query"], args.get("limit", 20))
    elif name == "telegram_agent_create_quote":
        return telegram_agent.create_quote(_conn(args), args["chat_id"], args["lines"],
                                           args.get("partner_id") or None)

    return {"error": f"Unknown tool: {name}"}


# ─── Starlette ASGI app ──────────────────────────────────────
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, Mount
import uvicorn


async def health_endpoint(request):
    m = _mgr()
    return JSONResponse({
        "status": "ok",
        "service": "odoo-rpc-mcp",
        "connections": len(m.connections) if m else 0,
        "aliases": list(m.connections.keys()) if m else [],
        "timestamp": datetime.now().isoformat(),
    })


def create_app():
    global manager, google_registry, telegram_registry, session_mgr
    global session_store_inst, session_runtime

    manager = ConnectionManager(CONNECTIONS_FILE)
    logger.info(f"Loaded {len(manager.connections)} connection(s): {list(manager.connections.keys())}")

    # ── Strict session model (v2.30.0): SQLite session store ──
    session_store_inst = _ss.SessionStore(
        _ss.DEFAULT_DB_PATH, ttl_seconds=_ss.DEFAULT_TTL,
        retention_days=_ss.DEFAULT_RETENTION_DAYS,
    )
    session_runtime = _ss.SessionRuntime()
    # Server restart orphans every transport-level session (the SDK keeps them
    # in memory) — mark all previously-active rows so the reaper can purge them
    # and clients get MCP_SESSION_ORPHANED instead of silent state reuse.
    _orphaned = session_store_inst.mark_all_active_orphaned("server_restart")
    if _orphaned:
        logger.info(f"[SESSION] restart: orphaned {len(_orphaned)} stale session(s)")
    _purged = session_store_inst.cleanup()
    if _purged.get("purged"):
        logger.info(f"[SESSION] startup purge: {len(_purged['purged'])} old row(s)")
    logger.info(f"[SESSION] strict session store ready at {_ss.DEFAULT_DB_PATH} "
                f"(ttl={_ss.DEFAULT_TTL}s, retention={_ss.DEFAULT_RETENTION_DAYS}d)")

    session_mgr = SessionManager(SESSIONS_DB)
    stale = session_mgr.cleanup_stale()
    if stale:
        logger.info(f"Cleaned up {stale} stale session(s)")
    logger.info(f"Session manager ready at {SESSIONS_DB}")

    # Per-principal Google managers (lazy; token under users/<principal>/).
    google_registry = GoogleRegistry()
    logger.info("Google: per-principal registry ready (managers created lazily)")

    # Per-principal Telegram clients (lazy, created on first use per user).
    telegram_registry = TelegramRegistry()
    logger.info("Telegram: per-principal registry ready (clients created lazily)")

    # --- AI Invoice Pipeline plugin discovery ---
    _plugins_dir = os.environ.get(
        "AI_INVOICE_PLUGINS_DIR", "/data/plugins/ai_invoice"
    )
    _loaded = ai_invoice_engine.load_plugins(_plugins_dir)
    logger.info(
        f"AI Invoice pipeline: {len(ai_invoice_engine.registry.names())} steps "
        f"registered ({len(_loaded)} plugin(s) from {_plugins_dir})"
    )

    # --- SSE transport (legacy, /sse + /messages/) ---
    sse_transport = SseServerTransport("/messages/")

    async def handle_sse(scope, receive, send):
        async with sse_transport.connect_sse(scope, receive, send) as streams:
            from mcp.server.lowlevel import NotificationOptions
            await mcp_server.run(
                streams[0], streams[1],
                mcp_server.create_initialization_options(
                    NotificationOptions(tools_changed=True)
                ),
            )

    async def handle_messages(scope, receive, send):
        await sse_transport.handle_post_message(scope, receive, send)

    # --- Streamable HTTP transport (recommended, /mcp) ---
    session_manager = StreamableHTTPSessionManager(app=mcp_server)

    # Raw ASGI app — no Starlette routing (avoids 307 redirects)
    secret_token = os.environ.get("MCP_SECRET_TOKEN", "")
    require_auth = os.environ.get("MCP_REQUIRE_AUTH", "1") == "1"
    oauth_client_id = os.environ.get("MCP_OAUTH_CLIENT_ID", "mcp-client")
    oauth_client_secret = os.environ.get("MCP_OAUTH_CLIENT_SECRET", secret_token)
    if require_auth and not secret_token:
        logger.warning(
            "MCP_REQUIRE_AUTH=1 but MCP_SECRET_TOKEN is empty — every /mcp request "
            "will be rejected. Set MCP_SECRET_TOKEN or MCP_REQUIRE_AUTH=0 (NOT for prod)."
        )
    # T3-6: alert when MCP_OAUTH_CLIENT_SECRET silently inherits the
    # bearer secret. The OAuth `client_credentials` grant then issues
    # the same token back as the access_token — auth is a no-op for
    # any client knowing MCP_SECRET_TOKEN. Operators should set a
    # distinct secret for actual OAuth client isolation.
    if secret_token and oauth_client_secret == secret_token:
        logger.warning(
            "[OAuth] MCP_OAUTH_CLIENT_SECRET defaults to MCP_SECRET_TOKEN — "
            "client_credentials grant provides no isolation. Set a distinct "
            "secret via MCP_OAUTH_CLIENT_SECRET for production."
        )

    # ── OAuth ephemeral issuance (security fix) ──
    # SECURITY: never hand out MCP_SECRET_TOKEN through the public OAuth flow.
    # Dynamic client registration mints a per-client random secret; the token
    # and authorize endpoints mint short-lived random artifacts kept in memory.
    # _check_auth accepts the long-lived secret_token (admin/legacy) OR a live
    # issued access token. Restart invalidates issued tokens → clients re-auth
    # (MCP/claude.ai connectors do this automatically).
    import secrets as _secrets
    _oauth_clients: dict[str, dict] = {}   # client_id -> {"secret":..., "ts":...}
    _oauth_codes: dict[str, float] = {}    # auth code -> expiry (monotonic)
    _oauth_tokens: dict[str, float] = {}   # access token -> expiry (monotonic)
    _oauth_lock = _auth_threading.Lock()
    _OAUTH_CODE_TTL = 300        # 5 min
    _OAUTH_TOKEN_TTL = 86400     # 24h

    def _oauth_mint(store: dict, ttl: int) -> str:
        import time as _t
        tok = _secrets.token_urlsafe(32)
        with _oauth_lock:
            now = _t.monotonic()
            # opportunistic cleanup of expired entries
            for k in [k for k, exp in store.items() if exp < now]:
                store.pop(k, None)
            store[tok] = now + ttl
        return tok

    def _oauth_consume(store: dict, tok: str) -> bool:
        import time as _t
        if not tok:
            return False
        with _oauth_lock:
            exp = store.pop(tok, None)
        return bool(exp) and exp >= _t.monotonic()

    def _oauth_token_valid(tok: str) -> bool:
        import time as _t
        if not tok:
            return False
        with _oauth_lock:
            exp = _oauth_tokens.get(tok)
        return bool(exp) and exp >= _t.monotonic()
    ollama_upstream = os.environ.get("OLLAMA_UPSTREAM", "http://ollama:11434").rstrip("/")
    ollama_api_key = os.environ.get("OLLAMA_API_KEY", "").strip()
    protected_paths = {"/mcp", "/sse", "/messages", "/api/session/register",
                       "/api/session/list", "/api/session/update",
                       "/api/session/delete", "/api/connect",
                       "/api/identify",
                       "/api/user/connections",
                       "/api/config/ai_keys"}
    public_paths = {"/health", "/.well-known/oauth-authorization-server",
                    "/oauth/token", "/oauth/register"}

    def _check_auth(headers):
        """Backward-compat: True if request has valid legacy MCP credentials.

        Used for paths where unified-auth is not yet enforced (Ollama
        passthrough fallback, OAuth flow). New-style Odoo-key auth is
        handled by `_check_auth_and_resolve` below.
        """
        if not secret_token:
            return True
        api_token = headers.get(b"x-api-token", b"").decode()
        if api_token and hmac.compare_digest(api_token, secret_token):
            return True
        auth = headers.get(b"authorization", b"").decode()
        if auth.startswith("Bearer "):
            bearer = auth[7:]
            # Long-lived admin/legacy secret OR a live OAuth-issued token.
            if hmac.compare_digest(bearer, secret_token) or _oauth_token_valid(bearer):
                return True
        return False

    def _check_auth_and_resolve(headers):
        """HTTP-level auth gate (401 boundary only).

        Strategy:
          1. If headers carry the unified-auth schema (X-Odoo-Url + Bearer
             + X-Odoo-Db + X-Odoo-Login), validate XMLRPC and resolve to a
             registered MCP user. Failure → reject (no legacy fallback —
             the caller chose this schema explicitly).
          2. Otherwise, fall back to legacy `_check_auth`.

        Identity binding to the MCP session happens in the call_tool gate
        (resolve_session_context) — NOT here. No ContextVar side effects.

        Returns (ok: bool, caller: dict | None).
        """
        if headers.get(b"x-odoo-url"):
            caller = get_caller_odoo_user(headers)
            if caller:
                return True, caller
            return False, None
        return _check_auth(headers), None

    # ── Admin UI (optional, hidden portal) ─────────────────────
    try:
        import admin_ui
        _admin_app = admin_ui.get_asgi_app()
        if _admin_app:
            logger.info(f"Admin UI mounted at {admin_ui.ADMIN_PATH_PREFIX}")
    except ImportError as e:
        _admin_app = None
        logger.warning(f"admin_ui not available: {e}")
    except Exception as e:
        _admin_app = None
        logger.error(f"admin_ui init failed: {e}")

    # ── v3 self-service provisioning HTTP endpoint ─────────────
    try:
        from starlette.applications import Starlette
        _provisioning_app = Starlette(routes=provisioning_api.get_routes())
        logger.info("v3 provisioning API mounted at /provision + /destroy")
    except Exception as e:
        _provisioning_app = None
        logger.warning(f"provisioning API init failed: {e}")

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            async with session_manager.run():
                # Handle lifespan events
                while True:
                    message = await receive()
                    if message["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif message["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return

        path = scope.get("path", "")

        # ── Pre-authenticated session link ( /l/<token>[/suffix] ) ──
        # Resolve a stored link → inject the bound principal's unified-auth
        # headers and rewrite the path, so headless callers (e.g. scheduled
        # Cowork sessions) that cannot set custom headers still authenticate as
        # the bound principal. The remaining dispatch (auth check + /mcp handler)
        # then runs exactly as for a normal unified-auth request. An invalid or
        # expired token yields an opaque 404. The raw token is never logged.
        if scope["type"] == "http" and (path == "/l" or path.startswith("/l/")):
            _l_ok = False
            _l_parts = path.split("/", 3)
            _l_tok = _l_parts[2] if len(_l_parts) > 2 else ""
            _l_suf = ("/" + _l_parts[3]) if (len(_l_parts) > 3 and _l_parts[3]) else "/mcp"
            if _l_suf != "/mcp" and _l_suf != "/sse" and not _l_suf.startswith("/messages"):
                _l_suf = "/mcp"
            if len(_l_tok) >= 16:
                _l_bind = _session_link_resolve(_l_tok)
                if _l_bind:
                    _l_conns = _load_user_connections(_l_bind["principal"])
                    _l_c = (_l_conns or {}).get(_l_bind["connection"])
                    if _l_c and all(_l_c.get(_k) for _k in ("url", "db", "user", "api_key")):
                        _l_hdrs = [(k, v) for (k, v) in scope.get("headers", [])
                                   if k.lower() not in (b"authorization", b"x-odoo-url",
                                                        b"x-odoo-db", b"x-odoo-login")]
                        _l_hdrs.append((b"authorization",
                                        ("Bearer " + _l_c["api_key"]).encode()))
                        _l_hdrs.append((b"x-odoo-url", _l_c["url"].encode()))
                        _l_hdrs.append((b"x-odoo-db", _l_c["db"].encode()))
                        _l_hdrs.append((b"x-odoo-login", _l_c["user"].encode()))
                        scope["headers"] = _l_hdrs
                        scope["path"] = _l_suf
                        if "raw_path" in scope:
                            scope["raw_path"] = _l_suf.encode()
                        path = _l_suf
                        _l_ip = (scope.get("client") or ("?", 0))[0]
                        _session_link_audit("use", _l_bind["id"], _l_bind["principal"],
                                            {"ip": _l_ip, "suffix": _l_suf})
                        _l_ok = True
            if not _l_ok:
                from starlette.responses import Response
                await Response("Not Found", status_code=404)(scope, receive, send)
                return

        # ── Admin portal dispatch (hidden) ─────────────────────
        if _admin_app and scope["type"] == "http" and admin_ui.path_matches(path):
            await _admin_app(scope, receive, send)
            return

        # ── v3 self-service provisioning ───────────────────────
        if _provisioning_app and scope["type"] == "http" and path in ("/provision", "/destroy"):
            await _provisioning_app(scope, receive, send)
            return

        # ── v3 Telegram send (variant A: Odoo replies via the publisher) ──
        # Odoo's telegram.account.send_endpoint POSTs {chat_id, text} here; we
        # relay through the eager-init publisher client (the single authorized
        # Telethon client) so no second client/login is needed. Guarded by a
        # shared secret (TELEGRAM_SEND_SECRET); fail-closed if unset.
        if scope["type"] == "http" and path == "/telegram/send":
            await _telegram_send_asgi(scope, receive, send)
            return

        # ── Клаудчо: подкана от Odoo към изпълнителя (ADR telegram-consult-bot/0009) ──
        # Само събужда цикъла — без данни; задачите се взимат от Odoo. Тайна: SUPERVISOR_WAKE_TOKEN.
        if scope["type"] == "http" and path == "/supervisor/wake":
            await supervisor_dispatch.wake_asgi(scope, receive, send)
            return

        # ── Optional auth debug (OFF by default; secrets always redacted) ──
        # SECURITY: never log Authorization / X-Odoo-* / Cookie / X-Api-Token —
        # the Bearer value IS a live Odoo api_key. Gated behind MCP_DEBUG_HEADERS=1
        # for diagnostics only; even then sensitive headers are masked.
        if (os.environ.get("MCP_DEBUG_HEADERS") == "1"
                and scope["type"] == "http"
                and path in ("/mcp", "/oauth/token", "/oauth/authorize", "/oauth/register")):
            _SENSITIVE_HEADERS = {
                "authorization", "x-api-token", "x-odoo-api-key",
                "cookie", "x-admin-rechallenge", "x-bridge-token",
                "x-odoo-url", "x-odoo-db", "x-odoo-login",
            }
            hdrs = {}
            for _k, _v in scope.get("headers", []):
                _kn = _k.decode().lower()
                _vs = _v.decode()
                if _kn in _SENSITIVE_HEADERS:
                    if len(_vs) >= 12:
                        hdrs[_kn] = f"<redacted len={len(_vs)} {_vs[:4]}…{_vs[-4:]}>"
                    else:
                        hdrs[_kn] = "<redacted>"
                else:
                    hdrs[_kn] = _vs
            logger.info(f"[AUTH-DEBUG] {scope.get('method', '?')} {path} headers: {json.dumps(hdrs, indent=2)}")

        # ── OAuth 2.0 metadata ─────────────────────────────────────
        if path == "/.well-known/oauth-authorization-server" and scope["type"] == "http":
            from starlette.responses import JSONResponse
            headers = dict(scope.get("headers", []))
            host = headers.get(b"x-forwarded-host", headers.get(b"host", b"localhost")).decode()
            # Scheme detection (ordered by trust):
            # 1) CF-Visitor (user-visible scheme from Cloudflare proxy)
            # 2) Private-IP heuristic → http (no TLS for localhost/RFC1918)
            # 3) Public FQDN → https (assume TLS at CF/LB)
            # We intentionally do NOT trust X-Forwarded-Proto, because Cloudflare
            # tunnels frequently forward origin as http:// even when the user is
            # on https — so honouring that header yields wrong OAuth metadata.
            cf_visitor = headers.get(b"cf-visitor", b"").decode()
            is_private = host.startswith(("localhost", "127.", "10.",
                                          "192.168.", "172.")) or "." not in host
            if '"scheme":"https"' in cf_visitor:
                scheme = "https"
            elif '"scheme":"http"' in cf_visitor:
                scheme = "http"
            elif is_private:
                scheme = "http"
            else:
                scheme = "https"
            base = f"{scheme}://{host}"
            response = JSONResponse({
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "response_types_supported": ["code"],
                # 3.3.6: advertise only what the server actually accepts, so
                # clients negotiate correctly instead of failing at /token.
                # 3.3.9: refresh_token is advertised so the client renews silently
                # instead of re-running the authorize flow every 24 hours.
                "grant_types_supported": (
                    ["authorization_code", "refresh_token", "client_credentials"]
                    if _oauth_client_credentials_allowed()
                    else ["authorization_code", "refresh_token"]),
                "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
                "code_challenge_methods_supported": ["S256"],
            })
            await response(scope, receive, send)
            return

        # ── OAuth token endpoint ───────────────────────────────────
        if path == "/oauth/token" and scope["type"] == "http":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.body()
                from urllib.parse import parse_qs
                params = parse_qs(body.decode())
                grant_type = params.get("grant_type", [None])[0]
                cid = params.get("client_id", [None])[0]
                csecret = params.get("client_secret", [None])[0]

                # Also check Basic auth header
                if not cid or not csecret:
                    import base64
                    auth_header = dict(scope.get("headers", [])).get(b"authorization", b"").decode()
                    if auth_header.startswith("Basic "):
                        decoded = base64.b64decode(auth_header[6:]).decode()
                        if ":" in decoded:
                            cid, csecret = decoded.split(":", 1)

                if grant_type == "client_credentials" and not _oauth_client_credentials_allowed():
                    # 3.3.6: OFF by default. Public dynamic registration + this
                    # grant = anonymous Bearer minting. Re-enable only with
                    # MCP_OAUTH_ALLOW_CLIENT_CREDENTIALS=1.
                    logger.warning(
                        "[OAuth] client_credentials refused (disabled); client_id=%s",
                        str(cid)[:64])
                    response = JSONResponse(
                        {"error": "unsupported_grant_type",
                         "error_description": "client_credentials is disabled on this server"},
                        status_code=400)
                elif grant_type == "client_credentials":
                    # Valid against the configured client OR any dynamically
                    # registered client. Mint a fresh random access token —
                    # NEVER return secret_token.
                    with _oauth_lock:
                        reg = _oauth_clients.get(cid)
                    ok_static = (cid and hmac.compare_digest(str(cid), oauth_client_id)
                                 and csecret and hmac.compare_digest(str(csecret), oauth_client_secret)
                                 and oauth_client_secret
                                 and not hmac.compare_digest(str(oauth_client_secret), str(secret_token)))
                    ok_dynamic = bool(reg) and csecret and hmac.compare_digest(str(csecret), str(reg["secret"]))
                    if ok_static or ok_dynamic:
                        response = JSONResponse({
                            "access_token": _oauth_mint(_oauth_tokens, _OAUTH_TOKEN_TTL),
                            "token_type": "Bearer",
                            "expires_in": _OAUTH_TOKEN_TTL,
                        })
                    else:
                        response = JSONResponse(
                            {"error": "invalid_client"}, status_code=401)
                elif grant_type == "authorization_code":
                    code = params.get("code", [None])[0]
                    redirect_uri = params.get("redirect_uri", [None])[0]
                    code_verifier = params.get("code_verifier", [None])[0]
                    # Code is redirect-uri-bound + single-use + PKCE-bound (3.3.6).
                    if code and _oauth_consume_code(code, redirect_uri, code_verifier):
                        response = JSONResponse({
                            "access_token": _oauth_mint(_oauth_tokens, _OAUTH_TOKEN_TTL),
                            "token_type": "Bearer",
                            "expires_in": _OAUTH_TOKEN_TTL,
                            # 3.3.9: hand out a renewal key too, otherwise the 24h
                            # access token is the whole session.
                            "refresh_token": _oauth_refresh_issue(),
                        })
                    else:
                        response = JSONResponse(
                            {"error": "invalid_grant"}, status_code=400)
                elif grant_type == "refresh_token":
                    # The refresh token IS the credential here: single-use and
                    # rotated on every exchange. The client registry is deliberately
                    # not consulted — it lives in memory and is empty exactly after a
                    # restart, which is when refresh has to work.
                    supplied = params.get("refresh_token", [None])[0]
                    if supplied and _oauth_refresh_consume(supplied):
                        response = JSONResponse({
                            "access_token": _oauth_mint(_oauth_tokens, _OAUTH_TOKEN_TTL),
                            "token_type": "Bearer",
                            "expires_in": _OAUTH_TOKEN_TTL,
                            "refresh_token": _oauth_refresh_issue(),
                        })
                    else:
                        logger.warning(
                            "[OAuth] refresh_token refused (unknown, expired or reused)")
                        response = JSONResponse(
                            {"error": "invalid_grant"}, status_code=400)
                else:
                    response = JSONResponse(
                        {"error": "unsupported_grant_type"}, status_code=400)
            except Exception as e:
                response = JSONResponse(
                    {"error": "server_error", "error_description": str(e)},
                    status_code=500)
            await response(scope, receive, send)
            return

        # ── OAuth authorize (redirect with one-shot code) ──────────
        if path == "/oauth/authorize" and scope["type"] == "http":
            from starlette.requests import Request
            from starlette.responses import RedirectResponse, JSONResponse
            request = Request(scope, receive)
            redirect_uri = request.query_params.get("redirect_uri", "")
            state = request.query_params.get("state", "")
            code_challenge = request.query_params.get("code_challenge", "")
            code_challenge_method = request.query_params.get("code_challenge_method", "S256")
            if not redirect_uri:
                response = JSONResponse({"error": "missing redirect_uri"}, status_code=400)
            elif _oauth_pkce_required() and not code_challenge:
                # 3.3.6: no PKCE, no code. Blocks the interception path for
                # clients that skip the challenge entirely.
                logger.warning("[OAuth] rejected authorize without code_challenge")
                response = JSONResponse(
                    {"error": "invalid_request",
                     "error_description": "code_challenge is required (PKCE S256)"},
                    status_code=400)
            elif code_challenge and code_challenge_method.upper() != "S256":
                logger.warning("[OAuth] rejected weak code_challenge_method: %s",
                               str(code_challenge_method)[:32])
                response = JSONResponse(
                    {"error": "invalid_request",
                     "error_description": "only S256 code_challenge_method is supported"},
                    status_code=400)
            elif not _oauth_redirect_uri_allowed(redirect_uri):
                # Open-redirect / code-leak defence (T3-1). Do NOT
                # echo the redirect_uri back in the body — log only,
                # to avoid amplifying the attack via error reflection.
                logger.warning("[OAuth] rejected redirect_uri: %s", redirect_uri[:200])
                response = JSONResponse(
                    {"error": "invalid_request",
                     "error_description": "redirect_uri not in allowlist"},
                    status_code=400,
                )
            else:
                code = _oauth_issue_code(redirect_uri, code_challenge, code_challenge_method)
                sep = "&" if "?" in redirect_uri else "?"
                target = f"{redirect_uri}{sep}code={code}"
                if state:
                    target += f"&state={state}"
                response = RedirectResponse(target)
            await response(scope, receive, send)
            return

        # ── OAuth dynamic client registration ──────────────────────
        if path == "/oauth/register" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json()
                # Dynamic client registration: mint a UNIQUE per-client id +
                # random secret. NEVER expose the global secret_token here.
                new_cid = "mcp-" + _secrets.token_urlsafe(12)
                new_secret = _secrets.token_urlsafe(32)
                import time as _t
                with _oauth_lock:
                    # cap registry size to avoid unbounded growth
                    if len(_oauth_clients) > 1000:
                        _oauth_clients.clear()
                    _oauth_clients[new_cid] = {"secret": new_secret, "ts": _t.monotonic()}
                response = JSONResponse({
                    "client_id": new_cid,
                    "client_secret": new_secret,
                    "client_name": body.get("client_name", "mcp-client"),
                    "redirect_uris": body.get("redirect_uris", []),
                    "grant_types": (
                        ["authorization_code", "refresh_token", "client_credentials"]
                        if _oauth_client_credentials_allowed()
                        else ["authorization_code", "refresh_token"]),
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                }, status_code=201)
            except Exception:
                response = JSONResponse({"error": "invalid_request"}, status_code=400)
            await response(scope, receive, send)
            return

        # ── Authentication for protected paths ─────────────────────
        # Unified-auth: try Odoo API-key validation first (sets ContextVar
        # so tool handlers can read the validated caller). Falls back to
        # legacy secret_token auth when the request does not carry the
        # X-Odoo-* schema. Runs even without secret_token configured so
        # ContextVar gets set for downstream tools.
        if scope["type"] == "http":
            check_path = path.rstrip("/")
            needs_auth = (check_path in protected_paths
                          or check_path.startswith("/messages/"))
            is_public = check_path in public_paths
            if needs_auth and not is_public:
                headers = dict(scope.get("headers", []))
                # Enforce auth when require_auth=1 (default from 2.24), or when
                # secret_token is configured, or when the caller is using the
                # unified X-Odoo-* schema. Only skip if require_auth=0 AND no
                # token is set AND no X-Odoo-* header present.
                enforce = require_auth or secret_token or headers.get(b"x-odoo-url")
                if enforce:
                    ok, _caller = _check_auth_and_resolve(headers)
                    if not ok:
                        from starlette.responses import JSONResponse
                        host = headers.get(b"host", b"localhost").decode()
                        response = JSONResponse(
                            {"error": "Unauthorized",
                             "hint": "Use 'Authorization: Bearer <odoo_api_key>' + "
                                     "X-Odoo-Url/Db/Login, or legacy X-Api-Token. "
                                     "Register key first via POST /api/user/register-connection."},
                            status_code=401,
                            headers={"WWW-Authenticate": f'Bearer resource_metadata="https://{host}/.well-known/oauth-authorization-server"'})
                        await response(scope, receive, send)
                        return

        # ── Ollama passthrough (/ollama/* → OLLAMA_UPSTREAM) ───────
        if scope["type"] == "http" and (path == "/ollama" or path.startswith("/ollama/")):
            import httpx
            headers_dict = dict(scope.get("headers", []))

            # Dedicated auth — independent from MCP_SECRET_TOKEN.
            # If OLLAMA_API_KEY is set, require it (Bearer or X-Api-Token).
            # If not set, fall back to MCP auth (_check_auth) for safety.
            def _ollama_authorized(hdrs):
                if ollama_api_key:
                    auth = hdrs.get(b"authorization", b"").decode()
                    if auth.startswith("Bearer ") and auth[7:] == ollama_api_key:
                        return True
                    api_token = hdrs.get(b"x-api-token", b"").decode()
                    if api_token and api_token == ollama_api_key:
                        return True
                    return False
                # No dedicated key → reuse MCP auth (returns True if neither set)
                return _check_auth(hdrs)

            if not _ollama_authorized(headers_dict):
                from starlette.responses import JSONResponse
                response = JSONResponse(
                    {"error": "Unauthorized",
                     "hint": "Use 'Authorization: Bearer <OLLAMA_API_KEY>' or 'X-Api-Token' header"},
                    status_code=401,
                )
                await response(scope, receive, send)
                return

            upstream_path = path[len("/ollama"):] or "/"
            query = scope.get("query_string", b"").decode()
            upstream_url = f"{ollama_upstream}{upstream_path}"
            if query:
                upstream_url += f"?{query}"

            # Read full request body (ollama endpoints are not streaming uploads)
            body = b""
            more_body = True
            while more_body:
                msg = await receive()
                if msg.get("type") == "http.disconnect":
                    return
                body += msg.get("body", b"")
                more_body = msg.get("more_body", False)

            # Strip hop-by-hop + auth/host headers
            drop_headers = {b"host", b"authorization", b"x-api-token",
                            b"connection", b"transfer-encoding",
                            b"content-length", b"upgrade"}
            fwd_headers = {
                k.decode(): v.decode()
                for k, v in scope.get("headers", [])
                if k.lower() not in drop_headers
            }

            method = scope.get("method", "GET")
            try:
                async with httpx.AsyncClient(timeout=120.0) as client:
                    upstream_resp = await client.request(
                        method, upstream_url,
                        headers=fwd_headers,
                        content=body if body else None,
                    )
                resp_headers = [
                    (k.lower().encode(), v.encode())
                    for k, v in upstream_resp.headers.items()
                    if k.lower() not in (
                        "transfer-encoding", "content-encoding",
                        "connection", "content-length",
                    )
                ]
                await send({
                    "type": "http.response.start",
                    "status": upstream_resp.status_code,
                    "headers": resp_headers,
                })
                await send({
                    "type": "http.response.body",
                    "body": upstream_resp.content,
                    "more_body": False,
                })
            except httpx.TimeoutException:
                from starlette.responses import JSONResponse
                response = JSONResponse(
                    {"error": "Upstream timeout", "upstream": ollama_upstream},
                    status_code=504,
                )
                await response(scope, receive, send)
            except Exception as e:
                logger.exception(f"Ollama passthrough error: {e}")
                from starlette.responses import JSONResponse
                response = JSONResponse(
                    {"error": f"Upstream error: {e}"},
                    status_code=502,
                )
                await response(scope, receive, send)
            return

        # ── Landing page ───────────────────────────────────────────
        if path in ("/", "") and scope["type"] == "http":
            from starlette.responses import HTMLResponse
            host = dict(scope.get("headers", [])).get(b"host", b"localhost").decode()
            cover = "https://www.bl-consulting.net/web/image/63493-d3390658/Blog%20Post%20%27Running%20Odoo%2018%20Entirely%20Through%20AI%20%E2%80%94%20A%20Live%20Claude%20Code%20%2B%20MCP%20Demo%27%20cover%20image.webp"
            html = f"""<!DOCTYPE html>
<html lang="bg">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Odoo RPC MCP Server &mdash; Terraros Commerce</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: 'Inter', sans-serif; color: #fff; min-height: 100vh;
    background-image: url('{cover}');
    background-position: right center;
    background-size: cover;
    background-repeat: no-repeat;
    background-attachment: fixed;
  }}

  /* ── Hero header ── */
  .hero {{
    position: relative; width: 100%; min-height: 420px;
    display: flex; align-items: flex-end;
  }}
  .hero-overlay {{
    position: absolute; inset: 0;
    background: linear-gradient(180deg, rgba(113,75,160,0.2) 0%, rgba(113,75,160,0.75) 100%);
  }}
  .hero-content {{
    position: relative; z-index: 1; width: 100%; max-width: 960px;
    margin: 0 auto; padding: 48px 32px;
  }}
  .hero h1 {{ font-size: 2.4em; font-weight: 700; color: #fff; margin-bottom: 8px;
              text-shadow: 0 2px 8px rgba(0,0,0,0.3); }}
  .hero p {{ color: rgba(255,255,255,0.9); font-size: 1.15em; text-shadow: 0 1px 4px rgba(0,0,0,0.3); }}
  .hero .badge {{
    display: inline-block; background: #21b6b7; color: #fff; padding: 5px 16px;
    border-radius: 20px; font-size: 0.85em; font-weight: 600; margin-top: 16px;
  }}

  /* ── Odoo-style nav bar ── */
  .navbar {{
    background: rgba(113,75,160,0.85); backdrop-filter: blur(10px);
    padding: 0 32px; display: flex; align-items: center;
    height: 46px; max-width: 100%; position: sticky; top: 0; z-index: 100;
  }}
  .navbar a {{
    color: rgba(255,255,255,0.8); text-decoration: none; font-size: 0.9em;
    font-weight: 500; padding: 12px 16px; transition: color 0.2s;
  }}
  .navbar a:hover {{ color: #fff; }}
  .navbar .brand {{ font-weight: 700; color: #fff; font-size: 1em; margin-right: auto; }}

  /* ── Content area ── */
  .content {{ max-width: 960px; margin: 0 auto; padding: 40px 32px; }}

  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 20px; margin: 24px 0; }}
  .card {{
    background: rgba(255,255,255,0.12); backdrop-filter: blur(16px);
    border-radius: 12px; padding: 24px;
    border: 1px solid rgba(255,255,255,0.15); transition: all 0.3s;
  }}
  .card:hover {{ background: rgba(255,255,255,0.18); box-shadow: 0 8px 32px rgba(0,0,0,0.2); transform: translateY(-2px); }}
  .card h3 {{ font-size: 1.05em; color: #d4b8ff; margin-bottom: 8px; }}
  .card p {{ font-size: 0.9em; color: rgba(255,255,255,0.8); line-height: 1.6; }}
  .card code {{ background: rgba(255,255,255,0.15); padding: 2px 8px; border-radius: 4px; font-size: 0.85em; color: #d4b8ff; }}

  /* ── Endpoint list ── */
  .endpoints {{ margin: 24px 0; }}
  .ep {{
    display: flex; align-items: center; gap: 12px; padding: 14px 20px;
    background: rgba(255,255,255,0.1); backdrop-filter: blur(12px);
    border: 1px solid rgba(255,255,255,0.12); border-radius: 8px; margin: 8px 0;
  }}
  .ep .method {{
    background: rgba(113,75,160,0.8); color: #fff; padding: 3px 10px; border-radius: 4px;
    font-size: 0.8em; font-weight: 600; font-family: monospace; min-width: 52px; text-align: center;
  }}
  .ep .method.get {{ background: rgba(33,182,183,0.8); }}
  .ep .path {{ font-family: monospace; font-weight: 600; color: #fff; }}
  .ep .desc {{ color: rgba(255,255,255,0.6); font-size: 0.85em; margin-left: auto; }}

  /* ── Setup box ── */
  .setup-box {{
    background: rgba(113,75,160,0.5); backdrop-filter: blur(16px);
    border: 1px solid rgba(255,255,255,0.15);
    color: #fff; padding: 32px; border-radius: 16px; margin: 32px 0;
  }}
  .setup-box h2 {{ font-size: 1.3em; margin-bottom: 16px; }}
  .setup-box ol {{ padding-left: 20px; line-height: 2.2; }}
  .setup-box code {{ background: rgba(255,255,255,0.2); padding: 2px 8px; border-radius: 4px; color: #fff; }}

  /* ── Footer ── */
  .footer {{
    text-align: center; padding: 32px; color: rgba(255,255,255,0.5); font-size: 0.85em;
    border-top: 1px solid rgba(255,255,255,0.1); margin-top: 40px;
  }}
  .footer a {{ color: #d4b8ff; text-decoration: none; }}
  .footer a:hover {{ text-decoration: underline; }}

  h2 {{ font-size: 1.4em; color: #fff; margin: 32px 0 16px; font-weight: 600;
       text-shadow: 0 1px 4px rgba(0,0,0,0.3); }}
  h2 span {{ color: #d4b8ff; }}
</style>
</head>
<body>

<nav class="navbar">
  <span class="brand">Terraros Commerce</span>
  <a href="https://github.com/rosenvladimirov">Author</a>
  <a href="https://github.com/rosenvladimirov/odoo-claude-mcp">GitHub</a>
  <a href="https://{host}/health">Health</a>
</nav>

<div class="hero">
  <div class="hero-overlay"></div>
  <div class="hero-content">
    <h1>Odoo RPC MCP Server</h1>
    <p>Model Context Protocol server &mdash; connect Claude AI directly to Odoo 18</p>
    <span class="badge">&check; Online</span>
  </div>
</div>

<div class="content">

  <h2><span>&rsaquo;</span> Endpoints</h2>
  <div class="endpoints">
    <div class="ep"><span class="method">POST</span><span class="path">/mcp</span><span class="desc">Streamable HTTP (MCP protocol)</span></div>
    <div class="ep"><span class="method get">GET</span><span class="path">/sse</span><span class="desc">SSE transport (legacy)</span></div>
    <div class="ep"><span class="method get">GET</span><span class="path">/health</span><span class="desc">Health check (public)</span></div>
    <div class="ep"><span class="method get">GET</span><span class="path">/.well-known/oauth-authorization-server</span><span class="desc">OAuth 2.0</span></div>
  </div>

  <div class="setup-box">
    <h2>Setup in Claude.ai</h2>
    <ol>
      <li><strong>Settings &rarr; Connectors &rarr; Add custom connector</strong></li>
      <li>URL: <code>https://{host}/mcp</code></li>
      <li>Enter your <strong>OAuth Client ID</strong> and <strong>Client Secret</strong></li>
      <li>Start a conversation: <code>identify("your name")</code></li>
    </ol>
  </div>

  <h2><span>&rsaquo;</span> Features</h2>
  <div class="cards">
    <div class="card">
      <h3>Odoo ERP</h3>
      <p>40+ tools: CRUD operations, reports, fiscal positions, search, execute methods. Full XML-RPC &amp; JSON-RPC support.</p>
    </div>
    <div class="card">
      <h3>Infrastructure</h3>
      <p>SSH remote execution, Git operations on remote servers. Manage Docker via Portainer integration.</p>
    </div>
    <div class="card">
      <h3>Integrations</h3>
      <p>Google Calendar &amp; Gmail, Telegram messaging. OAuth 2.0 authentication for secure access.</p>
    </div>
    <div class="card">
      <h3>Multi-user</h3>
      <p>Per-user connections with session isolation. <code>identify()</code> to load personal settings. Lock management for shared resources.</p>
    </div>
  </div>

</div>

<div class="footer">
  <a href="https://github.com/rosenvladimirov">Терарос Комерс ЕООД</a> &middot;
  <a href="https://github.com/rosenvladimirov/odoo-claude-mcp">GitHub</a> &middot;
  Powered by <a href="https://modelcontextprotocol.io">MCP</a> &amp;
  <a href="https://www.odoo.com">Odoo</a>
</div>

</body>
</html>"""
            response = HTMLResponse(html)
            await response(scope, receive, send)
            return

        if path == "/health" and scope["type"] == "http":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            response = JSONResponse({
                "status": "ok",
                "service": "odoo-rpc-mcp",
                "version": __version__,
                "connections": len(manager.connections) if manager else 0,
                "aliases": list(manager.connections.keys()) if manager else [],
                "timestamp": datetime.now().isoformat(),
            })
            await response(scope, receive, send)
        elif path == "/metrics" and scope["type"] == "http":
            # Prometheus scrape endpoint. 3.3.6: gated behind _check_auth —
            # anonymously it leaked tool names, call counts and tenant codes
            # (reconnaissance for an attacker). Scrapers must present the MCP
            # secret token (or the Ollama key path) like any other client.
            from starlette.responses import JSONResponse as _JSONResp
            if not _check_auth(dict(scope.get("headers", []))):
                response = _JSONResp({"error": "Unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
            try:
                import metrics as _metrics
                body, ctype, status = _metrics.render()
            except Exception as _exc:
                body, ctype, status = (f"# error: {_exc}\n".encode(), "text/plain", 500)
            from starlette.responses import Response
            response = Response(content=body, media_type=ctype, status_code=status)
            await response(scope, receive, send)
        elif path.startswith("/admin/memory/") and scope["type"] == "http":
            # Licensed memory admin endpoints — used by the Odoo billing
            # module (ai.billing.memory.deployment) to push purchased
            # memory-pack .md files into a tenant's licensed folder.
            # Auth: shared secret in env MCP_ADMIN_TOKEN.
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            expected = os.environ.get("MCP_ADMIN_TOKEN", "")
            provided = (request.headers.get("authorization") or "").replace(
                "Bearer ", "", 1,
            ).strip()
            if not expected or not hmac.compare_digest(provided, expected):
                response = JSONResponse(
                    {"error": "admin auth required"}, status_code=401,
                )
                await response(scope, receive, send)
                return
            try:
                import base64 as _b64
                method = scope.get("method", "")
                if path == "/admin/memory/upload" and method == "POST":
                    body = await request.json()
                    tenant_code = (body.get("tenant_code") or "").strip()
                    filename = os.path.basename(body.get("filename") or "")
                    content_b64 = body.get("content_b64") or ""
                    if not (tenant_code and filename and content_b64):
                        response = JSONResponse(
                            {"error": "tenant_code, filename, content_b64 required"},
                            status_code=400,
                        )
                        await response(scope, receive, send)
                        return
                    if not filename.endswith(".md"):
                        filename += ".md"
                    try:
                        content = _b64.b64decode(content_b64)
                    except Exception as e:  # noqa: BLE001
                        response = JSONResponse(
                            {"error": f"invalid base64: {e}"}, status_code=400,
                        )
                        await response(scope, receive, send)
                        return
                    target_dir = _memory_licensed_dir(tenant_code, create=True)
                    fpath = os.path.join(target_dir, filename)
                    existed = os.path.isfile(fpath)
                    with open(fpath, "wb") as f:
                        f.write(content)
                    response = JSONResponse({
                        "status": "updated" if existed else "created",
                        "tenant_code": tenant_code,
                        "filename": filename,
                        "size": len(content),
                    })
                elif path == "/admin/memory/remove" and method == "POST":
                    body = await request.json()
                    tenant_code = (body.get("tenant_code") or "").strip()
                    filename = os.path.basename(body.get("filename") or "")
                    if not (tenant_code and filename):
                        response = JSONResponse(
                            {"error": "tenant_code + filename required"}, status_code=400,
                        )
                        await response(scope, receive, send)
                        return
                    if not filename.endswith(".md"):
                        filename += ".md"
                    fpath = os.path.join(_memory_licensed_dir(tenant_code), filename)
                    if os.path.isfile(fpath):
                        os.remove(fpath)
                        response = JSONResponse({"status": "removed", "filename": filename})
                    else:
                        response = JSONResponse(
                            {"status": "not_found", "filename": filename},
                            status_code=404,
                        )
                elif path == "/admin/memory/list" and method == "GET":
                    qs = request.query_params
                    tenant_code = (qs.get("tenant_code") or "").strip()
                    if not tenant_code:
                        response = JSONResponse(
                            {"error": "tenant_code query param required"}, status_code=400,
                        )
                        await response(scope, receive, send)
                        return
                    files = _memory_list_files(_memory_licensed_dir(tenant_code))
                    response = JSONResponse({
                        "tenant_code": tenant_code,
                        "count": len(files),
                        "files": files,
                    })
                else:
                    response = JSONResponse(
                        {"error": f"unknown admin memory endpoint: {method} {path}"},
                        status_code=404,
                    )
            except Exception as e:  # noqa: BLE001
                logger.exception("admin/memory handler failed")
                response = JSONResponse({"error": str(e)[:400]}, status_code=500)
            await response(scope, receive, send)
        elif path == "/api/session/register" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json()
                sid = session_mgr.register(
                    connection_alias=body.get("connection_alias", "default"),
                    odoo_url=body.get("odoo_url", ""),
                    odoo_db=body.get("odoo_db", ""),
                    odoo_username=body.get("odoo_username", ""),
                    model=body.get("model", ""),
                    res_id=int(body.get("res_id", 0) or 0),
                    view_type=body.get("view_type", ""),
                    terminal_url=body.get("terminal_url", ""),
                )
                response = JSONResponse({"status": "registered", "session_id": sid})
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/session/list" and scope["type"] == "http" and scope.get("method") == "GET":
            from starlette.responses import JSONResponse
            try:
                response = JSONResponse({"sessions": session_mgr.list_all()})
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/session/update" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json()
                sid = body.get("session_id")
                ok = session_mgr.update_context(
                    sid,
                    model=body.get("model"),
                    res_id=int(body["res_id"]) if "res_id" in body else None,
                    view_type=body.get("view_type"),
                )
                response = JSONResponse({"status": "ok" if ok else "not_found"})
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/session/delete" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json()
                ok = session_mgr.delete(body.get("session_id", ""))
                response = JSONResponse({"status": "deleted" if ok else "not_found"})
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/connect" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json()
                conn = manager.add(
                    alias="default",
                    url=body.get("url", ""),
                    db=body.get("db", ""),
                    username=body.get("username", "admin"),
                    password=body.get("password", ""),
                    api_key=body.get("api_key", ""),
                    protocol=body.get("protocol", "xmlrpc"),
                )
                uid = conn.authenticate()
                response = JSONResponse({"status": "connected", "uid": uid, **conn.to_dict()})
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/identify" and scope["type"] == "http" and scope.get("method") == "POST":
            # Profile-info endpoint for claude-terminal bootstrap. Strict
            # session model: this endpoint has NO MCP session — it neither
            # binds identity to any session nor touches the global manager
            # (both legacy behaviors removed). Unified-auth headers, when
            # present, are validated directly (spoof-proof).
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json() if await request.body() else {}
            except Exception:
                body = {}
            _hdrs = dict(scope.get("headers") or [])
            caller = get_caller_odoo_user(_hdrs) if _hdrs.get(b"x-odoo-url") else None
            try:
                if caller:
                    user_name = caller["mcp_user"]
                    safe_name = user_name
                    preferred_alias = caller.get("alias")
                else:
                    user_name = (body.get("name") or "").strip()
                    if not user_name:
                        response = JSONResponse(
                            {"error": "name required (or use unified-auth headers)"},
                            status_code=400)
                        await response(scope, receive, send)
                        return
                    safe_name = _sanitize_name(user_name)
                    preferred_alias = None

                is_new = not os.path.isdir(os.path.join(DATA_DIR, "users", safe_name))
                conns = _load_user_connections(user_name)
                active = _load_user_active(user_name)
                alias_to_activate = preferred_alias or active.get("alias")
                response = JSONResponse({
                    "status": "new_profile" if is_new else "identified",
                    "user": user_name,
                    "profile": safe_name,
                    "data_dir": f"/data/users/{safe_name}",
                    "memory_dir": f"/data/memory/users/{safe_name}",
                    "connections": list(conns.keys()),
                    "active": alias_to_activate,
                    "validated": bool(caller),
                })
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/user/register-connection" and scope["type"] == "http" and scope.get("method") == "POST":
            # Self-registering endpoint for a single (alias → url/db/login/api_key)
            # binding under an MCP user profile. Authenticates via XMLRPC validation
            # of the supplied key — no separate token required.
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            try:
                body = await request.json()
                name = (body.get("name") or "").strip()
                alias = (body.get("alias") or "").strip()
                url = (body.get("url") or "").strip().rstrip("/")
                db = (body.get("db") or "").strip()
                login = (body.get("login") or "").strip()
                api_key = (body.get("api_key") or "").strip()
                make_active = bool(body.get("active"))
                if not all([name, alias, url, db, login, api_key]):
                    response = JSONResponse(
                        {"error": "name, alias, url, db, login, api_key are required"},
                        status_code=400)
                    await response(scope, receive, send)
                    return

                uid = _xmlrpc_validate(url, db, login, api_key)
                if not uid:
                    response = JSONResponse(
                        {"error": "Invalid Odoo credentials — XMLRPC authenticate failed"},
                        status_code=401)
                    await response(scope, receive, send)
                    return

                # Conflict: same 4-tuple already bound to a different profile?
                existing = _resolve_mcp_user(url, db, login, api_key)
                if existing and existing[0] != _sanitize_name(name):
                    response = JSONResponse(
                        {"error": "Connection already bound to another MCP profile",
                         "owner": existing[0]},
                        status_code=409)
                    await response(scope, receive, send)
                    return

                # Ownership proof for non-empty existing profile:
                # caller must already have at least one connection in this
                # profile with the same login (email-style identity match).
                # This lets an owner add new Odoo instances (different
                # url+db) but blocks an unrelated identity from hijacking
                # a profile name.
                conns = _load_user_connections(name) or {}
                if conns:
                    proves_ownership = any(
                        c.get("user") == login for c in conns.values()
                    )
                    if not proves_ownership:
                        response = JSONResponse(
                            {"error": "Profile already owned by another identity. "
                                      "Cannot bind unrelated Odoo login."},
                            status_code=403)
                        await response(scope, receive, send)
                        return

                conns[alias] = {
                    "url": url, "db": db, "user": login,
                    "api_key": api_key, "uid": uid,
                    "protocol": body.get("protocol", "xmlrpc"),
                }
                _save_user_connections(name, conns)
                if make_active:
                    _save_user_active(name, {"alias": alias})

                # Invalidate cache for this 4-tuple so next call picks up
                # the new mapping (e.g. alias rename, key rotation).
                cache_key = _auth_hashlib.sha256(
                    f"{url}|{db}|{login}|{api_key}".encode()).hexdigest()
                with _auth_cache_lock:
                    _auth_cache.pop(cache_key, None)

                response = JSONResponse({
                    "status": "registered",
                    "user": name,
                    "profile": _sanitize_name(name),
                    "alias": alias,
                    "uid": uid,
                    "active": alias if make_active else None,
                })
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)
        elif path == "/api/user/connections" and scope["type"] == "http":
            from starlette.requests import Request
            from starlette.responses import JSONResponse
            request = Request(scope, receive)
            method = scope.get("method", "GET")
            # SECURITY (IDOR fix): caller must prove ownership of <name> via
            # unified-auth headers — caller.mcp_user must equal sanitize(name).
            # Without that proof a token holder could read/overwrite any
            # profile's connections (incl. plaintext api_key). No fallback.
            _hdrs = dict(scope.get("headers") or [])
            _caller = get_caller_odoo_user(_hdrs) if _hdrs.get(b"x-odoo-url") else None

            def _owns(target_name: str) -> bool:
                return bool(_caller) and _caller["mcp_user"] == _sanitize_name(target_name)

            def _redact_conns(conns: dict) -> dict:
                out = {}
                for alias, c in (conns or {}).items():
                    c2 = dict(c)
                    if c2.get("api_key"):
                        c2["api_key"] = "<set>"
                    if c2.get("password"):
                        c2["password"] = "<set>"
                    out[alias] = c2
                return out
            try:
                if method == "GET":
                    name = request.query_params.get("name", "")
                    if not name:
                        response = JSONResponse({"error": "name parameter required"}, status_code=400)
                    elif not _owns(name):
                        response = JSONResponse(
                            {"error": "Forbidden: prove ownership via unified-auth "
                                      "headers (Authorization: Bearer <odoo_api_key> + "
                                      "X-Odoo-Url/Db/Login) matching this profile."},
                            status_code=403)
                    else:
                        conns = _load_user_connections(name)
                        active = _load_user_active(name)
                        response = JSONResponse({
                            "user": name,
                            "profile": _sanitize_name(name),
                            "connections": _redact_conns(conns),
                            "active": active.get("alias"),
                        })
                elif method == "POST":
                    body = await request.json()
                    name = body.get("name", "")
                    connections = body.get("connections", {})
                    if not name:
                        response = JSONResponse({"error": "name required"}, status_code=400)
                    elif not isinstance(connections, dict):
                        response = JSONResponse({"error": "connections must be a dict"}, status_code=400)
                    elif not _owns(name):
                        response = JSONResponse(
                            {"error": "Forbidden: prove ownership via unified-auth "
                                      "headers matching this profile. To register a new "
                                      "connection use POST /api/user/register-connection "
                                      "(validates the key by XMLRPC)."},
                            status_code=403)
                    else:
                        _save_user_connections(name, connections)
                        if body.get("active"):
                            _save_user_active(name, {"alias": body["active"]})
                        response = JSONResponse({
                            "status": "saved",
                            "user": name,
                            "profile": _sanitize_name(name),
                            "count": len(connections),
                        })
                else:
                    response = JSONResponse({"error": "Method not allowed"}, status_code=405)
            except Exception as e:
                response = JSONResponse({"error": str(e)}, status_code=400)
            await response(scope, receive, send)

        elif path == "/api/ai/extract-raw" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request as _Req
            from starlette.responses import JSONResponse as _JSONResp
            _request = _Req(scope, receive)
            # SECURITY: always require MCP_ADMIN_TOKEN. The old "internal Docker
            # network (172.x) is trusted" check was bypassable — Cloudflare tunnel
            # traffic arrives over the docker bridge with a 172.x source IP, so
            # every proxied external request looked internal. No IP-based trust.
            _expected = os.environ.get("MCP_ADMIN_TOKEN", "")
            _provided = (_request.headers.get("authorization") or "").replace("Bearer ", "", 1).strip()
            if not _expected or not hmac.compare_digest(_provided, _expected):
                _r = _JSONResp({"error": "auth required"}, status_code=401)
                await _r(scope, receive, send)
                return
            try:
                import base64 as _b64x
                _body = await _request.json()
                _file_b64 = _body.get("file_b64", "")
                _mimetype = _body.get("mimetype", "application/pdf")
                _tenant_code = (_body.get("tenant_code") or "default").strip()
                if not _file_b64:
                    _r = _JSONResp({"error": "file_b64 required"}, status_code=400)
                    await _r(scope, receive, send)
                    return
                _api_key, _base_url = _ai_tenant_credentials(_tenant_code)
                if not _api_key:
                    _r = _JSONResp(
                        {"error": "No Anthropic API key. Set ANTHROPIC_API_KEY env var."}, status_code=503)
                    await _r(scope, receive, send)
                    return
                _file_bytes = _b64x.b64decode(_file_b64)
                _company_vat = (_body.get("company_vat") or "").strip()

                def _log_raw(**kw):
                    # Разходът на пътя на Odoo (extract-raw) — в ai_usage_log
                    # като при другия път; Odoo праща базата и фактурата.
                    try:
                        ai_usage_log.log_extraction(
                            tenant_code=_tenant_code,
                            odoo_url=(_body.get("odoo_url") or "")[:200],
                            odoo_db=(_body.get("odoo_db") or "")[:100],
                            move_id=_body.get("move_id") or None,
                            attachment_id=_body.get("attachment_id") or None,
                            source="odoo_extract_raw", **kw)
                    except Exception as _lexc:  # noqa: BLE001 — дневникът не спира разчитането
                        logger.warning("extract-raw: usage log failed: %s", _lexc)
                if _company_vat:
                    import ai_vision_service as _vis, httpx as _hx, time as _tm, json as _js2, base64 as _b64h
                    _t0 = _tm.monotonic()
                    _pages = _vis.count_pdf_pages(_file_bytes) if _mimetype == "application/pdf" else 1
                    # Моделът според документа: чист PDF / скан / лош скан (doc_quality)
                    _model, _doc_class = _vis.choose_model_for_document(
                        _file_bytes, _mimetype, pages=_pages)
                    # Model override from the caller (Odoo: company.ai_invoice_model_id
                    # → Settings → MCP Server → AI Invoice Model). Empty = auto-route.
                    _model_ovr = (_body.get("model") or "").strip()
                    if _model_ovr:
                        _model = _model_ovr
                    _sys, _msgs = _vis.build_messages(
                        file_b64=_b64h.b64encode(_file_bytes).decode(), mimetype=_mimetype)
                    _hint_u = {"role": "user", "content": [{"type": "text", "text":
                        "IMPORTANT: VAT " + _company_vat + " belongs to the BUYER/RECIPIENT "
                        "(\u043f\u043e\u043b\u0443\u0447\u0430\u0442\u0435\u043b). Set partner_name and partner_vat to the "
                        "SELLER/ISSUER (\u043f\u0440\u043e\u0434\u0430\u0432\u0430\u0447) who ISSUED this document. "
                        "If the PDF contains multiple invoices extract only the first one. "
                        "Return ONLY the JSON object, no explanation, no markdown fences."}]}
                    _hint_a = {"role": "assistant", "content":
                        "Understood - I will extract the seller/issuer as partner_name/partner_vat."}
                    _msgs = _msgs[:-1] + [_hint_u, _hint_a] + [_msgs[-1]]
                    _url2 = _base_url.rstrip('/') + '/v1/messages'
                    _hdrs2 = {"x-api-key": _api_key, "anthropic-version": "2023-06-01",
                              "content-type": "application/json"}
                    try:
                        with _hx.Client(timeout=120) as _hc:
                            _resp2 = _hc.post(_url2, json={"model": _model,
                                "max_tokens": _vis.max_tokens_for(_pages),
                                "system": _sys, "messages": _msgs}, headers=_hdrs2)
                        _dur2 = int((_tm.monotonic() - _t0) * 1000)
                        if _resp2.status_code == 200:
                            _d2 = _resp2.json()
                            _raw2 = "".join(b.get("text","") for b in _d2.get("content",[])
                                            if b.get("type")=="text").strip()
                            import re as _re2
                            _jm = _re2.search(r'```(?:json)?\s*(\{.*?\})\s*```', _raw2, _re2.DOTALL)
                            if _jm:
                                _raw2 = _jm.group(1)
                            else:
                                _ji = _raw2.find("{")
                                if _ji > 0:
                                    _raw2 = _raw2[_ji:]
                            _ext2 = _js2.loads(_raw2)
                            _fc2 = _ext2.pop("_confidence", {})
                            # продавачът не може да е нашата фирма (както в резервния път по-долу)
                            _own2 = _company_vat.upper().removeprefix("BG")
                            _got2 = (_ext2.get("partner_vat") or "").strip().upper().removeprefix("BG")
                            if _own2 and _got2 and _got2 == _own2:
                                _ext2["partner_vat"] = None
                                _ext2["partner_name"] = None
                            _u2 = _d2.get("usage", {}) or {}
                            _usd2 = _vis.compute_cost_usd_millicents(_model, _u2)
                            _log_raw(model=_model, state="success",
                                     input_tokens=_u2.get("input_tokens", 0),
                                     output_tokens=_u2.get("output_tokens", 0),
                                     cache_read_tokens=_u2.get("cache_read_input_tokens", 0),
                                     cache_creation_tokens=_u2.get("cache_creation_input_tokens", 0),
                                     cost_millicents=_vis.usd_millicents_to_eur_millicents(_usd2, _vis.DEFAULT_EUR_USD),
                                     cost_usd_millicents=_usd2, pages=_pages, duration_ms=_dur2,
                                     prompt_version=_vis.DEFAULT_PROMPT_VERSION + "+seller_hint")
                            _r = _JSONResp({"state": "success", "model": _model, "pages": _pages,
                                "duration_ms": _dur2, "prompt_version": _vis.DEFAULT_PROMPT_VERSION + "+seller_hint",
                                "data": _ext2, "field_confidence": _fc2, "doc_class": _doc_class,
                                "cost_eur_millicents": _vis.usd_millicents_to_eur_millicents(_usd2, _vis.DEFAULT_EUR_USD)})
                            await _r(scope, receive, send)
                            return
                    except Exception as _exc2:
                        # не тихо: защо бързият път не мина (напр. отрязан JSON)
                        logger.warning("extract-raw: fast path failed (%s pages, %s): %s",
                                       _pages, _model, _exc2)
                _result = ai_vision_service.extract_invoice(
                    file_bytes=_file_bytes, mimetype=_mimetype, api_key=_api_key, base_url=_base_url,
                )
                if _company_vat and _result.state in ("success", "cached") and _result.extracted_data:
                    _ext_v = (_result.extracted_data.get("partner_vat") or "").strip()
                    _own_d = _company_vat.lstrip("BG").lstrip("bg")
                    _ext_d = _ext_v.lstrip("BG").lstrip("bg")
                    if _own_d and _ext_d and _ext_d == _own_d:
                        _result.extracted_data["partner_vat"] = None
                        _result.extracted_data["partner_name"] = None
                _log_raw(**_result.to_log_kwargs())
                if _result.state == "error":
                    _r = _JSONResp({"error": _result.error_message or "extraction failed"}, status_code=502)
                else:
                    _r = _JSONResp({
                        "state": _result.state, "model": _result.model, "pages": _result.pages,
                        "duration_ms": _result.duration_ms, "prompt_version": _result.prompt_version,
                        "data": _result.extracted_data, "field_confidence": _result.field_confidence,
                        "cost_eur_millicents": _result.cost_eur_millicents,
                    })
            except Exception as _ex:
                _r = _JSONResp({"error": str(_ex)}, status_code=500)
            await _r(scope, receive, send)

        elif path == "/api/ai/customs/extract-raw" and scope["type"] == "http" and scope.get("method") == "POST":
            from starlette.requests import Request as _CReq
            from starlette.responses import JSONResponse as _CResp
            _creq = _CReq(scope, receive)
            # SECURITY: always require MCP_ADMIN_TOKEN (no 172.x IP-based trust —
            # CF tunnel traffic shares the docker bridge source range).
            _expected = os.environ.get("MCP_ADMIN_TOKEN", "")
            _provided = (_creq.headers.get("authorization") or "").replace("Bearer ", "", 1).strip()
            if not _expected or not hmac.compare_digest(_provided, _expected):
                _r = _CResp({"error": "auth required"}, status_code=401)
                await _r(scope, receive, send)
                return
            try:
                import base64 as _b64c, json as _jsc, re as _rec, time as _tmc
                import httpx as _hxc
                import ai_vision_service as _visc
                _cbody = await _creq.json()
                _cimg_b64 = _cbody.get("image_b64", _cbody.get("file_b64", ""))
                _cmime = _cbody.get("mimetype", "application/pdf")
                _ctenant = (_cbody.get("tenant_code") or "default").strip()
                if not _cimg_b64:
                    _r = _CResp({"error": "image_b64 required"}, status_code=400)
                    await _r(scope, receive, send)
                    return
                _capi_key, _cbase_url = _ai_tenant_credentials(_ctenant)
                if not _capi_key:
                    _r = _CResp({"error": "No Anthropic API key configured."}, status_code=503)
                    await _r(scope, receive, send)
                    return
                _cfile_bytes = _b64c.b64decode(_cimg_b64)
                _cpages = _visc.count_pdf_pages(_cfile_bytes) if _cmime == "application/pdf" else 1
                _cmodel = _visc.choose_model(pages=_cpages, size_bytes=len(_cfile_bytes))
                _ct0 = _tmc.monotonic()
                _CSYS = (
                    "You are an OCR and data extraction engine for Bulgarian customs declarations "
                    "(EAD / Vdigane na stoki). Extract ONLY structured data. "
                    "Return ONLY a valid JSON object, no explanation, no markdown fences. "
                    "Use snake_case keys. Return null for fields not found. "
                    "All amounts as float, dates as YYYY-MM-DD strings."
                )
                _CPROMPT = (
                    "Extract the following fields from this Bulgarian customs declaration (EAD / Вдигане на стоки).\n\n"
                    "## Header fields (return at root level)\n"
                    "- mrn: MRN barcode top-right (18 chars, format YYBGxxxxxxXXXXXXXX, e.g. 26BG004002010764R8)\n"
                    "- declaration_number: H1 field value (long number like 26000000002362H001110)\n"
                    "- lrn: field \"12 09 - LRN\" value\n"
                    "- customs_office_code: \"МУ на подаване\" 8-char code (e.g. BG004002)\n"
                    "- declaration_date: \"Дата на приемане\" converted to ISO YYYY-MM-DD\n"
                    "- package_count: \"Общ брой пакети\" integer (field 28)\n"
                    "- package_type: package type code from bottom section (e.g. PC)\n"
                    "- country_of_dispatch: field \"16 06 - Държава на изпращане\" ISO-2 (e.g. TR)\n"
                    "- total_invoiced_value: field \"14 06 - Обща фактурирана стойност\" float\n"
                    "- currency: field \"14 05 - Валута на фактурата\" (e.g. EUR)\n"
                    "- exchange_rate: field \"14 06 - Обменен курс\" float\n"
                    "- total_gross_weight: header \"18 04 - Бруто тегло\" float kg\n"
                    "- transit_mrn: from Предшестващи документи section N821 row Референтен номер\n"
                    "- importer_name: field \"13 04 Вносител\" company name\n"
                    "- importer_vat: field \"13 04 Вносител\" TIN (starts with BGC or BG)\n\n"
                    "## Line items array (key: lines)\n"
                    "For each \"Стока N - Вдигната стока\" section extract an object:\n"
                    "{ line_number (int), hs_code (field 18 09 056), cn_code (18 09 057), "
                    "taric_code (18 09 058), description (field 18 05 text), "
                    "gross_weight_kg (18 04 float), net_weight_kg (18 01 float), "
                    "customs_value_eur (Митническа стойност EUR float), "
                    "statistical_value_eur (Статистическа стойност EUR float), "
                    "country_of_origin (16 08 001 ISO-2), "
                    "customs_duty_eur (A00 Дължим размер float), "
                    "vat_eur (B00 Дължим размер float) }\n\n"
                    "## Computed totals\n"
                    "- total_customs_value: sum of all line customs_value_eur\n"
                    "- total_vat_eur: sum of all line vat_eur\n"
                    "- overall_confidence: float 0..1\n"
                    "- mrn_confidence, declaration_confidence, office_confidence: per-field confidence floats\n\n"
                    "Return ONLY the JSON object."
                )
                # Build content block: document for PDF, image for raster images
                if _cmime == "application/pdf":
                    _ccontent_block = {"type": "document", "source": {
                        "type": "base64", "media_type": "application/pdf", "data": _cimg_b64,
                    }}
                else:
                    _ccontent_block = {"type": "image", "source": {
                        "type": "base64", "media_type": _cmime, "data": _cimg_b64,
                    }}
                _cmsgs = [
                    {"role": "user", "content": [
                        _ccontent_block,
                        {"type": "text", "text": _CPROMPT},
                    ]},
                ]
                _curl = _cbase_url.rstrip("/") + "/v1/messages"
                _chdrs = {
                    "x-api-key": _capi_key,
                    "anthropic-version": "2023-06-01",
                    "anthropic-beta": "pdfs-2024-09-25",
                    "content-type": "application/json",
                }
                with _hxc.Client(timeout=180.0) as _hc:
                    _cresp = _hc.post(_curl, json={"model": _cmodel, "max_tokens": 3000,
                        "system": _CSYS, "messages": _cmsgs}, headers=_chdrs)
                _cdur = int((_tmc.monotonic() - _ct0) * 1000)
                if _cresp.status_code != 200:
                    _r = _CResp({"error": f"Claude API {_cresp.status_code}: {_cresp.text[:300]}"}, status_code=502)
                    await _r(scope, receive, send)
                    return
                _cd = _cresp.json()
                _craw = "".join(
                    b.get("text", "") for b in _cd.get("content", []) if b.get("type") == "text"
                ).strip()
                _cjm = _rec.search(r"```(?:json)?\s*(\{.*?\})\s*```", _craw, _rec.DOTALL)
                if _cjm:
                    _craw = _cjm.group(1)
                else:
                    _cji = _craw.find("{")
                    if _cji > 0:
                        _craw = _craw[_cji:]
                _cext = _jsc.loads(_craw)
                _r = _CResp({
                    "state": "success", "model": _cmodel, "pages": _cpages,
                    "duration_ms": _cdur, "data": _cext,
                })
            except Exception as _cex:
                _r = _CResp({"error": str(_cex)}, status_code=500)
            await _r(scope, receive, send)
        elif path == "/mcp":
            await session_manager.handle_request(scope, receive, send)
        elif path == "/api/config/ai_keys" and scope["type"] == "http" and scope.get("method") == "GET":
            from starlette.responses import JSONResponse as _AKResp
            _ak = os.environ.get("ANTHROPIC_API_KEY", "")
            await _AKResp({"anthropic_api_key": _ak})(scope, receive, send)

        elif path == "/sse":
            await handle_sse(scope, receive, send)
        elif path.startswith("/messages"):
            await handle_messages(scope, receive, send)
        else:
            from starlette.responses import Response
            response = Response("Not Found", status_code=404)
            await response(scope, receive, send)
    return app


if __name__ == "__main__":
    # ── Startup security checks ──
    _check_secrets_perms()
    _check_internal_services_auth()

    app = create_app()

    # ── v3: wire tenant_router with discovery callbacks ──
    tenant_router.wire(
        get_proxy_services=_get_proxy_services,
        discover_one=_discover_one,
        get_session_state=(lambda sk, ns, k: session_store_inst.get_state(sk, ns, k))
            if session_store_inst is not None else None,
        set_session_state=(lambda sk, ns, k, v: session_store_inst.set_state(sk, ns, k, v))
            if session_store_inst is not None else None,
    )
    # v3 fleet manager: inventory + canary upgrade/rollback over deployed stacks.
    fleet_manager.wire(
        get_proxy_services=_get_proxy_services,
        discover_one=_discover_one,
    )
    # v3 module deploy: rsync addon → ephemeral -u → restart → runtime gate.
    module_deploy.wire(
        ssh_execute=_ssh_execute,
        ensure_ssh_master=_ensure_ssh_master,
        get_conn=lambda alias: _mgr().get(alias),
    )
    # v3 supervisor remote: supervisor.py през Portainer (sidecar exec / one-shot).
    supervisor_deploy.wire(
        ssh_execute=_ssh_execute,
        ensure_ssh_master=_ensure_ssh_master,
        get_conn=lambda alias: _mgr().get(alias),
    )
    # v3 backup/DR: pg_dump + filestore → S3, restore to staging.
    backup_manager.wire(
        ssh_execute=_ssh_execute,
        ensure_ssh_master=_ensure_ssh_master,
    )
    # v3 health monitor: scan all stacks, classify, emit alerts.
    health_monitor.wire(fleet_manager=fleet_manager)
    # v3 tenant migration: assess + plan (backup→staging→smoke→cutover plan).
    tenant_migrate.wire(backup_manager=backup_manager, health_monitor=health_monitor)
    # v3 session handoff: two-phase consent transfer between principals.
    session_handoff.wire(
        set_tenant=(lambda sk, tenant: session_store_inst.set_state(
            sk, "tenant", "active", {"name": tenant}))
            if session_store_inst is not None else None,
        revoke_session=(lambda sk: session_store_inst.revoke(sk, "handoff_transfer"))
            if session_store_inst is not None else None,
    )

    # ── Discover proxy tools — eager only for always-on tenants (main).
    # Other tenants are discovered lazily on first tenant_use(name).
    import threading
    def _startup_discover():
        """Discover always-on proxy tools with retries."""
        import time
        services = _get_proxy_services()
        eager = tenant_router.always_on() & set(services.keys())
        if not eager:
            logger.info("Proxy startup: no always-on tenants configured (TENANT_ALWAYS_ON empty)")
            return
        missing = set(eager)
        for attempt in range(6):
            time.sleep(5 + attempt * 2)
            try:
                _discover_proxy_tools(only_services=missing)
                found = {v["service"] for v in PROXY_TOOLS.values()}
                missing = eager - found
                logger.info(f"Proxy attempt {attempt+1}: {len(PROXY_TOOLS)} tools, missing={missing or 'none'}")
                if not missing:
                    break
            except Exception as e:
                logger.warning(f"Proxy attempt {attempt+1}: {e}")
        # Migrate the legacy GLOBAL active-tenant file (pre per-session model):
        # the active tenant is now per-session state, so we do NOT auto-activate
        # any session. We only pre-warm the named tenant's shared cache (perf),
        # then rename the file so it's never read again as a source of truth.
        try:
            _legacy = tenant_router.ACTIVE_TENANT_FILE
            if _legacy.exists():
                import json as _json
                _name = (_json.loads(_legacy.read_text()) or {}).get("name")
                if _name and _name not in eager:
                    tenant_router.refresh_tenant_tools(_name)
                    logger.info(f"v3: pre-warmed legacy tenant '{_name}' cache (no session auto-activated)")
                _legacy.rename(_legacy.with_suffix(".json.migrated"))
                logger.info("v3: migrated legacy active_tenant.json → .migrated (per-session model)")
        except Exception as e:
            logger.warning(f"v3: legacy active-tenant migration skipped: {e}")
        logger.info(f"Proxy startup done: {len(PROXY_TOOLS)} eager tools (always-on={sorted(eager)})")

    threading.Thread(target=_startup_discover, daemon=True).start()

    # v3 variant A: eager persistent Telegram publisher(s) → Centrifugo.
    def _eager_tg():
        import time
        time.sleep(8)  # let telegram_registry + Centrifugo env settle
        try:
            _telegram_eager_init()
        except Exception as e:  # noqa: BLE001
            logger.warning("telegram eager-init thread error: %s", e)
    threading.Thread(target=_eager_tg, daemon=True).start()

    # Клаудчо: изпълнителят на услугите от поръчките (ADR telegram-consult-bot/0009).
    # Ползва САМО eager publisher-а за Telegram — втори клиент на същия телефон отнема ключа.
    try:
        import provisioning_engine as _prov_engine
        def _supervisor_tg():
            # Клиентът на SUPERVISOR_TG_PRINCIPAL (не първия в списъка — eager са няколко).
            # for_user връща кеширания мениджър на eager publisher-а: без второ влизане.
            principal = os.environ.get("SUPERVISOR_TG_PRINCIPAL", "rosen")
            phone = _eager_tg_phones.get(principal)
            if not phone or telegram_registry is None:
                return None
            tag = _sanitize_name(phone)
            base = _user_dir(principal, create=True)
            return telegram_registry.for_user(
                f"{principal}:{tag}",
                session_path=os.path.join(base, f"telegram_{tag}"),
                config_file=os.path.join(base, "telegram_config.json"),
            )

        _kp = supervisor_dispatch.build_from_env(OdooConnection, _supervisor_tg, _prov_engine)
        if _kp is not None:
            supervisor_dispatch.start(_kp)
    except Exception as e:  # noqa: BLE001
        logger.warning("supervisor dispatch not started: %s", e)

    # Initialise Prometheus metrics scaffold (2.x baseline; full integration
    # is 3.x — scraping config not included here).
    try:
        import metrics as _metrics
        _metrics.init(version=__version__)
    except Exception as _exc:
        logger.warning(f"metrics init failed: {_exc}")

    # Kick off backup auto-rotation (if APScheduler + config present).
    try:
        import admin_backup as _abk
        _abk.start_scheduler()
    except Exception as _exc:
        logger.warning(f"backup rotation scheduler init failed: {_exc}")

    logger.info(f"Odoo RPC MCP server starting on {MCP_HOST}:{MCP_PORT}")
    logger.info(f"  Streamable HTTP: http://{MCP_HOST}:{MCP_PORT}/mcp")
    logger.info(f"  SSE (legacy):    http://{MCP_HOST}:{MCP_PORT}/sse")
    logger.info(f"  Health:          http://{MCP_HOST}:{MCP_PORT}/health")
    logger.info(f"  Metrics:         http://{MCP_HOST}:{MCP_PORT}/metrics")
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level="info")
