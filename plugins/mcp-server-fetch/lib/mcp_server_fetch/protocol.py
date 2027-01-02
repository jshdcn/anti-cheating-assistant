"""NoPass Agent MCP stdio server: minimal 2026-07-28 protocol layer.

Only the Python standard library is used. The server is sessionless: it
answers ``server/discover``, ``tools/list`` and ``tools/call`` without an
``initialize`` handshake, as NoPass Agent's MCP client expects.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable

PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_VERSIONS = [PROTOCOL_VERSION]
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"
PROTOCOL_VERSION_META = "io.modelcontextprotocol/protocolVersion"

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_UNSUPPORTED_PROTOCOL_VERSION = -32022


class ToolError(Exception):
    """A tool failure shown to the model as an ``isError`` tool result."""


class ToolResult:
    def __init__(self, text: str, structured: Any = None):
        self.text = str(text)
        self.structured = structured


class MCPServer:
    def __init__(
        self,
        name: str,
        version: str,
        tools: list[dict],
        call_tool: Callable[[str, dict], ToolResult | str],
        instructions: str = "",
    ):
        self.name = name
        self.version = version
        self.tools = tools
        self.call_tool = call_tool
        self.instructions = instructions
        self._tool_names = {tool.get("name") for tool in tools}

    def _error(self, request_id: Any, code: int, message: str, data: Any = None) -> dict:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    def _result(self, request_id: Any, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _check_protocol_version(self, params: dict) -> None:
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            return
        requested = meta.get(PROTOCOL_VERSION_META)
        if requested is not None and requested not in SUPPORTED_VERSIONS:
            raise ProtocolRequestError(
                ERR_UNSUPPORTED_PROTOCOL_VERSION,
                f"Unsupported protocol version: {requested}",
                {"supported": SUPPORTED_VERSIONS},
            )

    def _tool_result(self, text: str, is_error: bool, structured: Any = None) -> dict:
        result: dict[str, Any] = {
            "resultType": "complete",
            "content": [{"type": "text", "text": str(text)}],
            "isError": bool(is_error),
        }
        if structured is not None:
            result["structuredContent"] = structured
        return result

    def handle(self, request: Any) -> dict | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return self._error(None, ERR_INVALID_REQUEST, "Invalid Request")
        request_id = request.get("id")
        method = request.get("method")
        if not isinstance(method, str) or not method:
            return self._error(request_id, ERR_INVALID_REQUEST, "Invalid Request")
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._error(request_id, ERR_INVALID_PARAMS, "params must be an object")

        # Notifications (no id) never receive a response.
        is_notification = request_id is None

        try:
            self._check_protocol_version(params)
            if method == "server/discover":
                result = {
                    "resultType": "complete",
                    "supportedVersions": list(SUPPORTED_VERSIONS),
                    "capabilities": {"tools": {"listChanged": False}},
                    "instructions": self.instructions,
                    "_meta": {
                        SERVER_INFO_META: {
                            "name": self.name,
                            "version": self.version,
                        }
                    },
                }
                return None if is_notification else self._result(request_id, result)

            if method == "tools/list":
                cursor = params.get("cursor")
                if cursor is not None:
                    if not isinstance(cursor, str):
                        if is_notification:
                            return None
                        return self._error(
                            request_id, ERR_INVALID_PARAMS, "cursor must be a string"
                        )
                    if cursor:
                        if is_notification:
                            return None
                        return self._error(
                            request_id, ERR_INVALID_PARAMS, f"Unknown cursor: {cursor}"
                        )
                result = {"resultType": "complete", "tools": self.tools}
                return None if is_notification else self._result(request_id, result)

            if method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments")
                if arguments is None:
                    arguments = {}
                if not isinstance(name, str) or not name:
                    if is_notification:
                        return None
                    return self._error(
                        request_id, ERR_INVALID_PARAMS, "Tool name must be a non-empty string"
                    )
                if not isinstance(arguments, dict):
                    if is_notification:
                        return None
                    return self._error(
                        request_id, ERR_INVALID_PARAMS, "Tool arguments must be an object"
                    )
                if name not in self._tool_names:
                    if is_notification:
                        return None
                    return self._error(
                        request_id, ERR_INVALID_PARAMS, f"Unknown tool: {name}"
                    )
                try:
                    output = self.call_tool(name, arguments)
                    if isinstance(output, ToolResult):
                        result = self._tool_result(output.text, False, output.structured)
                    else:
                        result = self._tool_result(str(output), False)
                except ToolError as exc:
                    result = self._tool_result(str(exc), True)
                except Exception as exc:  # noqa: BLE001 - keep the server alive
                    print(
                        f"[{self.name}] tool {name} failed: {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    result = self._tool_result(f"{type(exc).__name__}: {exc}", True)
                return None if is_notification else self._result(request_id, result)

            if method == "ping":
                return None if is_notification else self._result(
                    request_id, {"resultType": "complete"}
                )

            if is_notification:
                return None
            return self._error(
                request_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}"
            )
        except ProtocolRequestError as exc:
            if is_notification:
                return None
            return self._error(request_id, exc.code, exc.message, exc.data)

    def serve(self) -> None:
        for raw in sys.stdin.buffer:
            line = raw.strip()
            if not line:
                continue
            try:
                request = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                response = self._error(None, ERR_PARSE, "Parse error")
            else:
                response = self.handle(request)
            if response is not None:
                data = json.dumps(
                    response, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
                sys.stdout.buffer.write(data + b"\n")
                sys.stdout.buffer.flush()


class ProtocolRequestError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
