"""Authenticated SpaceMolt MCP v2 client.

Responsibilities:
- connect + initialize the MCP session and discover tool schemas
- log in with the pilot password from Windows Credential Manager (never from code/files)
- validate every call against the discovered schema before sending it
- parse results into dicts and raise on game errors
- re-login once when the game session has expired
- log every call (sanitized arguments) to logs/events.jsonl
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import AsyncExitStack
from typing import Any

import keyring
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from scripts.evidence import record

MCP_URL = os.environ.get('SPACEMOLT_MCP_URL', 'https://game.spacemolt.com/mcp/v2')
# State-changing actions block until done: a jump between systems took over 60 s in testing.
DEFAULT_TIMEOUT = 400.0
VAULT = 'spacemolt-course-test'  # keyring service name used by examples/pilot_setup.py
SECRET_ARGS = {'password', 'session_id', 'registration_code', 'token'}
NO_SESSION_ACTIONS = {('spacemolt_auth', 'register'), ('spacemolt_auth', 'login'),
                      ('spacemolt_auth', 'login_token'), ('spacemolt_auth', 'help')}
# Read-only actions: safe to repeat after a transient server error. Never extended to state-changing
# actions (travel, mine, sell, ...): those may have executed before the error came back.
READ_ONLY_PREFIXES = ('get_', 'view_', 'find_', 'inspect', 'search_', 'help', 'analyze_', 'estimate_')
JSON_TYPES = {'string': str, 'integer': int, 'boolean': bool, 'array': list, 'object': dict}


class GameError(RuntimeError):
    """The game rejected a call (invalid params, wrong location, etc.)."""

    def __init__(self, tool: str, action: str, code: str, message: str, data: Any = None):
        super().__init__(f'{tool}.{action} failed: {code}: {message}')
        self.tool, self.action, self.code, self.message, self.data = tool, action, code, message, data


class ValidationError(ValueError):
    """A call was blocked locally because it does not match the tool schema."""


def _find(obj: Any, keys: set[str], depth: int = 0) -> Any:
    """Depth-first search for the first non-empty value under any of `keys`."""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in keys and v:
                return v
        for v in obj.values():
            if (found := _find(v, keys, depth + 1)) is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            if (found := _find(v, keys, depth + 1)) is not None:
                return found
    return None


def _sanitize(args: dict) -> dict:
    return {k: ('***' if k in SECRET_ARGS else v) for k, v in args.items()}


def _parse_result(result) -> dict:
    """Turn a CallToolResult into a dict. Prefers structured content, falls back to JSON/text."""
    if isinstance(getattr(result, 'structured_content', None), dict):
        data = dict(result.structured_content)
    else:
        text = '\n'.join(getattr(c, 'text', '') for c in (result.content or []))
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                data = {'result': data}
        except (ValueError, TypeError):
            data = {'text': text}
    data['_is_error'] = bool(getattr(result, 'is_error', False))
    return data


_CODE_IN_TEXT = re.compile(r'^\s*Error:\s*([a-z][a-z0-9_]*):\s*(.*)', re.S)


def _error_of(data: dict) -> tuple[str, str] | None:
    err = data.get('error')
    if data.get('_is_error') or err or data.get('success') is False:
        if isinstance(err, dict):
            return str(err.get('code') or 'error'), str(err.get('message') or err)
        message = str(err or data.get('message') or data.get('text') or 'unknown error')[:500]
        # Game errors arrive as text like "Error: depleted: Resources depleted" -> code "depleted".
        if m := _CODE_IN_TEXT.match(message):
            return m.group(1), m.group(2).strip()
        return 'error', message
    return None


class SpaceMoltMCP:
    """Usage:
        async with SpaceMoltMCP(agent='mining') as mcp:
            await mcp.login(username)
            status = await mcp.call('spacemolt', 'get_status')
    """

    def __init__(self, agent: str = 'system', url: str | None = None, timeout: float = DEFAULT_TIMEOUT):
        self.agent, self.url, self.timeout = agent, url or os.environ.get('SPACEMOLT_MCP_URL', MCP_URL), timeout
        self.schemas: dict[str, dict] = {}
        self.session_id: str | None = None
        self.username: str | None = None
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self):
        self._stack = AsyncExitStack()
        try:
            read, write = await self._stack.enter_async_context(streamable_http_client(self.url))
            self._session = await self._stack.enter_async_context(ClientSession(read, write))
            await self._session.initialize()
            tools = (await self._session.list_tools()).tools
        except BaseException:
            # __aexit__ is not called when __aenter__ fails. Close the transport here, or its anyio task group
            # is left open and later cancels whatever task is around it (seen live: the A2A executor).
            await self._stack.aclose()
            raise
        self.schemas = {t.name: (t.input_schema or {}) for t in tools}
        record('mcp.initialized', agent=self.agent, data={'url': self.url, 'tools': sorted(self.schemas)})
        return self

    async def __aexit__(self, *exc):
        try:
            if self.session_id:
                await self.call('spacemolt_auth', 'logout')
        except Exception:
            pass  # logout is best-effort; game state is preserved either way
        finally:
            await self._stack.aclose()

    # ---------- auth ----------
    async def login(self, username: str) -> dict:
        password = keyring.get_password(VAULT, username)
        if not password:
            raise RuntimeError(f'No password in Windows Credential Manager for this pilot '
                               f'(service {VAULT!r}). Register/store it with examples/pilot_setup.py.')
        data = await self.call('spacemolt_auth', 'login', username=username, password=password)
        sid = _find(data, {'session_id', 'sessionid'})
        if not sid:
            # MCP login replies in plain text: "Welcome back, <name>! Session ID: <id>"
            m = re.search(r'Session ID:\s*([A-Za-z0-9_-]+)', data.get('text', ''))
            sid = m.group(1) if m else None
        if not sid:
            raise RuntimeError('Login succeeded but no session_id found in the response')
        self.session_id, self.username = sid, username
        record('mcp.login', agent=self.agent, data={'username': username})
        return data

    # ---------- validation ----------
    def validate(self, tool: str, args: dict) -> None:
        schema = self.schemas.get(tool)
        if schema is None:
            raise ValidationError(f'Unknown tool {tool!r}; known: {sorted(self.schemas)}')
        props = schema.get('properties', {})
        for req in schema.get('required', []):
            if req not in args:
                raise ValidationError(f'{tool}: missing required parameter {req!r}')
        for key, value in args.items():
            spec = props.get(key)
            if spec is None:
                raise ValidationError(f'{tool}: unknown parameter {key!r} (allowed: {sorted(props)})')
            expected = JSON_TYPES.get(spec.get('type'))
            if expected and not (isinstance(value, expected) and not (expected is int and isinstance(value, bool))):
                raise ValidationError(f'{tool}.{key}: expected {spec.get("type")}, got {type(value).__name__}')
            if 'enum' in spec and value not in spec['enum']:
                raise ValidationError(f'{tool}.{key}: {value!r} not in {spec["enum"]}')

    # ---------- calls ----------
    async def call(self, tool: str, action: str, *, task_id: str | None = None,
                   _retry: bool = True, **params) -> dict:
        args = {'action': action, **{k: v for k, v in params.items() if v is not None}}
        if (tool, action) not in NO_SESSION_ACTIONS:
            if not self.session_id:
                raise RuntimeError('Not logged in: call login() first')
            args['session_id'] = self.session_id
        self.validate(tool, args)

        record('mcp.call', agent=self.agent, task_id=task_id,
               data={'tool': tool, 'args': _sanitize(args)})
        try:
            result = await self._session.call_tool(tool, args, read_timeout_seconds=self.timeout)
        except MCPError as e:
            if not action.startswith(READ_ONLY_PREFIXES):
                raise
            record('mcp.retry_read', agent=self.agent, task_id=task_id,
                   data={'tool': tool, 'action': action, 'error': str(e)[:200]})
            await asyncio.sleep(2)
            result = await self._session.call_tool(tool, args, read_timeout_seconds=self.timeout)
        data = _parse_result(result)

        if (err := _error_of(data)) is not None:
            code, message = err
            # Expired/invalid session: log in again once and retry. Safe because the
            # game rejected the call before executing it.
            if _retry and self.username and 'session' in f'{code} {message}'.lower() \
                    and (tool, action) not in NO_SESSION_ACTIONS:
                record('mcp.session_expired', agent=self.agent, task_id=task_id,
                       data={'tool': tool, 'action': action, 'code': code})
                await self.login(self.username)
                return await self.call(tool, action, task_id=task_id, _retry=False, **params)
            record('mcp.error', agent=self.agent, task_id=task_id,
                   data={'tool': tool, 'action': action, 'code': code, 'message': message})
            raise GameError(tool, action, code, message, data)

        record('mcp.result', agent=self.agent, task_id=task_id,
               data={'tool': tool, 'action': action, 'ok': True})
        return data
