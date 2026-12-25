"""Thin MCP client over Streamable HTTP. Genie and the eval harness talk to Twiggy only through this."""
from __future__ import annotations

import json
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client


@dataclass
class ToolOutcome:
    ok: bool
    data: Any  # structured dict on success, error text on failure

    @property
    def error(self) -> str:
        return "" if self.ok else str(self.data)


class TwiggyMCP:
    def __init__(self, url: str, token: str):
        self.url, self.token = url, token
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self.tools: list[Any] = []

    async def __aenter__(self) -> "TwiggyMCP":
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def connect(self) -> None:
        if self._session is not None:
            return
        stack = AsyncExitStack()
        try:
            http = await stack.enter_async_context(
                create_mcp_http_client(headers={"Authorization": f"Bearer {self.token}"})
            )
            read, write = await stack.enter_async_context(streamable_http_client(self.url, http_client=http))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self.tools = (await session.list_tools()).tools
        except BaseException:
            await stack.aclose()
            raise
        self._stack, self._session = stack, session

    async def close(self) -> None:
        if self._stack is not None:
            stack, self._stack, self._session = self._stack, None, None
            try:
                await stack.aclose()
            except Exception:
                pass

    async def call(self, name: str, args: dict | None = None) -> ToolOutcome:
        await self.connect()
        res = await self._session.call_tool(name, args or {})
        text = "".join(getattr(c, "text", "") for c in (res.content or []))
        is_error = bool(getattr(res, "is_error", None) or getattr(res, "isError", False))
        if is_error:
            return ToolOutcome(False, text.replace(f"Error executing tool {name}: ", ""))
        data = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
        if data is None:
            try:
                data = json.loads(text)
            except ValueError:
                data = {"text": text}
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return ToolOutcome(True, data)
