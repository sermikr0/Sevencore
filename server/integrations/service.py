"""Read-only attendance queries behind the REST API (/api/v1) and the MCP server for Claude (/mcp).

The numbers are the panel's own: the same data loading, role scope (a manager sees only their department and
the employees assigned to them) and attendance rules (server/panel/reports.py, server/tma/attendance.py).
Nothing in this module writes to the database.
"""
from __future__ import annotations

import math
from collections import Counter
from datetime import date, datetime, timedelta

from panel import reports as rp
from panel.api import DEPARTMENTS, MAX_RANGE_DAYS, NO_GROUP, ApiError, Panel, name_of, own_times, shift_label
from tma import attendance as att

STATUS_ORDER = ("present", "late", "absent", "pending", "planned", "off", "sick", "vacation", "none")
STATUS_HELP = {
    "present": "came on time",
    "late": "came after the shift start + grace minutes (late minutes count from the shift start)",
    "absent": "had a shift and has not checked in by the shift start + grace minutes (a later check-in makes it late)",
    "pending": "has a shift today and has not checked in yet (the shift may not have started)",
    "planned": "a scheduled shift in the future",
    "off": "day off", "sick": "sick leave", "vacation": "vacation",
    "none": "no shift that day (or before the employee registered)",
}
DAY_CODE = {"present": "P", "late": "L", "absent": "A", "pending": "W", "planned": ".", "off": "O", "sick": "S",
            "vacation": "V", "none": "-"}
SOURCES = ("face_id", "manual", "forced_check_out", "auto_check_out", "other")
EMPLOYEE_FILTERS = ("on_shift", "no_shift", "no_face_id", "late_today", "absent_today", "not_arrived_yet")
MAX_MARKS = 1000
PANEL_ERRORS = {
    "bad_date": "Dates are written as YYYY-MM-DD.",
    "bad_month": "Months are written as YYYY-MM.",
    "range_too_long": f"A date range can cover at most {MAX_RANGE_DAYS} days.",
    "not_found": "Employee not found, or outside your access.",
    "forbidden": "Your account has no access to this.",
}


class QueryError(Exception):
    """A problem with the question itself (bad date, unknown employee). The message is shown to the caller."""

    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


class Params:
    """The two request attributes the panel's handlers read, so their logic is reused as is."""

    def __init__(self, query: dict | None = None, path: dict | None = None):
        self.query_params = {k: str(v) for k, v in (query or {}).items() if v not in (None, "")}
        self.path_params = path or {}


def mean_clock(times: list[str]) -> str | None:
    """Average time of day on a 24 h circle, so 23:50 and 00:10 average to 00:00 (not 12:00)."""
    mins = [int(t[:2]) * 60 + int(t[3:5]) for t in times if t]
    if not mins:
        return None
    x = sum(math.cos(m / 1440 * 2 * math.pi) for m in mins)
    y = sum(math.sin(m / 1440 * 2 * math.pi) for m in mins)
    if math.hypot(x, y) < 1e-6:
        return None
    m = round(math.atan2(y, x) / (2 * math.pi) * 1440) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def hours(minutes_: int | None) -> float:
    return round((minutes_ or 0) / 60, 1)


def clean(d: dict) -> dict:
    """Drop empty fields so long lists stay short."""
    return {k: v for k, v in d.items() if v is not None and v is not False and v != "" and v != []}


def flag(value) -> bool:
    return value is True or str(value).strip().lower() in ("1", "true", "yes", "on")


