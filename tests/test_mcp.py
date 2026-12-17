"""OAuth sign-in, the MCP server (/mcp) and the REST API (/api/v1).

Runs against a test instance (it writes its own fake employees and a test manager and removes them at the end):
    BOT_POLLING=0 AUTO_CLOSE=0 APP_PORT=8890 TMA_PORT=8891 API_TOKEN=<32+ chars> python3 server/app.py &
    API_TOKEN=<the same> python3 tests/test_mcp.py
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import secrets
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Tashkent")
E1, E2 = 777000061, 777000062          # 7CORE day shift, HOS night shift
MGR, MGR_PW = "test.mgr.mcp", "mgr-pass-12345"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
WEEK = ["monday", "tuesday", "wednesday", "thursday", "friday"]
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:400]}"))
    fails += not ok


def env() -> dict:
    out = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def z(d: date, hm: str) -> str:
    h, m = map(int, hm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=TZ).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def panel_login(base: str, username: str, password: str) -> httpx.Client:
    c = httpx.Client(base_url=base, timeout=30, headers={"X-Requested-With": "sevencore"})
    r = c.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    c.cookies.set("ops_session", r.cookies.get("ops_session") or "")
    return c


class Flow:
    """A client going through registration, the sign-in page and the token endpoint like Claude does."""

    def __init__(self, base: str, redirect: str = CLAUDE, method: str = "none"):
        self.base, self.redirect = base, redirect
        r = httpx.post(f"{base}/oauth/register", json={"redirect_uris": [redirect], "client_name": "Test Claude",
                                                       "token_endpoint_auth_method": method,
                                                       "grant_types": ["authorization_code", "refresh_token"],
                                                       "response_types": ["code"]})
        assert r.status_code == 201, r.text
        self.client = r.json()
        self.verifier = secrets.token_urlsafe(48)
        self.challenge = b64(hashlib.sha256(self.verifier.encode()).digest())

    def page(self, **over):
        params = {"response_type": "code", "client_id": self.client["client_id"], "redirect_uri": self.redirect,
                  "code_challenge": self.challenge, "code_challenge_method": "S256", "state": "st-123",
                  "scope": "attendance.read", "resource": f"{self.base}/mcp", **over}
        return httpx.get(f"{self.base}/oauth/authorize", params={k: v for k, v in params.items() if v is not None})

    def sign_in(self, username: str, password: str, action: str = "allow") -> httpx.Response:
        r = self.page()
        form = html.unescape(re.search(r'name="form" value="([^"]+)"', r.text).group(1))
        return httpx.post(f"{self.base}/oauth/authorize", data={"form": form, "username": username, "password": password,
                                                                "action": action}, headers={"Origin": self.base})

    def code(self, username: str, password: str) -> str:
        r = self.sign_in(username, password)
        assert r.status_code == 303, r.text[:300]
        return parse_qs(urlsplit(r.headers["location"]).query)["code"][0]

    def token(self, **data) -> httpx.Response:
        body = {"client_id": self.client["client_id"], **data}
        if self.client.get("client_secret") and self.client["token_endpoint_auth_method"] == "client_secret_post":
            body["client_secret"] = self.client["client_secret"]
        return httpx.post(f"{self.base}/oauth/token", data=body)

    def tokens(self, username: str, password: str) -> dict:
        r = self.token(grant_type="authorization_code", code=self.code(username, password), redirect_uri=self.redirect,
                       code_verifier=self.verifier)
        assert r.status_code == 200, r.text
        return r.json()


def rpc(base: str, token: str | None, method: str, params: dict | None = None, mid=1, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "method": method, **({"id": mid} if mid is not None else {}), **({"params": params} if params else {})}
    h = {"Accept": "application/json, text/event-stream", **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
    return httpx.post(f"{base}/mcp", json=body, headers=h, timeout=60)


def tool(base: str, token: str, name: str, args: dict | None = None) -> tuple[bool, dict]:
    r = rpc(base, token, "tools/call", {"name": name, "arguments": args or {}})
    res = r.json()["result"]
    return res["isError"], json.loads(res["content"][0]["text"]) if res["content"][0]["text"].startswith("{") else res["content"][0]["text"]


def modern(base: str, token: str, method: str, params: dict | None = None, version: str = "2026-07-28", **hdr):
    params = {**(params or {}), "_meta": {"io.modelcontextprotocol/protocolVersion": version,
                                          "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                                          "io.modelcontextprotocol/clientCapabilities": {}}}
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if method == "tools/call":
        headers["Mcp-Name"] = params["name"]
    headers.update(hdr)
    return rpc(base, token, method, params, headers={k: v for k, v in headers.items() if v is not None})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8890")
    args = ap.parse_args()
    base = args.base
    cfg = env()
    api_token = os.environ.get("API_TOKEN", "")
    db = httpx.Client(base_url=cfg.get("POSTGREST_URL", "http://127.0.0.1:55441"), timeout=10)
    admin = panel_login(base, cfg["ADMIN_USERNAME"], cfg["ADMIN_PASSWORD"])

    today = datetime.now(TZ).date()
    mon = today - timedelta(days=today.weekday() + 7)          # last week's Monday
    wk = [mon + timedelta(days=i) for i in range(7)]

    def cleanup():
        for t in ("attendance_logs", "face_profiles", "team_schedules", "employees"):
            db.delete(f"/{t}", params={"telegram_id": f"in.({E1},{E2})"})
        for u in admin.get("/auth/users").json().get("users", []):
            if u["username"] == MGR:
                admin.delete(f"/auth/users/{u['kind']}/{u['id']}")
        db.delete("/oauth_grants", params={"client_name": "eq.Test Claude"})

    cleanup()
    try:
        created = z(mon - timedelta(days=20), "00:00")
        db.post("/employees", json=[
            {"telegram_id": E1, "first_name": "Mcp", "last_name": "Dayshift", "username": "mcp_day", "department": "7CORE",
             "is_verified": True, "shift_name": "Smena (09:00 – 18:00)", "shift_start_time": "09:00", "shift_end_time": "18:00",
             "shift_days": WEEK, "created_at": created},
            {"telegram_id": E2, "first_name": "Mcp", "last_name": "Nightshift", "username": "mcp_night", "department": "HOS",
             "is_verified": True, "shift_name": "Smena (23:50 – 08:00)", "shift_start_time": "23:50", "shift_end_time": "08:00",
             "shift_days": WEEK, "created_at": created}]).raise_for_status()
        db.post("/face_profiles", json={"telegram_id": E1, "embedding": "AAAA", "checks": 7, "last_score": 0.71}).raise_for_status()
        F = "Face ID verified · on time"
        rows = [
            # E1, day shift: Mon on time, Tue 09:20 = 20 min late (past the 15 min grace), Wed absent, Thu forced check-out, Fri auto check-out
            (E1, "d-in0", 0, "check_in", "08:55", F, None), (E1, "d-out0", 0, "check_out", "18:02", F, None),
            (E1, "d-in1", 1, "check_in", "09:20", F, None), (E1, "d-out1", 1, "check_out", "18:00", F, None),
            (E1, "d-in3", 3, "check_in", "09:00", F, None), (E1, "d-out3", 3, "check_out", "17:00", None, "Majburiy check-out · admin"),
            (E1, "d-in4", 4, "check_in", "08:59", F, None),
            # E2, night shift 23:50-08:00: Mon on time, Tue's shift 20 min late (00:10 on Wed), Wed on time, Thu added by hand
            (E2, "n-in0", 0, "check_in", "23:48", F, None), (E2, "n-out0", 1, "check_out", "08:01", F, None),
            (E2, "n-in1", 2, "check_in", "00:10", F, None), (E2, "n-out1", 2, "check_out", "08:00", F, None),
            (E2, "n-in2", 2, "check_in", "23:52", F, None), (E2, "n-out2", 3, "check_out", "08:00", F, None),
            (E2, "n-in3", 3, "check_in", "23:50", None, "Qo'lda kiritildi · admin"),
        ]
        db.post("/attendance_logs", json=[{"id": f"mcp-{tg}-{k}", "telegram_id": tg, "action_type": a, "timestamp": z(wk[d], hm),
                                           "note": note, "admin_note": an, "distance_meters": 25 if note else None}
                                          for tg, k, d, a, hm, note, an in rows]
                + [{"id": f"auto-out-mcp-{E1}-d-in4", "telegram_id": E1, "action_type": "check_out", "timestamp": z(wk[4], "18:00"),
                    "note": "System Auto Check-Out", "admin_note": "Check-out qilinmadi: smena oxirida avtomatik yopildi", "distance_meters": None},
                   {"id": f"auto-out-mcp-{E2}-n-in3", "telegram_id": E2, "action_type": "check_out", "timestamp": z(wk[4], "08:00"),
                    "note": "System Auto Check-Out", "admin_note": "Check-out qilinmadi: smena oxirida avtomatik yopildi", "distance_meters": None}]
                ).raise_for_status()
        r = admin.post("/auth/users", json={"username": MGR, "password": MGR_PW, "display_name": "Mcp Manager", "role": "Manager",
                                            "department": "7CORE"})
        assert r.status_code == 201, r.text

        print("discovery")
        r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        www = r.headers.get("www-authenticate", "")
        check("no token -> 401 with resource_metadata", r.status_code == 401 and "resource_metadata=" in www, (r.status_code, www))
        prm_url = re.search(r'resource_metadata="([^"]+)"', www).group(1)
        prm = httpx.get(prm_url).json()
        check("protected resource = the MCP URL, our issuer first", prm["resource"] == f"{base}/mcp"
              and prm["authorization_servers"] == [base], prm)
        check("root protected-resource path answers too", httpx.get(f"{base}/.well-known/oauth-protected-resource").json() == prm)
        meta = httpx.get(f"{base}/.well-known/oauth-authorization-server").json()
        check("server metadata: issuer, S256, DCR, refresh, iss parameter",
              meta["issuer"] == base and meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"]
              and "refresh_token" in meta["grant_types_supported"] and "none" in meta["token_endpoint_auth_methods_supported"]
              and meta["authorization_response_iss_parameter_supported"] is True, meta)
        check("GET /mcp -> 405", httpx.get(f"{base}/mcp").status_code == 405)
        check("API index is public", httpx.get(f"{base}/api/v1").status_code == 200)
        check("API data needs a token", httpx.get(f"{base}/api/v1/live").status_code == 401)

        print("registration")
        r = httpx.post(f"{base}/oauth/register", json={"redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none"})
        check("foreign redirect refused", r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", r.text)
        r = httpx.post(f"{base}/oauth/register", json={"redirect_uris": [CLAUDE]})
        check("default auth method = client_secret_basic with a secret", r.status_code == 201
              and r.json()["token_endpoint_auth_method"] == "client_secret_basic" and r.json().get("client_secret"), r.text)
        flow = Flow(base)
        check("public client registered", flow.client["client_id"].startswith("scc_") and "client_secret" not in flow.client)

        print("sign-in page")
        r = flow.page()
        check("sign-in page shows the client and where it returns", r.status_code == 200 and "Test Claude" in r.text
              and "claude.ai" in r.text, r.status_code)
        check("page CSP allows the form to return to claude.ai", "form-action 'self' https://claude.ai" in
              r.headers.get("content-security-policy", ""), r.headers.get("content-security-policy"))
        r = flow.page(code_challenge_method="plain")
        loc = parse_qs(urlsplit(r.headers.get("location", "")).query)
        check("no S256 PKCE -> error back to the client", r.status_code == 303 and loc.get("error") == ["invalid_request"]
              and loc.get("state") == ["st-123"], r.headers.get("location"))
        r = flow.page(redirect_uri="https://claude.ai/other")
        check("unregistered redirect -> error page, no redirect", r.status_code == 400 and "location" not in r.headers)
        r = flow.page(client_id="scc_forged.sig")
        check("forged client id -> error page", r.status_code == 400)
        r = flow.sign_in(cfg["ADMIN_USERNAME"], "wrong-password")
        check("wrong password -> the page again with an error", r.status_code == 401 and "gate-err" in r.text, r.status_code)
        r = flow.sign_in(cfg["ADMIN_USERNAME"], cfg["ADMIN_PASSWORD"], action="deny")
        check("cancel -> access_denied", "error=access_denied" in r.headers.get("location", ""), r.headers.get("location"))
        r = flow.sign_in(cfg["ADMIN_USERNAME"], cfg["ADMIN_PASSWORD"])
        loc = parse_qs(urlsplit(r.headers.get("location", "")).query)
        check("sign-in -> back to Claude with code, state and iss", r.status_code == 303
              and r.headers["location"].startswith(CLAUDE) and loc.get("state") == ["st-123"] and loc.get("iss") == [base], r.headers)

        print("tokens")
        code = loc["code"][0]
        r = flow.token(grant_type="authorization_code", code=code, redirect_uri=CLAUDE, code_verifier="x" * 50)
        check("wrong PKCE verifier -> invalid_grant", r.status_code == 400 and r.json()["error"] == "invalid_grant", r.text)
        code = flow.code(cfg["ADMIN_USERNAME"], cfg["ADMIN_PASSWORD"])
        r = flow.token(grant_type="authorization_code", code=code, redirect_uri=CLAUDE, code_verifier=flow.verifier)
        tok = r.json()
        check("code -> access + refresh token", r.status_code == 200 and tok["token_type"] == "Bearer"
              and tok["access_token"].startswith("scat_") and tok["refresh_token"].startswith("scrt_"), r.text)
        check("token response not cached", r.headers.get("cache-control") == "no-store")
        r = flow.token(grant_type="authorization_code", code=code, redirect_uri=CLAUDE, code_verifier=flow.verifier)
        check("a code works once", r.status_code == 400 and r.json()["error"] == "invalid_grant", r.text)
        access = tok["access_token"]

        print("MCP, initialize era (2025-06-18)")
        r = rpc(base, access, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "1"}})
        res = r.json()["result"]
        check("initialize echoes the version, tools capability, instructions", res["protocolVersion"] == "2025-06-18"
              and "tools" in res["capabilities"] and "Tashkent" in res["instructions"], res)
        r = rpc(base, access, "initialize", {"protocolVersion": "2024-01-01", "capabilities": {}})
        check("unknown legacy version -> newest legacy one", r.json()["result"]["protocolVersion"] == "2025-11-25")
        check("notification -> 202", rpc(base, access, "notifications/initialized", mid=None).status_code == 202)
        check("ping", rpc(base, access, "ping").json()["result"] == {})
        tools = rpc(base, access, "tools/list").json()["result"]["tools"]
        names = [t["name"] for t in tools]
        check("8 read-only tools", len(tools) == 8 and all(t["annotations"]["readOnlyHint"] for t in tools), names)
        r = rpc(base, access, "tools/call", {"name": "delete_everything", "arguments": {}}).json()
        check("unknown tool -> -32602", r.get("error", {}).get("code") == -32602, r)
        check("unknown method -> -32601", rpc(base, access, "foo/bar").json()["error"]["code"] == -32601)

        print("tools")
        err, d = tool(base, access, "get_system_info")
        check("system info: rules, groups, statuses", not err and d["timezone"] == "Asia/Tashkent" and "check_in_opens" in d["rules"]
              and d["you"]["role"] == "Super Admin" and "late" in d["day_statuses"], d)
        err, d = tool(base, access, "get_day_attendance", {"date": wk[1].isoformat(), "employee": "Mcp Dayshift"})
        row = d["rows"][0] if not err and d["rows"] else {}
        check("day: E1 came 09:20 on Tuesday -> 20 min late (past the grace, from the start)", row.get("status") == "late"
              and row.get("first_in") == "09:20" and row.get("late_min") == 20 and row.get("plan") == "09:00–18:00", d)
        err, d = tool(base, access, "get_day_attendance", {"date": wk[1].isoformat(), "employee": "@mcp_night"})
        row = d["rows"][0] if not err and d["rows"] else {}
        check("day: night shift checked in after midnight counts for Tuesday, 20 min late", row.get("status") == "late"
              and row.get("first_in") == "00:10" and row.get("late_min") == 20, d)
        err, d = tool(base, access, "get_day_attendance", {"date": wk[2].isoformat(), "department": "7CORE", "status": "absent"})
        check("day: status filter (E1 absent on Wednesday)", not err and any(r["telegram_id"] == E1 for r in d["rows"])
              and all(r["status"] == "absent" for r in d["rows"]), d)
        err, d = tool(base, access, "get_attendance_report", {"date_from": wk[0].isoformat(), "date_to": wk[6].isoformat(),
                                                             "employee": str(E1), "include_days": True})
        e1 = d["by_employee"][0] if not err else {}
        check("report E1: 4 work days, 3 on time, 1 late, 1 absent, 20 late minutes",
              (e1.get("work_days"), e1.get("on_time"), e1.get("late"), e1.get("absent"), e1.get("late_minutes")) == (4, 3, 1, 1, 20), e1)
        check("report E1: average arrival ~09:03, auto check-out 1, day codes", e1.get("average_arrival") in ("09:03", "09:04")
              and e1.get("auto_check_outs") == 1 and e1.get("days", {}).get(wk[1].isoformat()[5:]) == "L 09:20 +20", e1)
        err, d = tool(base, access, "get_attendance_report", {"date_from": wk[0].isoformat(), "date_to": wk[6].isoformat(),
                                                             "employee": str(E2)})
        e2 = d["by_employee"][0] if not err else {}
        check("report E2: average of 23:48, 00:10, 23:52, 23:50 is around midnight (not midday)",
              e2.get("average_arrival") in ("23:54", "23:55", "23:56"), e2)
        err, d = tool(base, access, "list_attendance_marks", {"date_from": wk[0].isoformat(), "date_to": wk[6].isoformat(),
                                                             "department": "HOS", "employee": "Nightshift"})
        src = {(m["date"], m["time"]): m["source"] for m in d.get("marks", [])}
        check("marks: sources face_id / manual / auto_check_out", src.get((wk[0].isoformat(), "23:48")) == "face_id"
              and src.get((wk[3].isoformat(), "23:50")) == "manual" and src.get((wk[4].isoformat(), "08:00")) == "auto_check_out", src)
        err, d = tool(base, access, "list_attendance_marks", {"date_from": wk[0].isoformat(), "date_to": wk[6].isoformat(),
                                                             "employee": str(E1), "only_late": True})
        check("marks: only late check-ins", not err and [m["time"] for m in d["marks"]] == ["09:20"], d)
        err, d = tool(base, access, "list_attendance_marks", {"date_from": wk[0].isoformat(), "date_to": wk[6].isoformat(),
                                                             "employee": str(E1), "source": "forced_check_out"})
        check("marks: forced check-out recognised", not err and len(d["marks"]) == 1 and d["marks"][0]["time"] == "17:00", d)
        err, d = tool(base, access, "list_employees", {"query": "Mcp"})
        by = {e["telegram_id"]: e for e in d.get("employees", [])}
        check("employees: shift and Face ID", by.get(E1, {}).get("shift", {}).get("hours") == "09:00–18:00"
              and by.get(E1, {}).get("face_id", {}).get("checks") == 7 and by.get(E2, {}).get("face_id") == "not set up", by)
        err, d = tool(base, access, "list_employees", {"query": "Mcp", "filter": "no_face_id"})
        check("employees: filter no_face_id", not err and [e["telegram_id"] for e in d["employees"]] == [E2], d)
        err, d = tool(base, access, "get_employee", {"employee": "mcp_day", "month": wk[1].strftime("%Y-%m")})
        check("one employee: profile, month days and marks", not err and d["employee"]["telegram_id"] == E1
              and any(m["time"] == "09:20" for m in d["marks"]) and d["face_id"]["set_up"], d)
        err, d = tool(base, access, "get_employee", {"employee": "Mcp"})
        check("ambiguous name -> error with candidates", err and len(d.get("candidates", [])) == 2, d)
        err, d = tool(base, access, "get_week_schedule", {"week": wk[2].isoformat(), "employee": str(E1)})
        days = d["rows"][0]["days"] if not err else []
        check("week schedule: plan and what happened", len(days) == 7 and days[1]["status"] == "late"
              and days[5]["plan"] == "off", days)
        err, d = tool(base, access, "get_live_overview")
        check("live overview answers", not err and "summary" in d and "on_shift_now" in d, d)
        err, d = tool(base, access, "get_day_attendance", {"date": "2026-99-01"})
        check("bad date -> readable error", err and "YYYY-MM-DD" in d["error"], d)
        err, d = tool(base, access, "get_day_attendance", {"department": "NOPE"})
        check("unknown department -> lists the real ones", err and "7CORE" in d["error"], d)
        err, d = tool(base, access, "get_day_attendance", {"colour": "red"})
        check("unknown argument -> error", err and "colour" in d["error"], d)

        print("MCP, stateless era (2026-07-28)")
        r = modern(base, access, "server/discover")
        res = r.json().get("result", {})
        check("server/discover", r.status_code == 200 and res.get("resultType") == "complete" and "2026-07-28" in res["supportedVersions"]
              and res["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "sevencore-attendance", r.text[:300])
        r = modern(base, access, "tools/list")
        res = r.json().get("result", {})
        check("tools/list with ttlMs and cacheScope", len(res.get("tools", [])) == 8 and res.get("ttlMs") and res.get("cacheScope"), res)
        r = modern(base, access, "tools/call", {"name": "get_system_info", "arguments": {}})
        check("tools/call", r.status_code == 200 and r.json()["result"]["isError"] is False, r.text[:300])
        name = "get_system_info"
        r = modern(base, access, "tools/call", {"name": name, "arguments": {}},
                   **{"Mcp-Name": "=?base64?" + base64.b64encode(name.encode()).decode() + "?="})
        check("base64 Mcp-Name accepted", r.status_code == 200 and "result" in r.json(), r.text[:200])
        r = modern(base, access, "tools/call", {"name": "get_system_info", "arguments": {}}, **{"Mcp-Name": "other"})
        check("Mcp-Name mismatch -> 400 -32020", r.status_code == 400 and r.json()["error"]["code"] == -32020, r.text)
        r = modern(base, access, "tools/list", **{"Mcp-Method": None})
        check("missing Mcp-Method -> 400 -32020", r.status_code == 400 and r.json()["error"]["code"] == -32020, r.text)
        r = modern(base, access, "tools/list", version="2099-01-01")
        err = r.json().get("error", {})
        check("unsupported version -> 400 -32022 with the supported list", r.status_code == 400 and err.get("code") == -32022
              and "2026-07-28" in err.get("data", {}).get("supported", []), r.text)
        r = modern(base, access, "resources/subscribe")
        check("unknown modern method -> 404 -32601", r.status_code == 404 and r.json()["error"]["code"] == -32601, r.text)
        r = rpc(base, access, "tools/list", headers={"Origin": "https://evil.example"})
        check("foreign Origin -> 403", r.status_code == 403)
        r = rpc(base, access, "tools/list", headers={"Origin": "https://claude.ai"})
        check("claude.ai Origin allowed", r.status_code == 200)

        print("REST API")
        h = {"Authorization": f"Bearer {access}"}
        r = httpx.get(f"{base}/api/v1/day", params={"date": wk[1].isoformat(), "employee": str(E1)}, headers=h)
        check("GET /api/v1/day", r.status_code == 200 and r.json()["rows"][0]["late_min"] == 20, r.text[:300])
        r = httpx.get(f"{base}/api/v1/employees/@mcp_night", headers=h)
        check("GET /api/v1/employees/@username", r.status_code == 200 and r.json()["employee"]["telegram_id"] == E2, r.text[:200])
        r = httpx.get(f"{base}/api/v1/marks", params={"limit": "abc"}, headers=h)
        check("bad integer -> 400", r.status_code == 400)
        r = httpx.get(f"{base}/api/v1/employees/nobody-at-all", headers=h)
        check("unknown employee -> 404", r.status_code == 404, r.status_code)
        if api_token:
            r = httpx.get(f"{base}/api/v1/system", headers={"Authorization": f"Bearer {api_token}"})
            check("API_TOKEN works as an admin token", r.status_code == 200 and r.json()["you"]["username"] == "api-token", r.text[:200])
        else:
            print("skip API_TOKEN (not set)")
        r = httpx.get(f"{base}/api/v1/system", headers={"Authorization": "Bearer scat_bad.sig"})
        check("bad token -> 401 invalid_token", r.status_code == 401 and 'error="invalid_token"' in r.headers.get("www-authenticate", ""))

        print("refresh")
        r = flow.token(grant_type="refresh_token", refresh_token=tok["refresh_token"])
        new = r.json()
        check("refresh -> new tokens, rotated", r.status_code == 200 and new["refresh_token"] != tok["refresh_token"], r.text)
        r = flow.token(grant_type="refresh_token", refresh_token=tok["refresh_token"])
        check("old refresh token no longer works", r.status_code == 400 and r.json()["error"] == "invalid_grant", r.text)
        check("new access token works", rpc(base, new["access_token"], "ping").status_code == 200)
        other = Flow(base)
        r = other.token(grant_type="refresh_token", refresh_token=new["refresh_token"])
        check("refresh token bound to its client", r.status_code == 400, r.text)
        secret_flow = Flow(base, method="client_secret_post")
        t2 = secret_flow.tokens(cfg["ADMIN_USERNAME"], cfg["ADMIN_PASSWORD"])
        check("confidential client (client_secret_post) works", t2["access_token"].startswith("scat_"))
        bad = httpx.post(f"{base}/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t2["refresh_token"],
                                                      "client_id": secret_flow.client["client_id"], "client_secret": "nope"})
        check("wrong client secret -> 401 invalid_client", bad.status_code == 401 and bad.json()["error"] == "invalid_client")
        loop = Flow(base, redirect="http://127.0.0.1:33418/callback")
        r = loop.page(redirect_uri="http://127.0.0.1:51999/callback")
        check("loopback redirect matches on any port, with a warning", r.status_code == 200 and "localhost" in r.text, r.status_code)

        print("manager scope")
        mflow = Flow(base)
        mt = mflow.tokens(MGR, MGR_PW)
        err, d = tool(base, mt["access_token"], "list_employees", {"query": "Mcp"})
        ids = [e["telegram_id"] for e in d.get("employees", [])]
        check("manager (7CORE) sees only 7CORE", ids == [E1], ids)
        err, d = tool(base, mt["access_token"], "get_employee", {"employee": str(E2)})
        check("manager cannot open another department's employee", err, d)
        err, d = tool(base, mt["access_token"], "get_system_info")
        check("manager scope stated", "7CORE" in d["you"]["can_see"], d["you"])

        print("revocation")
        conns = admin.get("/api/panel/connections").json()["rows"]
        mine = [c for c in conns if c["username"] == MGR]
        check("panel lists the manager's connection", len(mine) == 1 and mine[0]["client"] == "Test Claude", conns)
        r = admin.delete(f"/api/panel/connections/{mine[0]['id']}")
        check("admin revokes it", r.status_code == 200, r.text)
        r = rpc(base, mt["access_token"], "ping")
        check("revoked -> 401 invalid_token", r.status_code == 401 and "invalid_token" in r.headers.get("www-authenticate", ""))
        r = mflow.token(grant_type="refresh_token", refresh_token=mt["refresh_token"])
        check("revoked refresh -> invalid_grant", r.status_code == 400 and r.json()["error"] == "invalid_grant", r.text)
        mt2 = Flow(base).tokens(MGR, MGR_PW)
        check("manager connects again", rpc(base, mt2["access_token"], "ping").status_code == 200)
        user = next(u for u in admin.get("/auth/users").json()["users"] if u["username"] == MGR)
        admin.patch(f"/auth/users/{user['kind']}/{user['id']}", json={"password": "another-pass-678"})
        check("new password ends existing connections", rpc(base, mt2["access_token"], "ping").status_code == 401)
        r = Flow(base).sign_in(MGR, MGR_PW)
        check("old password no longer signs in", r.status_code == 401)
    finally:
        cleanup()
        left = db.get("/attendance_logs", params={"telegram_id": f"in.({E1},{E2})", "select": "id"}).json()
        print(f"cleanup: {len(left)} test rows left")
    print("\nall passed" if not fails else f"\n{fails} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
