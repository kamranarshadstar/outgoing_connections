"""Web UI (web-ui): manage Routing Rules and inspect the routing catalog.

Server-rendered FastAPI + Jinja2, no JavaScript framework and no external
assets. Single admin account (UI_USERNAME / UI_PASSWORD from .env), signed
session cookie, CSRF token on every form, login throttling, strict CSP.

Pages: Dashboard (health, per-ISP counts, export + GeoIP status, Apply now,
Check GeoIP now), Routing Rules (CRUD, enable/disable), Destinations (search,
detail with "why this ISP", set category), Rule tester.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import psycopg
from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from starlette.middleware.sessions import SessionMiddleware

from routing_common.config import database_dsn, env_bool, env_float, env_int, env_str
from routing_common.geo import LocalDatabases
from routing_common.resolver import PRECEDENCE, Rule, RuleSet, validate_rule
from routing_common.runtime import setup_logging

log = setup_logging("web-ui")

APP_DIR = Path(__file__).resolve().parent
USERNAME = env_str("UI_USERNAME", "admin")
PASSWORD = env_str("UI_PASSWORD", "")
SESSION_SECRET = env_str("UI_SESSION_SECRET", "")
COOKIE_SECURE = env_bool("UI_COOKIE_SECURE", False)
SESSION_HOURS = env_float("UI_SESSION_HOURS", 8)
EXPORT_DIR = Path(env_str("EXPORT_DIR", "/exports"))
GEOIP_DIR = Path(env_str("GEOIP_DIR", "/data/geoip"))
GEOIP_SOURCES_FILE = Path(env_str("GEOIP_SOURCES_FILE", "/config/geoip-sources.json"))
GEOIP_TRIGGER_FILE = Path(env_str("GEOIP_TRIGGER_FILE", "/control/geoip-update-request"))
GEOIP_PROGRESS_FILE = Path(env_str("GEOIP_PROGRESS_FILE", str(GEOIP_TRIGGER_FILE.parent / "geoip-progress.json")))
GEOIP_RESULT_SHOW_SECONDS = 600  # keep a finished manual check's result on the dashboard this long
DEFAULT_ISP = env_str("DEFAULT_ISP", "")
EXPORT_INTERVAL = env_float("EXPORT_INTERVAL_SECONDS", 60)
PAGE_SIZE = env_int("UI_PAGE_SIZE", 50)
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 300

ISP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CATEGORY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
EXPORT_FILE_RE = re.compile(r"^(routes\.json|routes\.csv|status\.json|isp/[A-Za-z0-9._-]+\.txt)$")
MATCH_HELP = {
    "ip": "IP address or CIDR, e.g. 203.0.113.7 or 198.51.100.0/24",
    "domain": "Domain; also matches its sub-domains, e.g. example.com",
    "asn": "AS number, e.g. 15169 or AS15169",
    "org": "Case-insensitive part of the organisation name, e.g. Google",
    "category": "Category set on destinations, e.g. streaming",
    "country": "2-letter ISO country code, e.g. DE",
    "default": "Matches everything; value is always *",
}

if len(PASSWORD) < 8:
    raise SystemExit("UI_PASSWORD must be set and at least 8 characters (see .env)")
if len(SESSION_SECRET) < 32:
    raise SystemExit("UI_SESSION_SECRET must be set and at least 32 characters (see .env)")

app = FastAPI(title="ISP Routing", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, session_cookie="isp_routing_session",
                   max_age=int(SESSION_HOURS * 3600), same_site="strict", https_only=COOKIE_SECURE)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")
geo_dbs = LocalDatabases(GEOIP_DIR)
_failures: dict[str, list[float]] = defaultdict(list)


# ------------------------------------------------------------ plumbing -----
class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_redirect(request: Request, _exc: LoginRequired):
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


def db():
    return psycopg.connect(database_dsn(), autocommit=True, row_factory=dict_row, connect_timeout=5)


def require_user(request: Request) -> str:
    user = request.session.get("user")
    if not user:
        raise LoginRequired()
    return user


def check_csrf(request: Request, token: str) -> None:
    expected = request.session.get("csrf", "")
    if not (expected and token and hmac.compare_digest(expected, token)):
        raise LoginRequired()  # stale/forged form: force a fresh session


def flash(request: Request, message: str, level: str = "ok") -> None:
    request.session.setdefault("flash", []).append([level, message])


LIVE_PAGES = {"dashboard", "rules", "destinations", "destination"}


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    page = name.split(".")[0]
    if page in LIVE_PAGES and request.session.get("user") and status_code == 200:
        try:
            with db() as conn:
                ctx["live_token"] = live_token(conn)
        except psycopg.Error:
            pass
    ctx.update(request=request, user=request.session.get("user"), csrf=request.session.get("csrf", ""),
               messages=request.session.pop("flash", []), nav=name.split(".")[0])
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def safe_next(target: str | None) -> str:
    return target if target and target.startswith("/") and not target.startswith("//") else "/"


def ago(value) -> str:
    if value is None:
        return "never"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(value, timezone.utc)
    secs = (datetime.now(timezone.utc) - value).total_seconds()
    if secs < 0:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago"
    return f"{int(secs)}s ago"


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


templates.env.filters["ago"] = ago
templates.env.globals.update(PRECEDENCE=PRECEDENCE, MATCH_HELP=MATCH_HELP)


def load_ruleset(conn) -> RuleSet:
    rows = conn.execute("SELECT id, match_type, match_value, target_isp, priority "
                        "FROM routing_rules WHERE enabled ORDER BY id").fetchall()
    return RuleSet.build([Rule(**r) for r in rows], fallback_isp=DEFAULT_ISP or None)


def known_isps(conn) -> list[str]:
    rows = conn.execute("SELECT target_isp FROM routing_rules UNION "
                        "SELECT DISTINCT target_isp FROM destination_routes WHERE target_isp IS NOT NULL "
                        "ORDER BY 1").fetchall()
    return [r["target_isp"] for r in rows]


# ---------------------------------------------------------------- auth -----
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/"):
    if request.session.get("user"):
        return back(safe_next(next))
    return render(request, "login.html", next=safe_next(next))


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    client = request.client.host if request.client else "unknown"
    now = time.monotonic()
    recent = [t for t in _failures[client] if now - t < LOCKOUT_SECONDS]
    _failures[client] = recent
    if len(recent) >= MAX_LOGIN_FAILURES:
        wait = int(LOCKOUT_SECONDS - (now - recent[0]))
        return render(request, "login.html", 429, next=safe_next(next),
                      error=f"Too many failed attempts. Try again in {wait // 60 + 1} minute(s).")
    ok_user = hmac.compare_digest(username.encode(), USERNAME.encode())
    ok_pass = hmac.compare_digest(password.encode(), PASSWORD.encode())
    if not (ok_user and ok_pass):
        _failures[client].append(now)
        log.warning("failed login for %r from %s", username[:64], client)
        time.sleep(1)
        return render(request, "login.html", 401, next=safe_next(next), error="Wrong username or password.")
    _failures.pop(client, None)
    request.session.clear()  # new session on login
    request.session.update(user=USERNAME, csrf=secrets.token_urlsafe(32))
    log.info("login %s from %s", USERNAME, client)
    return back(safe_next(next))


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return back("/login")


def live_token(conn) -> str:
    """Changes when anything a page shows from the export or the rules changes."""
    export = read_json(EXPORT_DIR / "status.json") or {}
    # older exporters have no digest: fall back to the per-rule route counts
    exported = export.get("routes_digest") or json.dumps(
        [export.get("routes"), export.get("rule_hits")], sort_keys=True, default=str)
    rules = conn.execute("SELECT count(*) AS n, max(updated_at) AS u, max(created_at) AS c "
                         "FROM routing_rules").fetchone()
    # New destinations alone don't count: on a busy network that would reload
    # every few seconds. They show up once enriched and exported.
    raw = f"{exported}|{rules['n']}|{rules['u']}|{rules['c']}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@app.get("/api/live")
def api_live(request: Request):
    """Polled by app.js so open pages refresh after an export or a rule change."""
    if not request.session.get("user"):
        return JSONResponse({"error": "login required"}, status_code=401)
    with db() as conn:
        return {"token": live_token(conn)}


@app.get("/healthz")
def healthz():
    try:
        with db() as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return JSONResponse({"status": "degraded", "database": "unreachable"}, status_code=503)
    return {"status": "ok", "database": "ok"}


# ----------------------------------------------------------- dashboard -----
def geoip_overview() -> list[dict]:
    state = read_json(GEOIP_DIR / ".geoip-state.json") or {}
    cfg = read_json(GEOIP_SOURCES_FILE) or {"sources": []}
    rows = []
    for src in cfg.get("sources", []):
        st = state.get(src.get("name"), {})
        age = None
        if st.get("build_epoch"):
            age = (time.time() - st["build_epoch"]) / 86400
        if not src.get("enabled", True):
            health = "off"
        elif st.get("last_result") == "error":
            health = "warn" if (GEOIP_DIR / src["dest"]).exists() else "bad"
        elif age is not None and src.get("max_age_days") and age > src["max_age_days"]:
            health = "warn"
        elif st.get("last_result") in ("updated", "unchanged"):
            health = "ok"
        else:
            health = "warn"
        rows.append({"name": src.get("name"), "enabled": src.get("enabled", True), "dest": src.get("dest"),
                     "version": st.get("version") or (st.get("url") or "").rsplit("/", 1)[-1] or None,
                     "built": datetime.fromtimestamp(st["build_epoch"], timezone.utc).date()
                     if st.get("build_epoch") else None,
                     "age_days": round(age, 1) if age is not None else None,
                     "checked_at": st.get("checked_at"), "error": st.get("last_error"), "health": health})
    return rows


def geoip_live(just_requested: bool = False) -> dict | None:
    """Live state of a GeoIP update for the dashboard panel, or None when idle.

    requested: the Web UI asked and geoip-updater hasn't picked it up yet.
    running:   an update pass is in progress (per-source status + download %).
    done:      the last manual check finished less than 10 minutes ago.
    """
    progress = read_json(GEOIP_PROGRESS_FILE) or {}
    now = time.time()
    try:
        requested_at = GEOIP_TRIGGER_FILE.stat().st_mtime
    except OSError:
        requested_at = None
    if requested_at is not None and progress.get("state") != "running":
        waited = int(now - requested_at)
        return {"state": "requested", "waited": waited, "sources": [],
                "message": "Waiting for geoip-updater to start…" if waited < 30 else
                f"Requested {waited}s ago, geoip-updater has not picked it up. Is the container running?"}
    if progress.get("state") == "running":
        try:
            idle = now - GEOIP_PROGRESS_FILE.stat().st_mtime
        except OSError:
            idle = 0
        running = [s for s in progress.get("sources", []) if s["status"] not in ("queued", "updated", "up to date", "error")]
        msg = f"Updating {running[0]['name']}…" if running else "Checking sources…"
        if idle > 120:
            msg = f"No progress for {int(idle)}s. geoip-updater may have stopped."
        return {**progress, "message": msg}
    if progress.get("state") == "done" and progress.get("trigger") == "web-ui" and progress.get("finished_at"):
        age = now - datetime.fromisoformat(progress["finished_at"]).timestamp()
        if age < GEOIP_RESULT_SHOW_SECONDS:
            srcs = progress.get("sources", [])
            n = {k: sum(1 for s in srcs if s["status"] == k) for k in ("updated", "up to date", "error")}
            parts = [f"{n['updated']} updated" if n["updated"] else "",
                     f"{n['up to date']} already up to date" if n["up to date"] else "",
                     f"{n['error']} failed" if n["error"] else ""]
            msg = "Finished: " + (", ".join(p for p in parts if p) or "nothing to do") + "."
            if progress.get("error"):
                msg = f"Update failed: {progress['error']}"
            return {**progress, "message": msg, "finished_ago": ago(progress["finished_at"])}
    if just_requested:  # right after the click, in case the updater consumed the request already
        return {"state": "requested", "waited": 0, "sources": [], "message": "Waiting for geoip-updater to start…"}
    return None


@app.get("/api/geoip-status")
def api_geoip_status(request: Request):
    """Polled by the dashboard while a GeoIP update is requested or running."""
    if not request.session.get("user"):
        return JSONResponse({"error": "login required"}, status_code=401)
    return geoip_live() or {"state": "idle"}


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    require_user(request)
    with db() as conn:
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, count(*) AS n FROM destination_routes GROUP BY status")}
        isps = conn.execute(
            "SELECT COALESCE(target_isp, '(unassigned)') AS isp, count(*) AS n FROM destination_routes "
            "WHERE status = 'active' GROUP BY 1 ORDER BY 2 DESC").fetchall()
        act = conn.execute(
            "SELECT max(last_seen) AS newest_seen, "
            "min(first_seen) FILTER (WHERE status = 'pending') AS oldest_pending, "
            "count(*) FILTER (WHERE status = 'active' AND asn IS NOT NULL) AS with_asn, "
            "count(*) FILTER (WHERE status = 'active' AND country_code IS NOT NULL) AS with_country "
            "FROM destination_routes").fetchone()
        rules = conn.execute(
            "SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS enabled, "
            "max(updated_at) AS last_change, max(created_at) AS last_created FROM routing_rules").fetchone()
    export = read_json(EXPORT_DIR / "status.json")
    active = counts.get("active", 0)
    last_rule_change = max(filter(None, [rules["last_change"], rules["last_created"]]), default=None)
    export_at = datetime.fromisoformat(export["generated_at"]) if export else None

    health = []
    if act["newest_seen"] is None:
        health.append(("warn", "Ingest", "No destinations received yet"))
    else:
        idle = (datetime.now(timezone.utc) - act["newest_seen"]).total_seconds()
        health.append(("ok" if idle < 3600 else "warn", "Ingest", f"last event {ago(act['newest_seen'])}"))
    pending = counts.get("pending", 0)
    if pending and act["oldest_pending"] and \
            (datetime.now(timezone.utc) - act["oldest_pending"]).total_seconds() > 600:
        health.append(("warn", "Enricher", f"{pending} pending, oldest {ago(act['oldest_pending'])}"))
    else:
        health.append(("ok", "Enricher", f"{pending} pending"))
    if export_at is None:
        health.append(("bad", "Exporter", "no export written yet"))
    else:
        late = (datetime.now(timezone.utc) - export_at).total_seconds() > EXPORT_INTERVAL * 3 + 60
        health.append(("warn" if late else "ok", "Exporter", f"last export {ago(export_at)}"))
    geo = geoip_overview()
    worst = "bad" if any(g["health"] == "bad" for g in geo) else \
        "warn" if any(g["health"] == "warn" for g in geo) else "ok"
    health.append((worst, "GeoIP", f"{sum(1 for g in geo if g['health'] == 'ok')} of "
                                   f"{sum(1 for g in geo if g['enabled'])} sources current"))

    return render(request, "dashboard.html", counts=counts, active=active, isps=isps, act=act, rules=rules,
                  export=export, export_at=export_at, health=health, geo=geo,
                  pending_changes=bool(last_rule_change and export_at and last_rule_change > export_at),
                  geoip=geoip_live(just_requested=request.query_params.get("geoip") == "requested"))


@app.post("/apply")
def apply_now(request: Request, csrf: str = Form(""), next: str = Form("/")):
    require_user(request)
    check_csrf(request, csrf)
    with db() as conn:
        conn.execute("SELECT pg_notify('route_export', 'web-ui')")
    flash(request, "Export requested. The route files update within a few seconds.")
    return back(safe_next(next))


@app.post("/geoip/check")
def geoip_check(request: Request, csrf: str = Form("")):
    require_user(request)
    check_csrf(request, csrf)
    try:
        GEOIP_TRIGGER_FILE.parent.mkdir(parents=True, exist_ok=True)
        GEOIP_TRIGGER_FILE.touch()
    except OSError as exc:
        flash(request, f"Could not request a GeoIP update: {exc}", "bad")
    return back("/?geoip=requested#geoip")  # progress is shown live in the GeoIP card


@app.get("/exports/{path:path}")
def export_file(request: Request, path: str):
    require_user(request)
    if not EXPORT_FILE_RE.match(path):
        return Response("not found", status_code=404)
    file = EXPORT_DIR / path
    if not file.is_file():
        return Response("not found", status_code=404)
    return FileResponse(file, filename=file.name)


# --------------------------------------------------------------- rules -----
def rule_form_values(match_type: str, match_value: str, target_isp: str, priority: str,
                     enabled: str | None) -> tuple[dict, str | None]:
    values = {"match_type": match_type, "match_value": match_value, "target_isp": target_isp.strip(),
              "priority": priority, "enabled": enabled is not None}
    try:
        values["match_value"] = validate_rule(match_type, match_value)
    except ValueError as exc:
        return values, f"Match value: {exc}."
    if not ISP_RE.match(values["target_isp"]):
        return values, "Target ISP: use letters, digits, dot, dash or underscore (max 64), e.g. isp2."
    try:
        values["priority"] = int(priority)
        if not 0 <= values["priority"] <= 1_000_000:
            raise ValueError
    except ValueError:
        return values, "Priority must be a whole number between 0 and 1000000 (lower wins)."
    return values, None


def rules_page(request: Request, form: dict | None = None, error: str | None = None,
               status_code: int = 200, match_type: str = "", q: str = ""):
    sql = "SELECT * FROM routing_rules WHERE true"
    args: list[Any] = []
    if match_type in PRECEDENCE:
        sql += " AND match_type = %s"
        args.append(match_type)
    if q:
        sql += " AND (match_value ILIKE %s OR target_isp ILIKE %s)"
        args += [f"%{_like(q)}%"] * 2
    order = "CASE match_type " + " ".join(f"WHEN '{t}' THEN {i}" for i, t in enumerate(PRECEDENCE)) + " END"
    with db() as conn:
        rules = conn.execute(f"{sql} ORDER BY {order}, priority, id", args).fetchall()
        isps = known_isps(conn)
    status = read_json(EXPORT_DIR / "status.json") or {}
    usage = {int(k): v for k, v in (status.get("rule_hits") or {}).items() if k.isdigit()}
    form = form or {"match_type": "org", "match_value": "", "target_isp": "", "priority": 100, "enabled": True}
    return render(request, "rules.html", status_code, rules=rules, form=form, error=error, isps=isps,
                  usage=usage, filter_type=match_type, q=q)


@app.get("/rules", response_class=HTMLResponse)
def rules_list(request: Request, type: str = "", q: str = ""):
    require_user(request)
    return rules_page(request, match_type=type, q=q)


@app.post("/rules")
def rule_create(request: Request, csrf: str = Form(""), match_type: str = Form(""),
                match_value: str = Form(""), target_isp: str = Form(""), priority: str = Form("100"),
                enabled: str | None = Form(None)):
    require_user(request)
    check_csrf(request, csrf)
    values, error = rule_form_values(match_type, match_value, target_isp, priority, enabled)
    if error:
        return rules_page(request, values, error, 422)
    try:
        with db() as conn:
            conn.execute("INSERT INTO routing_rules (match_type, match_value, target_isp, priority, enabled) "
                         "VALUES (%(match_type)s, %(match_value)s, %(target_isp)s, %(priority)s, %(enabled)s)",
                         values)
    except psycopg.errors.UniqueViolation:
        return rules_page(request, values, f"A {values['match_type']} rule for "
                                           f"“{values['match_value']}” already exists. Edit that one instead.", 409)
    flash(request, f"Added {values['match_type']} rule “{values['match_value']}” → {values['target_isp']}.")
    return back("/rules")


def get_rule(conn, rule_id: int) -> dict | None:
    return conn.execute("SELECT * FROM routing_rules WHERE id = %s", (rule_id,)).fetchone()


@app.get("/rules/{rule_id}/edit", response_class=HTMLResponse)
def rule_edit(request: Request, rule_id: int):
    require_user(request)
    with db() as conn:
        rule = get_rule(conn, rule_id)
        isps = known_isps(conn)
    if rule is None:
        flash(request, "That rule no longer exists.", "bad")
        return back("/rules")
    return render(request, "rule_edit.html", rule=rule, form=rule, isps=isps, error=None)


@app.post("/rules/{rule_id}")
def rule_update(request: Request, rule_id: int, csrf: str = Form(""), match_type: str = Form(""),
                match_value: str = Form(""), target_isp: str = Form(""), priority: str = Form("100"),
                enabled: str | None = Form(None)):
    require_user(request)
    check_csrf(request, csrf)
    values, error = rule_form_values(match_type, match_value, target_isp, priority, enabled)
    with db() as conn:
        rule = get_rule(conn, rule_id)
        if rule is None:
            flash(request, "That rule no longer exists.", "bad")
            return back("/rules")
        if not error:
            try:
                conn.execute("UPDATE routing_rules SET match_type=%(match_type)s, match_value=%(match_value)s, "
                             "target_isp=%(target_isp)s, priority=%(priority)s, enabled=%(enabled)s "
                             "WHERE id=%(id)s", {**values, "id": rule_id})
            except psycopg.errors.UniqueViolation:
                error = (f"Another {values['match_type']} rule for “{values['match_value']}” already exists.")
        if error:
            return render(request, "rule_edit.html", 422, rule=rule, form={**rule, **values},
                          isps=known_isps(conn), error=error)
    flash(request, f"Saved rule #{rule_id}.")
    return back("/rules")


@app.post("/rules/{rule_id}/toggle")
def rule_toggle(request: Request, rule_id: int, csrf: str = Form("")):
    require_user(request)
    check_csrf(request, csrf)
    with db() as conn:
        row = conn.execute("UPDATE routing_rules SET enabled = NOT enabled WHERE id = %s "
                           "RETURNING enabled, match_type, match_value", (rule_id,)).fetchone()
    if row:
        flash(request, f"{'Enabled' if row['enabled'] else 'Disabled'} {row['match_type']} rule "
                       f"“{row['match_value']}”.")
    return back("/rules")


@app.post("/rules/{rule_id}/delete")
def rule_delete(request: Request, rule_id: int, csrf: str = Form("")):
    require_user(request)
    check_csrf(request, csrf)
    with db() as conn:
        row = conn.execute("DELETE FROM routing_rules WHERE id = %s RETURNING match_type, match_value",
                           (rule_id,)).fetchone()
    if row:
        flash(request, f"Deleted {row['match_type']} rule “{row['match_value']}”.")
    return back("/rules")


# -------------------------------------------------------- destinations -----
SORTS = {"last_seen": "last_seen DESC", "hits": "hit_count DESC", "ip": "destination_ip",
         "first_seen": "first_seen DESC", "isp": "target_isp NULLS LAST, destination_ip"}


def _like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@app.get("/destinations", response_class=HTMLResponse)
def destinations(request: Request, q: str = "", status: str = "", isp: str = "", sort: str = "last_seen",
                 page: int = 1):
    require_user(request)
    where, args = ["true"], []
    q = q.strip()
    if q:
        conds = ["host(destination_ip) LIKE %s", "domain ILIKE %s", "org_name ILIKE %s", "category ILIKE %s"]
        args += [f"{_like(q)}%", f"%{_like(q)}%", f"%{_like(q)}%", f"{_like(q)}"]
        if re.fullmatch(r"(?i)(AS)?\d{1,10}", q):
            conds.append("asn = %s")
            args.append(int(q.upper().removeprefix("AS")))
        if re.fullmatch(r"[A-Za-z]{2}", q):
            conds.append("country_code = %s")
            args.append(q.upper())
        try:
            net = ipaddress.ip_network(q, strict=False)
            if "/" in q:
                conds.append("destination_ip <<= %s")
                args.append(str(net))
        except ValueError:
            pass
        where.append("(" + " OR ".join(conds) + ")")
    if status in ("pending", "active", "stale"):
        where.append("status = %s")
        args.append(status)
    if isp == "(unassigned)":
        where.append("target_isp IS NULL")
    elif isp:
        where.append("target_isp = %s")
        args.append(isp)
    sort = sort if sort in SORTS else "last_seen"
    page = max(page, 1)
    sql_where = " AND ".join(where)
    with db() as conn:
        total = conn.execute(f"SELECT count(*) AS n FROM destination_routes WHERE {sql_where}", args).fetchone()["n"]
        rows = conn.execute(
            f"SELECT *, host(destination_ip) AS ip FROM destination_routes WHERE {sql_where} "
            f"ORDER BY {SORTS[sort]} LIMIT %s OFFSET %s", args + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        ruleset = load_ruleset(conn)
        isps = known_isps(conn)
    for r in rows:  # live decision with the current rules (may differ until the next export)
        r["live"] = ruleset.resolve(r["ip"], r["domain"], r["asn"], r["org_name"], r["category"],
                                    r["country_code"]) if r["status"] == "active" else None
    pages = max(1, math.ceil(total / PAGE_SIZE))
    base = {"q": q, "status": status, "isp": isp, "sort": sort}
    return render(request, "destinations.html", rows=rows, total=total, page=page, pages=pages, q=q,
                  status=status, isp=isp, sort=sort, isps=isps, sorts=list(SORTS),
                  page_url=lambda p: "/destinations?" + urlencode({**base, "page": p}),
                  sort_url=lambda s: "/destinations?" + urlencode({**base, "sort": s}))


@app.get("/destinations/{dest_id}", response_class=HTMLResponse)
def destination_detail(request: Request, dest_id: int):
    require_user(request)
    with db() as conn:
        row = conn.execute("SELECT *, host(destination_ip) AS ip FROM destination_routes WHERE id = %s",
                           (dest_id,)).fetchone()
        if row is None:
            flash(request, "That destination no longer exists.", "bad")
            return back("/destinations")
        ruleset = load_ruleset(conn)
        categories = [r["category"] for r in conn.execute(
            "SELECT DISTINCT category FROM destination_routes WHERE category IS NOT NULL UNION "
            "SELECT match_value FROM routing_rules WHERE match_type = 'category' ORDER BY 1")]
    args = (row["ip"], row["domain"], row["asn"], row["org_name"], row["category"], row["country_code"])
    return render(request, "destination.html", d=row, trace=ruleset.explain(*args),
                  live=ruleset.resolve(*args), categories=categories)


@app.post("/destinations/{dest_id}/category")
def destination_category(request: Request, dest_id: int, csrf: str = Form(""), category: str = Form("")):
    require_user(request)
    check_csrf(request, csrf)
    category = category.strip()
    if category and not CATEGORY_RE.match(category):
        flash(request, "Category: letters, digits, space, dot, dash or underscore (max 64).", "bad")
        return back(f"/destinations/{dest_id}")
    with db() as conn:
        conn.execute("UPDATE destination_routes SET category = %s WHERE id = %s", (category or None, dest_id))
    flash(request, (f"Category set to “{category}”." if category else "Category cleared.")
          + " The route is re-exported within seconds and this page updates by itself.")
    return back(f"/destinations/{dest_id}")


# --------------------------------------------------------- rule tester -----
@app.get("/tester", response_class=HTMLResponse)
def tester(request: Request, ip: str = "", domain: str = "", asn: str = "", org: str = "",
           category: str = "", country: str = "", fill: str = ""):
    require_user(request)
    form = {"ip": ip.strip(), "domain": domain.strip(), "asn": asn.strip(), "org": org.strip(),
            "category": category.strip(), "country": country.strip().upper()}
    result = trace = error = source = None
    if form["ip"]:
        try:
            addr = str(ipaddress.ip_address(form["ip"]))
        except ValueError:
            error = "Enter a valid IPv4 or IPv6 address."
        else:
            with db() as conn:
                row = conn.execute("SELECT * FROM destination_routes WHERE destination_ip = %s",
                                   (addr,)).fetchone()
                ruleset = load_ruleset(conn)
            if fill:
                if row:
                    source = "Filled from the stored destination."
                    form.update(domain=form["domain"] or row["domain"] or "",
                                asn=form["asn"] or (str(row["asn"]) if row["asn"] else ""),
                                org=form["org"] or row["org_name"] or "",
                                category=form["category"] or row["category"] or "",
                                country=form["country"] or row["country_code"] or "")
                else:
                    geo_dbs.refresh()
                    g = geo_dbs.lookup(addr)
                    source = ("Not seen by collectors yet; filled from the local GeoIP databases."
                              if (g.asn or g.org or g.country) else
                              "Not seen by collectors yet and not found in the local GeoIP databases.")
                    form.update(asn=form["asn"] or (str(g.asn) if g.asn else ""), org=form["org"] or g.org or "",
                                country=form["country"] or g.country or "")
            asn_val = None
            if form["asn"]:
                try:
                    asn_val = int(form["asn"].upper().removeprefix("AS"))
                except ValueError:
                    error = "ASN must be a number such as 15169."
            if not error:
                args = (addr, form["domain"] or None, asn_val, form["org"] or None,
                        form["category"] or None, form["country"] or None)
                result = ruleset.resolve(*args)
                trace = ruleset.explain(*args)
                form["stored_isp"] = row["target_isp"] if row else None
    return render(request, "tester.html", form=form, result=result, trace=trace, error=error, source=source)