class Service:
    def __init__(self, panel: Panel, data, miniapp, env: dict):
        self.panel, self.data, self.miniapp = panel, data, miniapp
        self.rules = panel.rules
        self.auto_close = env.get("AUTO_CLOSE", "1") == "1"

    # ------------------------------------------------------------ helpers

    def now(self) -> datetime:
        return self.panel.now()

    def local(self, iso) -> datetime:
        return att.parse_ts(str(iso)).astimezone(self.rules.tz)

    def stamp(self, iso, today: date | None = None) -> str | None:
        """HH:MM for today, YYYY-MM-DD HH:MM otherwise (company time zone)."""
        if not iso:
            return None
        dt = self.local(iso)
        return dt.strftime("%H:%M") if dt.date() == (today or self.now().date()) else dt.strftime("%Y-%m-%d %H:%M")

    async def call(self, fn, params: Params, user: dict):
        try:
            return await fn(params, user)
        except ApiError as exc:
            raise QueryError(PANEL_ERRORS.get(exc.code, exc.code), 404 if exc.status == 404 else 400) from None

    def day(self, value, default: date | None = None) -> date:
        text = str(value or "").strip().lower()
        today = self.now().date()
        if not text:
            if default is None:
                raise QueryError("A date is required (YYYY-MM-DD).")
            return default
        if text in ("today", "bugun", "сегодня"):
            return today
        if text in ("yesterday", "kecha", "вчера"):
            return today - timedelta(days=1)
        if text in ("tomorrow", "ertaga", "завтра"):
            return today + timedelta(days=1)
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            raise QueryError(PANEL_ERRORS["bad_date"]) from None

    async def filters(self, department, shift_group) -> tuple[str | None, str | None]:
        dept = None
        if department:
            dept = str(department).strip().upper()
            if dept not in DEPARTMENTS:
                raise QueryError(f"Unknown department {department!r}. Departments: {', '.join(DEPARTMENTS)}.")
        group = None
        if shift_group:
            groups = await self.panel.groups()
            text = " ".join(str(shift_group).split())
            if text.lower() in ("none", "no group", "no_group", "guruhsiz"):
                group = NO_GROUP
            else:
                group = next((g for g in groups if g.lower() == text.lower()), None)
                if not group:
                    raise QueryError(f"Unknown shift group {shift_group!r}. Groups: {', '.join(groups)}, or 'none'.")
        return dept, group

    def brief(self, e: dict) -> dict:
        return clean({"name": name_of(e), "username": e.get("username"), "telegram_id": int(e["telegram_id"]),
                      "department": e.get("department"), "shift_group": self.panel.group_of(e)})

    @staticmethod
    def lite(row: dict) -> dict:
        """Person fields of a row the panel already built (emp_brief)."""
        return clean({"name": row.get("name"), "username": row.get("username"), "telegram_id": row.get("telegram_id"),
                      "department": row.get("department"), "shift_group": row.get("group")})

    def shift_of(self, e: dict) -> dict | None:
        if not att.is_assigned(e):
            return None
        days = sorted(att.parse_days(e.get("shift_days")), key=att.DAYS.index)
        own = {d: f"{v['start']}–{v['end']}" for d, v in own_times(e).items()}
        return clean({"hours": shift_label(e), "work_days": days, "own_hours_on": own or None})

    @staticmethod
    def plan_text(day: dict) -> str:
        if day.get("plan") == "scheduled" and day.get("start"):
            return f"{day['start']}–{day['end']}"
        return day.get("plan") or "none"

    @staticmethod
    def day_code(day: dict) -> str:
        code = DAY_CODE.get(day["status"], "?")
        if day["status"] in ("present", "late") and day.get("first_in"):
            code += " " + day["first_in"]
            if day["status"] == "late":
                code += f" +{day.get('late_min', 0)}"
        return code

    @staticmethod
    def source_of(mark: dict) -> str:
        note = mark.get("admin_note") or ""
        if mark.get("auto"):
            return "auto_check_out"
        if note.startswith("Majburiy"):
            return "forced_check_out"
        if note:
            return "manual"
        if mark.get("face") or "Face ID" in (mark.get("note") or ""):
            return "face_id"
        return "other"

    def face_of(self, face: dict | None, today: date) -> dict | str:
        if not face:
            return "not set up"
        return {"set_up": True, **clean({
            "enrolled_on": self.local(face["enrolled_at"]).date().isoformat() if face.get("enrolled_at") else None,
            "checks": face.get("checks"), "last_match_score": face.get("last_score"),
            "last_used": self.stamp(face.get("last_used_at"), today)})}

    def joined(self, e: dict) -> str | None:
        try:
            return self.local(e["created_at"]).date().isoformat() if e.get("created_at") else None
        except ValueError:
            return None

    async def resolve(self, user: dict, text) -> dict:
        """One employee from a Telegram ID, @username or name (within the caller's access)."""
        text = " ".join(str(text or "").split())
        if not text:
            raise QueryError("Name an employee: full name, @username or Telegram ID.")
        emps = await self.panel.scoped(user)
        if text.isdigit():
            hit = [e for e in emps if str(e["telegram_id"]) == text]
        elif text.startswith("@"):
            hit = [e for e in emps if (e.get("username") or "").lower() == text[1:].lower()]
        else:
            low = text.lower()
            hit = [e for e in emps if name_of(e).lower() == low or (e.get("username") or "").lower() == low] or \
                  [e for e in emps if low in name_of(e).lower()]
        if not hit:
            raise QueryError(f"No employee matches {text!r}, or the person is outside your access.", 404)
        if len(hit) > 1:
            raise QueryError(f"{len(hit)} employees match {text!r}. Ask again with the full name, @username or Telegram ID.",
                             409, candidates=[self.brief(e) for e in hit[:25]])
        return hit[0]

    def period_days(self, month, date_from, date_to) -> list[date]:
        if date_from or date_to:
            first = self.day(date_from or date_to)
            last = self.day(date_to or date_from)
            if last < first:
                first, last = last, first
            if (last - first).days > MAX_RANGE_DAYS:
                raise QueryError(PANEL_ERRORS["range_too_long"])
            return [first + timedelta(days=i) for i in range((last - first).days + 1)]
        text = str(month or "").strip() or self.now().strftime("%Y-%m")
        try:
            y, m = map(int, text.split("-")[:2])
            return rp.month_days(y, m)
        except ValueError:
            raise QueryError(PANEL_ERRORS["bad_month"]) from None

    def totals_of(self, p: dict) -> dict:
        t = p["totals"]
        arrivals = [d["first_in"] for d in p["days"] if d["status"] in ("present", "late") and d.get("first_in")]
        return {"work_days": t["work_days"], "on_time": t["on_time"], "late": t["late"], "absent": t["absent"],
                "off": t["off"], "sick": t["sick"], "vacation": t["vacation"], "still_planned": t["planned"],
                "worked_hours": hours(t["worked_min"]), "late_minutes": t["late_min"], "average_arrival": mean_clock(arrivals),
                "attendance_rate_percent": round(t["rate"] * 100, 1) if t["rate"] is not None else None,
                "auto_check_outs": t["auto_out"], "no_check_out": t["missing_out"]}

    # ------------------------------------------------------------ queries

    async def system_info(self, user: dict) -> dict:
        r, bot, policy = self.rules, self.miniapp.bot, self.miniapp.policy
        now = self.now()
        groups = await self.panel.groups()
        emps = await self.panel.scoped(user)
        faces = await self.data.faces()
        by_dept = Counter(e.get("department") or "-" for e in emps)
        by_group = Counter(self.panel.group_of(e) or "none" for e in emps)
        assigned = sum(1 for e in emps if att.is_assigned(e))
        enrolled = sum(1 for e in emps if int(e["telegram_id"]) in faces)
        admin = user.get("kind") == "admin"
        return {
            "company": "Sevencore", "now": now.isoformat(timespec="seconds"), "today": now.date().isoformat(),
            "weekday": now.strftime("%A"), "timezone": r.tz.key,
            "you": {"name": user.get("display_name"), "username": user.get("username"), "role": user.get("role"),
                    "can_see": "all employees" if admin else
                    f"department {user.get('department')} and the employees assigned to you"},
            "employees": {"total": len(emps), "with_shift": assigned, "without_shift": len(emps) - assigned,
                          "with_face_id": enrolled, "without_face_id": len(emps) - enrolled,
                          "by_department": dict(by_dept), "by_shift_group": dict(by_group)},
            "departments": list(DEPARTMENTS), "shift_groups": groups,
            "rules": {
                "check_in_opens": f"{r.early_min} min before the shift start",
                "check_in_closes": (f"{r.late_max_min} min after the shift start; later a manager adds the mark in the panel"
                                    if r.late_max_min >= 0 else "at the shift end (late arrivals check in themselves)"),
                "late_after": (f"{r.late_grace_min} min after the shift start; the late minutes then count from the "
                               "shift start (arriving 30 min after the start = 30 min late)"),
                "check_out_opens": (f"{r.checkout_early_min} min before the shift end" if r.checkout_early_min
                                    else "at the shift end"),
                "check_out_stays_open": f"{r.checkout_window_min} min after the shift end",
                "missed_check_out": ("closed automatically at the shift end (auto check-out); worked time then equals the plan"
                                     if self.auto_close else "left open"),
                "min_gap_between_marks": f"{r.min_gap_min} min",
                "night_shifts": "a shift that crosses midnight belongs to the day it starts",
                "location": {"office": {"lat": r.lat, "lng": r.lng}, "radius_m": r.radius_m,
                             "gps_allowance_m": r.accuracy_allowance_m, "check_out_also_needs_office": r.checkout_geofence},
                "face_id": {"match_threshold": policy.threshold, "head_turn_liveness": policy.liveness},
                "registration": ("needs the employee passkey" if self.miniapp.require_passkey
                                 else "open: name, department and Face ID in the Telegram bot"),
            },
            "telegram_bot": clean({"state": bot.state if bot else "not configured", "username": bot.username if bot else None,
                                   "mini_app_url": (bot.app_url + "/") if bot and bot.app_url else None}),
            "day_statuses": STATUS_HELP,
        }

    async def live_overview(self, user: dict, department=None, shift_group=None) -> dict:
        dept, group = await self.filters(department, shift_group)
        d = await self.call(self.panel.overview, Params({"dept": dept, "group": group}), user)
        now = self.now()
        today = now.date()
        k = d["kpi"]

        def waiting(status: str) -> list[dict]:
            return [clean({**self.lite(w), "shift": self.plan_text(w)}) for w in d["waiting"] if w["status"] == status]

        return {
            "now": now.isoformat(timespec="seconds"), "date": today.isoformat(), "employees_in_view": d["employees"],
            "summary": {"on_shift_now": k["on_duty"], "arrived_today": k["arrived"], "late_today": k["late"],
                        "absent_today": k["absent"], "not_arrived_yet": k["expected"],
                        "day_off_sick_or_vacation": k["away"], "auto_check_outs_last_7_days": k["auto_out_7d"]},
            "on_shift_now": [clean({**self.lite(x), "since": self.stamp(x["since"], today), "late_min": x["late_min"] or None,
                                    "shift_ends": self.stamp(x["ends"], today)}) for x in d["on_duty"]],
            "absent_today": waiting("absent"),
            "not_arrived_yet": waiting("pending"),
            "marks_today": [clean({"time": self.stamp(f["at"], today), **self.lite(f), "action": f["action"],
                                   "late_min": f["late_min"] or None, "distance_m": f.get("distance_m"),
                                   "source": "auto_check_out" if f["auto"] else "manual" if f["manual"] else "face_id"})
                            for f in d["feed"]],
            "last_7_days": [{"date": x["date"], "on_time": x["present"], "late": x["late"], "absent": x["absent"]} for x in d["week"]],
        }

    async def day_attendance(self, user: dict, date=None, department=None, shift_group=None, status=None,
                             employee=None) -> dict:
        dept, group = await self.filters(department, shift_group)
        now = self.now()
        day = self.day(date, now.date())
        wanted = [s.strip().lower() for s in str(status or "").split(",") if s.strip()]
        bad = [s for s in wanted if s not in STATUS_ORDER]
        if bad:
            raise QueryError(f"Unknown status {', '.join(bad)}. Statuses: {', '.join(STATUS_ORDER)}.")
        emps = await self.panel.scoped(user, dept, None, group)
        if employee:
            one = await self.resolve(user, employee)
            emps = [e for e in emps if e["telegram_id"] == one["telegram_id"]]
        eds = await self.panel.load(emps, day, day)
        rows = []
        for e in emps:
            p = rp.period(eds[int(e["telegram_id"])], [day], self.rules, now)
            x = p["days"][0]
            rows.append(clean({**self.brief(e), "status": x["status"], "plan": self.plan_text(x), "first_in": x.get("first_in"),
                               "last_out": x.get("last_out"), "late_min": x.get("late_min") or None,
                               "worked_hours": hours(x["worked_min"]) if x.get("worked_min") else None,
                               "on_shift_now": x.get("ongoing"), "auto_check_out": x.get("auto_out"),
                               "no_check_out": x.get("missing_out"), "outside_plan": x.get("extra")}))
        counts = Counter(r["status"] for r in rows)
        if wanted:
            rows = [r for r in rows if r["status"] in wanted]
        rows.sort(key=lambda r: (STATUS_ORDER.index(r["status"]), r.get("first_in") or r.get("plan") or "", r["name"]))
        return {"date": day.isoformat(), "weekday": day.strftime("%A"), "employees": len(emps),
                "counts": {s: counts[s] for s in STATUS_ORDER if counts[s]}, "rows": rows}

    async def attendance_marks(self, user: dict, date_from=None, date_to=None, employee=None, department=None,
                               shift_group=None, action=None, only_late=False, source=None, limit=300) -> dict:
        dept, group = await self.filters(department, shift_group)
        today = self.now().date()
        first = self.day(date_from, today)
        last = self.day(date_to, first if date_from else today)
        q = {"from": first.isoformat(), "to": last.isoformat(), "dept": dept, "group": group}
        if employee:
            q["tg"] = (await self.resolve(user, employee))["telegram_id"]
        if action:
            if action not in ("check_in", "check_out"):
                raise QueryError("action is check_in or check_out.")
            q["action"] = action
        if source and source not in SOURCES:
            raise QueryError(f"source is one of: {', '.join(SOURCES)}.")
        try:
            limit = max(1, min(int(limit or 300), MAX_MARKS))
        except (TypeError, ValueError):
            raise QueryError("limit is a number.") from None
        rows, first, last = await self.call(self.panel.mark_rows, Params(q), user)
        out = []
        for r in rows:
            src = self.source_of(r)
            if (flag(only_late) and not (r["action"] == "check_in" and r["late_min"])) or (source and src != source):
                continue
            at = self.local(r["at"])
            out.append(clean({"date": at.date().isoformat(), "time": at.strftime("%H:%M"), **self.lite(r), "action": r["action"],
                              "late_min": r["late_min"] or None,
                              "session_hours": hours(r["duration_min"]) if r.get("duration_min") is not None else None,
                              "distance_m": r.get("distance_m"), "source": src, "note": r.get("admin_note")}))
        by_source = Counter(m["source"] for m in out)
        return {"from": first.isoformat(), "to": last.isoformat(), "order": "newest first", "total": len(out),
                "returned": min(len(out), limit),
                "summary": {"check_ins": sum(1 for m in out if m["action"] == "check_in"),
                            "check_outs": sum(1 for m in out if m["action"] == "check_out"),
                            "late_check_ins": sum(1 for m in out if m.get("late_min")), "by_source": dict(by_source)},
                "marks": out[:limit],
                **({"truncated": f"Only the newest {limit} of {len(out)} marks are listed; narrow the range or raise the limit."}
                   if len(out) > limit else {})}

    async def attendance_report(self, user: dict, month=None, date_from=None, date_to=None, department=None,
                                shift_group=None, employee=None, include_days=False) -> dict:
        dept, group = await self.filters(department, shift_group)
        days = self.period_days(month, date_from, date_to)
        now = self.now()
        emps = await self.panel.scoped(user, dept, None, group)
        if employee:
            one = await self.resolve(user, employee)
            emps = [e for e in emps if e["telegram_id"] == one["telegram_id"]]
        eds = await self.panel.load(emps, days[0], days[-1])
        rows, periods = [], []
        for e in emps:
            p = rp.period(eds[int(e["telegram_id"])], days, self.rules, now)
            periods.append(p)
            row = {**self.brief(e), "shift": shift_label(e), **self.totals_of(p)}
            if flag(include_days):
                row["days"] = {d["date"][5:]: self.day_code(d) for d in p["days"]}
            rows.append(clean(row))
        keys = ("work_days", "on_time", "late", "absent", "off", "sick", "vacation", "still_planned", "late_minutes",
                "auto_check_outs", "no_check_out")
        total = {k: sum(r.get(k, 0) or 0 for r in rows) for k in keys}
        total["worked_hours"] = round(sum(r.get("worked_hours", 0) or 0 for r in rows), 1)
        decided = total["work_days"] + total["absent"]
        total["attendance_rate_percent"] = round(total["work_days"] / decided * 100, 1) if decided else None
        daily = []
        for i, d in enumerate(days):
            st = Counter(p["days"][i]["status"] for p in periods)
            daily.append({"date": d.isoformat(), "came": st["present"] + st["late"], "late": st["late"], "absent": st["absent"]})
        most_late = sorted((r for r in rows if r.get("late_minutes")), key=lambda r: -r["late_minutes"])[:5]
        out = {"from": days[0].isoformat(), "to": days[-1].isoformat(), "employees": len(rows), "totals": total,
               "most_late": [{"name": r["name"], "late_times": r["late"], "late_minutes": r["late_minutes"]} for r in most_late],
               "by_employee": sorted(rows, key=lambda r: r["name"]), "by_day": daily}
        if flag(include_days):
            out["day_codes"] = ("P on time (arrival time) · L late (arrival time, +minutes) · A absent · W not arrived yet · "
                                ". planned · O day off · S sick · V vacation · - no shift")
        return out

    async def employees(self, user: dict, department=None, shift_group=None, query=None, filter=None) -> dict:
        dept, group = await self.filters(department, shift_group)
        if filter and filter not in EMPLOYEE_FILTERS:
            raise QueryError(f"filter is one of: {', '.join(EMPLOYEE_FILTERS)}.")
        now = self.now()
        today = now.date()
        emps = await self.panel.scoped(user, dept, query, group)
        eds = await self.panel.load(emps, today, today)
        faces = await self.data.faces()
        by_mgr = {}
        if user.get("kind") == "admin":
            for mg in await self.data.managers():
                for tg in mg.get("assigned_employee_ids") or []:
                    if str(tg).lstrip("-").isdigit():
                        by_mgr[int(tg)] = mg.get("full_name") or mg.get("username")
        rows = []
        for e in emps:
            tg = int(e["telegram_id"])
            p = rp.period(eds[tg], [today], self.rules, now)
            x = p["days"][0]
            on = next((s for s in p["sessions"] if s.ongoing), None)
            face = faces.get(tg)
            row = clean({**self.brief(e), "shift": self.shift_of(e) or "not assigned", "registered_on": self.joined(e),
                         "face_id": self.face_of(face, today),
                         "today": clean({"status": x["status"], "plan": self.plan_text(x), "first_in": x.get("first_in"),
                                         "late_min": x.get("late_min") or None}),
                         "on_shift_since": self.stamp(on.start.isoformat(), today) if on else None,
                         "manager": by_mgr.get(tg)})
            keep = {None: True, "on_shift": bool(on), "no_shift": not att.is_assigned(e), "no_face_id": not face,
                    "late_today": x["status"] == "late", "absent_today": x["status"] == "absent",
                    "not_arrived_yet": x["status"] == "pending"}[filter]
            if keep:
                rows.append(row)
        return {"date": today.isoformat(), "count": len(rows), "employees": rows}

    async def employee(self, user: dict, employee=None, month=None) -> dict:
        e = await self.resolve(user, employee)
        tg = int(e["telegram_id"])
        d = await self.call(self.panel.employee, Params({"month": month}, {"tg": tg}), user)
        face = d.get("face")
        today = self.now().date()
        p = {"days": d["days"], "totals": d["totals"]}
        return {
            "employee": clean({**self.brief(e), "first_name": e.get("first_name"), "last_name": e.get("last_name"),
                               "registered_on": self.joined(e), "shift": self.shift_of(e) or "not assigned"}),
            "face_id": self.face_of(face, today),
            "on_shift_since": self.stamp(d["on_duty"]["since"], today) if d.get("on_duty") else None,
            "month": d["month"],
            "totals": self.totals_of(p),
            "days": [clean({"date": x["date"], "status": x["status"], "plan": self.plan_text(x), "first_in": x.get("first_in"),
                            "last_out": x.get("last_out"), "late_min": x.get("late_min") or None,
                            "worked_hours": hours(x["worked_min"]) if x.get("worked_min") else None,
                            "auto_check_out": x.get("auto_out"), "on_shift_now": x.get("ongoing")}) for x in d["days"]],
            "marks": [clean({"date": self.local(m["at"]).date().isoformat(), "time": self.local(m["at"]).strftime("%H:%M"),
                             "action": m["action"], "late_min": m.get("late_min") or None,
                             "session_hours": hours(m["duration_min"]) if m.get("duration_min") is not None else None,
                             "distance_m": m.get("distance_m"), "source": self.source_of(m), "note": m.get("admin_note")})
                      for m in d["marks"]],
        }

    async def week_schedule(self, user: dict, week=None, department=None, shift_group=None, employee=None) -> dict:
        dept, group = await self.filters(department, shift_group)
        day = self.day(week, self.now().date())
        one = await self.resolve(user, employee) if employee else None
        d = await self.call(self.panel.schedule, Params({"week": day.isoformat(), "dept": dept, "group": group}), user)
        rows = []
        for r in d["rows"]:
            if one and r["telegram_id"] != one["telegram_id"]:
                continue
            rows.append(clean({
                **self.lite(r), "shift": r["shift"] or "not assigned",
                "own_hours_on": {k: f"{v['start']}–{v['end']}" for k, v in (r.get("times") or {}).items()} or None,
                "planned_hours": hours(r["totals"]["planned_min"]), "worked_hours": hours(r["totals"]["worked_min"]),
                "days": [clean({"date": c["date"], "plan": self.plan_text(c), "changed_in_schedule": c.get("override"),
                                "note": c.get("note"), "status": c["status"], "first_in": c.get("first_in"),
                                "late_min": c.get("late_min") or None}) for c in r["cells"]]}))
        return {"week_from": d["days"][0], "week_to": d["days"][-1], "today": d["today"], "employees": len(rows), "rows": rows}


