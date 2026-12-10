"""MCP server for Claude (Streamable HTTP at /mcp): read-only attendance tools from service.py.

One stateless endpoint that speaks both eras of the protocol:
  * modern (2026-07-28): every request carries its version in params._meta and the MCP-Protocol-Version,
    Mcp-Method and Mcp-Name headers; server/discover, tools/list, tools/call; results have resultType;
  * legacy (2024-11-05 ... 2025-11-25): initialize, ping, tools/list, tools/call, notifications.
Every answer is a single JSON response (no SSE, no sessions). Requests need a Bearer token from OAuth (oauth.py);
without one the server answers 401 with the pointer Claude uses to start the sign-in.
"""
from __future__ import annotations

import base64
import json
import logging
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .oauth import CORS, OAuth, Unauthorized
from .service import INSTRUCTIONS, TOOL_BY_NAME, TOOLS, QueryError, Service, run

log = logging.getLogger("sevencore.mcp")
MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED = MODERN + LEGACY
PV = "io.modelcontextprotocol/protocolVersion"
SERVER_INFO = {"name": "sevencore-attendance", "title": "Sevencore Attendance", "version": "1.0.0"}
MAX_TEXT = 140_000                       # Claude's tool result limit is ~150k characters
ALLOWED_ORIGINS = ("https://claude.ai", "https://claude.com")


