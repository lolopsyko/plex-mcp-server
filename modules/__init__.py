import asyncio
import functools
import inspect
import os
import threading
import time
from mcp.server.fastmcp import FastMCP # type: ignore
from mcp.server.fastmcp.exceptions import ToolError # type: ignore
from mcp.types import ToolAnnotations # type: ignore
from plexapi.exceptions import Unauthorized # type: ignore
from plexapi.server import PlexServer # type: ignore

# Environment initialization is handled by plex_mcp_server.py

def _is_read_only(tool):
    return bool(tool.annotations and tool.annotations.readOnlyHint)


class PlexMCP(FastMCP):
    """FastMCP that rejects unknown arguments, checks OAuth scopes and keeps blocking
    tools off the event loop."""

    def tool(self, *args, **kwargs):
        """Register a tool. Plain `def` tools run in a thread, so that a slow Plex
        server delays only its own caller. Tools that await must be `async def`."""
        register = super().tool(*args, **kwargs)

        def decorator(fn):
            if inspect.iscoroutinefunction(fn):
                register(fn)
                return fn

            @functools.wraps(fn)
            async def threaded(*fn_args, **fn_kwargs):
                return await asyncio.to_thread(fn, *fn_args, **fn_kwargs)
            register(threaded)
            return fn
        return decorator

    async def list_tools(self):
        from modules import safety
        tools = await super().list_tools()
        if safety.env_flag("MCP_READ_ONLY"):
            tools = [tool for tool in tools if _is_read_only(tool)]
        for tool in tools:
            tool.inputSchema = {**tool.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments):
        from modules import auth, safety
        tool = self._tool_manager.get_tool(name)
        if tool:
            if safety.env_flag("MCP_READ_ONLY") and not _is_read_only(tool):
                raise ToolError(f"'{name}' is disabled: this server is read-only (MCP_READ_ONLY)")
            # The SDK drops unknown arguments. A misspelled filter would then widen the
            # action, such as emptying the trash of every library instead of one.
            known = tool.parameters.get("properties", {})
            unknown = sorted(set(arguments or {}) - set(known))
            if unknown:
                raise ToolError(f"Unknown argument: {', '.join(unknown)}. Nothing was done. "
                                f"Valid arguments: {', '.join(known) or 'none'}")
        if auth.oauth_config.enabled:
            try:
                request = self._mcp_server.request_context.request
            except LookupError:
                request = None
            if request is not None or safety.remote:
                claims = request.scope.get("oauth_user") if request is not None else None
                missing = auth.missing_scope(tool.annotations if tool else None, claims)
                if missing:
                    raise ToolError(f"This tool requires the OAuth scope '{missing}'")
        return await super().call_tool(name, arguments)


# Initialize FastMCP server
mcp = PlexMCP("plex-server")

# Every tool declares one of these so clients can ask before anything irreversible.
READ_ONLY = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
# Deletes, removes or overwrites existing data.
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

# Global variables for Plex connection
plex_url = os.environ.get("PLEX_URL", "")
plex_token = os.environ.get("PLEX_TOKEN", "")
_plex = None  # Not "server", which is the name of a submodule
last_check_time = 0
CONNECTION_TIMEOUT = 30  # seconds
CHECK_INTERVAL = 30  # seconds between connection checks, and maximum age of the library list
RETRY_INTERVAL = 10  # seconds during which a failed connection is not attempted again
_last_failure = None  # (time, message)
_connection_lock = threading.Lock()  # Tools run in several threads

def connect_to_plex() -> PlexServer:
    """Return the shared Plex connection, checking it and reconnecting when needed.

    Blocks on the network: call it from a thread, never from the event loop.
    """
    global _plex, last_check_time, _last_failure
    with _connection_lock:
        if _plex is not None:
            if time.monotonic() - last_check_time < CHECK_INTERVAL:
                return _plex
            try:
                # PlexAPI caches the library, including the list of sections. Dropping
                # it checks the connection and picks up added or renamed libraries.
                # Accounts and devices are cached the same way.
                for name in ("library", "_systemAccounts", "_systemDevices"):
                    _plex.__dict__.pop(name, None)
                _plex.library
                last_check_time = time.monotonic()
                return _plex
            except Exception:
                _plex = None
        
        if not plex_url or not plex_token:
            raise ValueError("PLEX_URL and PLEX_TOKEN are required")
        
        # Callers wait here for each other. During an outage the first one makes the
        # attempts, and the others share its result instead of repeating them in turn.
        if _last_failure and time.monotonic() - _last_failure[0] < RETRY_INTERVAL:
            raise ValueError(_last_failure[1])
        
        max_retries = 3
        started = time.monotonic()
        for attempt in range(1, max_retries + 1):
            try:
                _plex = PlexServer(plex_url, plex_token, timeout=CONNECTION_TIMEOUT)
                last_check_time = time.monotonic()
                _last_failure = None
                return _plex
            except Exception as e:
                # Retrying helps with a restart, not with a rejected token or a silent host
                if (attempt == max_retries or isinstance(e, Unauthorized)
                        or time.monotonic() - started >= CONNECTION_TIMEOUT):
                    message = f"Failed to connect to Plex after {attempt} attempt(s): {str(e)}"
                    _last_failure = (time.monotonic(), message)
                    raise ValueError(message)
                time.sleep(2)
