"""Read-only REST API (/api/v1/*): the same queries as the MCP tools, as plain JSON over GET.

    Authorization: Bearer <OAuth access token, or API_TOKEN>

  GET /api/v1                      this list (no token needed)
  GET /api/v1/system               rules, departments, shift groups, counts        (get_system_info)
  GET /api/v1/live                 today right now                                 (get_live_overview)
  GET /api/v1/day?date=            one day, every employee                         (get_day_attendance)
  GET /api/v1/marks?date_from=&date_to=   check-in / check-out log              (list_attendance_marks)
  GET /api/v1/report?month=        month or range report                           (get_attendance_report)
  GET /api/v1/employees            employees                                       (list_employees)
  GET /api/v1/employees/{who}      one employee: Telegram ID, @username or name   (get_employee)
  GET /api/v1/schedule?week=       weekly schedule                                 (get_week_schedule)
Query parameters are the tool arguments (see GET /api/v1).
"""
from __future__ import annotations

import logging

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .oauth import CORS, OAuth, Unauthorized
from .service import TOOLS, QueryError, Service, run

log = logging.getLogger("sevencore.api")
BY_PATH = {t["path"]: t for t in TOOLS}


class RestApi:
    def __init__(self, service: Service, oauth: OAuth):
        self.service, self.oauth = service, oauth
        self.routes = [Route("/api/v1", self.index), Route("/api/v1/", self.index),
                       Route("/api/v1/employees/{who}", self.one, methods=["GET", "OPTIONS"]),
                       Route("/api/v1/{name}", self.endpoint, methods=["GET", "OPTIONS"])]

    @staticmethod
    def out(body, status: int = 200, headers: dict | None = None) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers={**CORS, "Cache-Control": "no-store", **(headers or {})})

    async def index(self, request: Request) -> Response:
        base = self.oauth.base(request)
        return self.out({
            "name": "Sevencore Attendance API", "version": 1, "read_only": True,
            "auth": "Authorization: Bearer <OAuth access token or API_TOKEN>",
            "oauth": f"{base}/.well-known/oauth-authorization-server", "mcp": f"{base}/mcp",
            "endpoints": [{"path": f"/api/v1/{'employees/{employee}' if t['path'] == 'employee' else t['path']}",
                           "tool": t["name"], "about": t["description"],
                           "params": {k: v.get("description") or v.get("enum") or v.get("type")
                                      for k, v in t["schema"].get("properties", {}).items() if k != "employee" or t["path"] != "employee"}}
                          for t in TOOLS]})

    async def endpoint(self, request: Request) -> Response:
        tool = BY_PATH.get(request.path_params["name"])
        if not tool or tool["path"] == "employee":
            return self.out({"error": "not_found"}, 404)
        return await self.answer(request, tool, dict(request.query_params))

    async def one(self, request: Request) -> Response:
        return await self.answer(request, BY_PATH["employee"], {**request.query_params, "employee": request.path_params["who"]})

    async def answer(self, request: Request, tool: dict, args: dict) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS)
        try:
            user = await self.oauth.verify(request)
        except Unauthorized as exc:
            return self.out({"error": exc.error or "unauthorized", "error_description": exc.description or "Bearer token required."},
                            401, self.oauth.challenge(request, exc))
        props = tool["schema"].get("properties", {})
        args = {k: v for k, v in args.items() if v != ""}
        for key, value in list(args.items()):
            kind = (props.get(key) or {}).get("type")
            if kind == "integer":
                try:
                    args[key] = int(value)
                except ValueError:
                    return self.out({"error": f"{key} must be a whole number"}, 400)
        try:
            data = await run(self.service, user, tool["name"], args)
        except QueryError as exc:
            return self.out({"error": str(exc), **exc.extra}, exc.status)
        except Exception:
            log.exception("API %s failed", tool["path"])
            return self.out({"error": "server_error"}, 500)
        return self.out(data)