def rpc_error(mid, code: int, message: str, data=None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def header_value(raw: str | None) -> str | None:
    """Mcp-Name may be sent as =?base64?...?= when it is not plain ASCII."""
    if raw and raw.startswith("=?base64?") and raw.endswith("?="):
        try:
            return base64.b64decode(raw[9:-2]).decode()
        except ValueError:
            return None
    return raw


class MCPServer:
    def __init__(self, service: Service, oauth: OAuth):
        self.service, self.oauth = service, oauth
        self.routes = [Route("/mcp", self.endpoint, methods=["GET", "POST", "DELETE", "OPTIONS"]),
                       Route("/mcp/", self.endpoint, methods=["GET", "POST", "DELETE", "OPTIONS"])]

    # ------------------------------------------------------------ HTTP

    def origin_ok(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if not origin:
            return True                                  # server-to-server (Claude's cloud)
        host = (urlsplit(origin).hostname or "").lower()
        return origin in ALLOWED_ORIGINS or origin == self.oauth.base(request) or host in ("localhost", "127.0.0.1", "::1")

    @staticmethod
    def json(body, status: int = 200) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers={**CORS, "Cache-Control": "no-store"})

    async def endpoint(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS)
        if not self.origin_ok(request):
            return self.json(rpc_error(None, -32600, "Origin not allowed"), 403)
        if request.method != "POST":
            return Response(status_code=405, headers={**CORS, "Allow": "POST"})
        try:
            user = await self.oauth.verify(request)
        except Unauthorized as exc:
            return JSONResponse({"error": exc.error or "unauthorized", "error_description": exc.description or
                                 "Sign in to Sevencore first."}, status_code=401,
                                headers={**CORS, **self.oauth.challenge(request, exc)})
        raw = await request.body()
        if len(raw) > 1_000_000:
            return self.json(rpc_error(None, -32600, "Request too large"), 413)
        try:
            msg = json.loads(raw)
        except ValueError:
            return self.json(rpc_error(None, -32700, "Parse error"), 400)
        if isinstance(msg, list):                        # JSON-RPC batch (2025-03-26 only)
            answers = [a for a in [await self.legacy(request, m, user) for m in msg] if a is not None]
            return self.json(answers) if answers else Response(status_code=202, headers=CORS)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self.json(rpc_error(None, -32600, "Invalid request"), 400)
        if "method" not in msg:                          # a response to us; we never ask anything
            return Response(status_code=202, headers=CORS)
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        version = request.headers.get("mcp-protocol-version")
        if PV in meta or version in MODERN or msg["method"] == "server/discover":
            return await self.modern(request, msg, params, meta, user)
        if version and version not in SUPPORTED:
            return self.json(rpc_error(msg.get("id"), -32600, f"Unsupported protocol version {version}",
                                       {"supported": list(SUPPORTED), "requested": version}), 400)
        answer = await self.legacy(request, msg, user)
        return self.json(answer) if answer is not None else Response(status_code=202, headers=CORS)

    # ------------------------------------------------------------ 2026-07-28 (stateless)

    async def modern(self, request: Request, msg: dict, params: dict, meta: dict, user: dict) -> Response:
        mid, method = msg.get("id"), msg["method"]
        if "id" not in msg:
            return Response(status_code=202, headers=CORS)
        version = meta.get(PV)
        if not version:
            return self.json(rpc_error(mid, -32020, f"Missing _meta {PV}"), 400)
        if version not in MODERN:
            return self.json(rpc_error(mid, -32022, "Unsupported protocol version",
                                       {"supported": list(SUPPORTED), "requested": version}), 400)
        h = request.headers
        if h.get("mcp-protocol-version") != version:
            return self.json(rpc_error(mid, -32020, "Header mismatch: MCP-Protocol-Version does not match _meta"), 400)
        if h.get("mcp-method") != method:
            return self.json(rpc_error(mid, -32020, "Header mismatch: Mcp-Method does not match the body"), 400)
        if method == "tools/call" and header_value(h.get("mcp-name")) != params.get("name"):
            return self.json(rpc_error(mid, -32020, "Header mismatch: Mcp-Name does not match params.name"), 400)
        info = {"io.modelcontextprotocol/serverInfo": SERVER_INFO}
        if method == "server/discover":
            result = {"supportedVersions": list(SUPPORTED), "capabilities": {"tools": {"listChanged": False}},
                      "instructions": INSTRUCTIONS, "ttlMs": 3_600_000, "cacheScope": "private"}
        elif method == "tools/list":
            result = {"tools": self.tool_list(), "ttlMs": 3_600_000, "cacheScope": "private"}
        elif method == "tools/call":
            result = await self.call(params, user)
            if "error" in result:
                return self.json({"jsonrpc": "2.0", "id": mid, "error": result["error"]}, 200)
        else:
            return self.json(rpc_error(mid, -32601, f"Method not found: {method}"), 404)
        return self.json({"jsonrpc": "2.0", "id": mid, "result": {"resultType": "complete", **result, "_meta": info}})

    # ------------------------------------------------------------ 2024-11-05 ... 2025-11-25 (initialize)

    async def legacy(self, request: Request, msg, user: dict) -> dict | None:
        if not isinstance(msg, dict) or "method" not in msg:
            return None
        mid, method = msg.get("id"), msg["method"]
        if "id" not in msg:                              # notifications/initialized, cancelled, ...
            return None
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            info = (params.get("clientInfo") or {}) if isinstance(params.get("clientInfo"), dict) else {}
            log.info("MCP initialize from %s %s (%s) as %s", info.get("name"), info.get("version"), asked, user.get("username"))
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": asked if asked in LEGACY else LEGACY[0],
                "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": self.tool_list()}}
        if method == "tools/call":
            result = await self.call(params, user)
            if "error" in result:
                return {"jsonrpc": "2.0", "id": mid, "error": result["error"]}
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        if method in ("resources/list", "prompts/list"):
            return {"jsonrpc": "2.0", "id": mid, "result": {method.split("/")[0]: []}}
        return rpc_error(mid, -32601, f"Method not found: {method}")

    # ------------------------------------------------------------ tools

    @staticmethod
    def tool_list() -> list[dict]:
        return [{"name": t["name"], "title": t["title"], "description": t["description"], "inputSchema": t["schema"],
                 "annotations": {"title": t["title"], "readOnlyHint": True, "destructiveHint": False,
                                 "idempotentHint": True, "openWorldHint": False}} for t in TOOLS]

    async def call(self, params: dict, user: dict) -> dict:
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOL_BY_NAME:
            return {"error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        if not isinstance(args, dict):
            return {"error": {"code": -32602, "message": "arguments must be an object"}}
        try:
            data = await run(self.service, user, name, args)
        except QueryError as exc:
            body = {"error": str(exc), **exc.extra}
            return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}], "isError": True}
        except Exception:
            log.exception("MCP tool %s failed", name)
            return {"content": [{"type": "text", "text": "The server could not answer this right now. Try again."}],
                    "isError": True}
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(text) > MAX_TEXT:
            text = json.dumps({"error": f"The answer is too large ({len(text)} characters). Ask for a shorter date range, "
                                        "one department or shift group, or leave out include_days."})
            return {"content": [{"type": "text", "text": text}], "isError": True}
        log.info("MCP %s by %s (%d chars)", name, user.get("username"), len(text))
        return {"content": [{"type": "text", "text": text}], "isError": False}