# ------------------------------------------------------------------ the tools (MCP) / endpoints (REST)

STR = {"type": "string"}
DEPT = {"type": "string", "description": f"Department: {', '.join(DEPARTMENTS)}. Leave out for all you can see."}
GROUP = {"type": "string", "description": "Shift group name (see get_system_info), or 'none' for people without a group."}
WHO = {"type": "string", "description": "Employee: full or partial name, @username or Telegram ID."}

TOOLS = [
    {"name": "get_system_info", "path": "system", "method": "system_info",
     "title": "System info and rules",
     "description": "Company time zone and today's date, the attendance rules in force (check-in/check-out windows, late "
                    "threshold, office radius, Face ID), departments, shift groups, employee counts, the Telegram bot, "
                    "and what each day status means. Call this first when unsure about rules or names.",
     "schema": {"type": "object", "properties": {}}},
    {"name": "get_live_overview", "path": "live", "method": "live_overview",
     "title": "Live overview (today)",
     "description": "Right now: who is on shift and since when, today's arrivals, who is late, who is absent, who has not "
                    "arrived yet, today's check-ins/check-outs, and the last 7 days in numbers.",
     "schema": {"type": "object", "properties": {"department": DEPT, "shift_group": GROUP}}},
    {"name": "get_day_attendance", "path": "day", "method": "day_attendance",
     "title": "Attendance for one day",
     "description": "Every employee's status on one date: plan (shift hours or off/sick/vacation), first check-in, last "
                    "check-out, late minutes, worked hours. Use it for 'who came when / who was late / who did not come'.",
     "schema": {"type": "object", "properties": {
         "date": {"type": "string", "description": "YYYY-MM-DD, or today / yesterday. Default today."},
         "status": {"type": "string", "description": "Only these statuses, comma separated: " + ", ".join(STATUS_ORDER)},
         "employee": WHO, "department": DEPT, "shift_group": GROUP}}},
    {"name": "list_attendance_marks", "path": "marks", "method": "attendance_marks",
     "title": "Check-in / check-out log",
     "description": "Individual check-in and check-out marks in a date range (newest first): time, employee, late "
                    "minutes, session length, distance from the office, and source (face_id, manual, forced_check_out, "
                    "auto_check_out). At most 62 days.",
     "schema": {"type": "object", "properties": {
         "date_from": {"type": "string", "description": "YYYY-MM-DD. Default today."},
         "date_to": {"type": "string", "description": "YYYY-MM-DD. Default = date_from."},
         "employee": WHO, "department": DEPT, "shift_group": GROUP,
         "action": {"type": "string", "enum": ["check_in", "check_out"]},
         "only_late": {"type": "boolean", "description": "Only late check-ins."},
         "source": {"type": "string", "enum": list(SOURCES)},
         "limit": {"type": "integer", "minimum": 1, "maximum": MAX_MARKS, "description": "Default 300."}}}},
    {"name": "get_attendance_report", "path": "report", "method": "attendance_report",
     "title": "Attendance report",
     "description": "Report for a month or a date range (up to 62 days): per employee work days, on time, late, absent, "
                    "days off, worked hours, late minutes, average arrival, attendance rate, auto check-outs; totals, the "
                    "most late people and day-by-day counts. include_days adds a compact status code per day.",
     "schema": {"type": "object", "properties": {
         "month": {"type": "string", "description": "YYYY-MM. Default this month. Ignored when date_from/date_to are set."},
         "date_from": STR, "date_to": STR, "employee": WHO, "department": DEPT, "shift_group": GROUP,
         "include_days": {"type": "boolean", "description": "Add a per-day status code for every employee."}}}},
    {"name": "list_employees", "path": "employees", "method": "employees",
     "title": "Employees",
     "description": "Employees with department, shift group, shift hours and work days, Face ID enrolment, today's status "
                    "and whether they are on shift now. Filter: " + ", ".join(EMPLOYEE_FILTERS) + ".",
     "schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Part of a name, @username or Telegram ID."},
         "filter": {"type": "string", "enum": list(EMPLOYEE_FILTERS)}, "department": DEPT, "shift_group": GROUP}}},
    {"name": "get_employee", "path": "employee", "method": "employee",
     "title": "One employee in detail",
     "description": "One employee for a month: profile, shift, Face ID details, totals, every day's status and every "
                    "check-in/check-out mark.",
     "schema": {"type": "object", "properties": {
         "employee": WHO, "month": {"type": "string", "description": "YYYY-MM. Default this month."}},
                "required": ["employee"]}},
    {"name": "get_week_schedule", "path": "schedule", "method": "week_schedule",
     "title": "Weekly schedule",
     "description": "The planned week (Monday to Sunday) per employee: shift hours or off/sick/vacation per day, days "
                    "changed in the schedule, and what really happened on past days.",
     "schema": {"type": "object", "properties": {
         "week": {"type": "string", "description": "Any date in the week, YYYY-MM-DD. Default this week."},
         "employee": WHO, "department": DEPT, "shift_group": GROUP}}},
]
TOOL_BY_NAME = {t["name"]: t for t in TOOLS}

INSTRUCTIONS = (
    "Sevencore attendance system (Tashkent, Asia/Tashkent time). Employees check in and out with Face ID in a Telegram "
    "Mini App, inside the office area. All tools are read-only. Times are local (Asia/Tashkent). A night shift that "
    "crosses midnight belongs to the day it starts. 'late' means the check-in came after the shift start plus the grace "
    "minutes; the late minutes then count from the shift start. An auto check-out (source auto_check_out) "
    "means the person did not check out and the system closed the shift at its planned end, so worked hours for that "
    "day equal the plan. Managers only see their department. "
    "Use get_system_info for the rules and names, get_live_overview for right now, get_day_attendance for a given day, "
    "get_attendance_report for months and ranges, list_attendance_marks for individual marks.")


async def run(service: Service, user: dict, name: str, args: dict) -> dict:
    tool = TOOL_BY_NAME[name]
    props = tool["schema"].get("properties", {})
    unknown = [k for k in args if k not in props]
    if unknown:
        raise QueryError(f"Unknown argument(s): {', '.join(unknown)}. Allowed: {', '.join(props) or 'none'}.")
    for key in tool["schema"].get("required", []):
        if args.get(key) in (None, ""):
            raise QueryError(f"{key} is required.")
    return await getattr(service, tool["method"])(user, **args)
