import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

import compliance
import db
import notify
import shopmonkey
import tools

ROOT = Path(__file__).parent
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8000").rstrip("/")


# ---------- follow-ups ----------

def _fu_session(f, cust, event):
    sid = db.start_session("reminder", "reminder", cust["id"], cust["phone"])
    db.log(sid, "followup", {"followup_id": f["id"], "kind": f["kind"], **event})
    return sid


def mark_ready(f):
    """Due follow-up becomes a VoiceOS reminder for staff, who will phone the customer, so the CRTC window applies.
    no_consent is ignored: calling a customer about their own job is fine."""
    cust = f["appointment_id"] and db.one(
        "SELECT c.* FROM customers c JOIN appointments a ON a.customer_id=c.id WHERE a.id=?", f["appointment_id"])
    if cust:
        ok, reason, retry = compliance.outbound_allowed(cust, db.now())
        if reason in ("dnc", "blocked_window") or reason == "demo_override_window":
            sid = _fu_session(f, cust, {"reason": reason})
            db.log(sid, "compliance", {"check": "staff_call_allowed", "allowed": ok, "reason": reason,
                                       "retry_at": retry.isoformat() if retry else None, "customer": cust["name"]})
            db.end_session(sid)
        if reason == "dnc":
            db.ex("UPDATE followups SET status='blocked', last_result='dnc' WHERE id=?", f["id"])
            return {"id": f["id"], "status": "blocked"}
        if reason == "blocked_window":
            db.ex("UPDATE followups SET due_at=?, last_result='waiting for calling window (CRTC)' WHERE id=?", retry.isoformat(), f["id"])
            return {"id": f["id"], "status": "pending"}
    db.ex("UPDATE followups SET status='ready' WHERE id=?", f["id"])
    if not f["emailed_at"]:
        email_shop(f)
    return {"id": f["id"], "status": "ready"}


def run_due():
    now = db.now()
    out = [mark_ready(f) for f in db.q("SELECT * FROM followups WHERE status='pending'")
           if datetime.fromisoformat(f["due_at"]) <= now]
    return out


# ---------- email chasing (VoiceOS can't receive pushed reminders) ----------

def _facts(f):
    x = db.one("""SELECT c.name customer, ap.id aid, ap.item, ap.amount_cents amt, ap.status,
        j.estimate_cents est, j.approved_extra_cents extra, v.year, v.make, v.model
        FROM approvals ap JOIN jobs j ON j.id=ap.job_id JOIN appointments a ON a.id=j.appointment_id
        JOIN customers c ON c.id=a.customer_id LEFT JOIN vehicles v ON v.id=a.vehicle_id WHERE ap.id=?""", f["approval_id"])
    x["rev"] = x["est"] + x["extra"] + x["amt"]
    x["pct"] = round((x["rev"] - x["est"]) / x["est"] * 100) if x["est"] else 0
    x["car"] = " ".join(str(v) for v in (x["year"], x["make"], x["model"]) if v)
    return x


def email_shop(f):
    msg, data = reminder_message(f)
    to = os.environ.get("SHOP_EMAIL")
    r = notify.send(to, msg, f"{msg}\n\nPhone: {data.get('phone') or 'n/a'}\nDashboard: {PUBLIC_URL}/#followups\n")
    sid = db.one("SELECT id FROM sessions WHERE channel='notify' AND caller_ref=?", f["id"])
    sid = sid["id"] if sid else db.start_session("notify", "notify", f["id"])
    db.log(sid, "email", {"to": to, "subject": msg, **r})
    db.ex("UPDATE followups SET emailed_at=? WHERE id=?", db.now().isoformat(), f["id"])


SM_SYNC = {"last_sync_at": None, "last_error": None, "imported": 0}


def sm_import():
    today = db.now().replace(hour=0, minute=0, second=0)
    r = shopmonkey.import_range(today, today + timedelta(days=8))
    if r["status"] == "synced":
        SM_SYNC.update(last_sync_at=db.now().isoformat(), last_error=None, imported=SM_SYNC["imported"] + r["imported"])
    else:
        SM_SYNC["last_error"] = r.get("error")


async def worker():
    last = 0
    while True:
        try:
            await asyncio.to_thread(run_due)
            if shopmonkey.enabled() and time.monotonic() - last >= 60:
                last = time.monotonic()
                await asyncio.to_thread(sm_import)
        except Exception as e:
            print("followup worker error:", e)
        await asyncio.sleep(3)


@contextlib.asynccontextmanager
async def lifespan(app):
    if urlparse(PUBLIC_URL).hostname not in ("localhost", "127.0.0.1") and not os.environ.get("AIRDESK_API_KEY"):
        raise RuntimeError("set AIRDESK_API_KEY when PUBLIC_URL is not localhost")
    db.seed()
    w = asyncio.create_task(worker())
    yield
    w.cancel()


app = FastAPI(lifespan=lifespan)


# ---------- browser login ----------

# shortcut: per-process secret, so a restart signs everyone out; set AIRDESK_SECRET to persist sessions
SECRET = (os.environ.get("AIRDESK_SECRET") or secrets.token_hex(32)).encode()
COOKIE = "airdesk_session"
PUBLIC_API = {"/api/login", "/api/login-options", "/api/logout"}
# shortcut: one shop computer, so the last browser sign-in is who VoiceOS speaks for; per-device pairing if shops run several
ACTIVE = {"id": None}
OWNER_ONLY = {("PUT", "/api/rules"), ("POST", "/api/demo/reset")}


def _sign(eid):
    return f"{eid}.{hmac.new(SECRET, str(eid).encode(), hashlib.sha256).hexdigest()}"


def current_user(request):
    eid, _, sig = (request.cookies.get(COOKIE) or "").partition(".")
    if not eid.isdigit() or not hmac.compare_digest(_sign(eid), f"{eid}.{sig}"):
        return None
    return db.one("SELECT id, name, role FROM employees WHERE id=?", int(eid))


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    # VoiceOS bridge authenticates with X-Airdesk-Key instead
    if path.startswith("/api/") and path not in PUBLIC_API and not path.startswith("/api/voiceos/"):
        user = current_user(request)
        if not user:
            return JSONResponse({"detail": "Sign in first"}, 401)
        owner_only = (request.method, path) in OWNER_ONLY or (request.method == "PUT" and path.startswith("/api/team/"))
        if owner_only and user["role"] != "owner":
            return JSONResponse({"detail": "Owner only"}, 403)
        request.state.user = user
    return await call_next(request)


@app.get("/api/login-options")
def login_options():
    return db.q("SELECT id, name, role FROM employees ORDER BY role='owner', id")


@app.post("/api/login")
async def login(request: Request):
    body = await request.json()
    emp = db.one("SELECT * FROM employees WHERE id=?", body.get("employee_id"))
    if not emp or not emp["pin_hash"] or not db.check_pin(emp["pin_hash"], str(body.get("pin", ""))):
        raise HTTPException(401, "Wrong PIN")
    end_voiceos_sessions()
    ACTIVE["id"] = emp["id"]
    resp = JSONResponse({"id": emp["id"], "name": emp["name"], "role": emp["role"]})
    resp.set_cookie(COOKIE, _sign(emp["id"]), httponly=True, samesite="lax",
                    secure=PUBLIC_URL.startswith("https"), max_age=12 * 3600)
    return resp


@app.post("/api/logout")
def logout(request: Request):
    if (u := current_user(request)) and ACTIVE["id"] == u["id"]:
        ACTIVE["id"] = None
        end_voiceos_sessions()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE)
    return resp


@app.get("/api/me")
def me(request: Request):
    if ACTIVE["id"] is None:  # server restarted while this browser stayed signed in: it's still the person at the desk
        ACTIVE["id"] = request.state.user["id"]
    return {**request.state.user, "voiceos_acting_as": ACTIVE["id"] == request.state.user["id"]}


# ---------- VoiceOS bridge ----------

def check_key(request):
    key = os.environ.get("AIRDESK_API_KEY")
    if key and not hmac.compare_digest(request.headers.get("X-Airdesk-Key", ""), key):
        raise HTTPException(401, "bad key")


def voiceos_session(emp):
    # one VoiceOS session per sign-in: sign-in/sign-out end it, so nothing carries over between people
    ref = emp["id"] if emp else None
    s = db.one("SELECT id FROM sessions WHERE channel='voiceos' AND status='active' AND caller_ref IS ? ORDER BY id DESC LIMIT 1", ref)
    if s:
        return s["id"]
    role = "technician" if emp and emp["role"] == "technician" else "staff"
    return db.start_session("voiceos", role, ref, emp["phone"] if emp else None)


def end_voiceos_sessions():
    for s in db.q("SELECT id FROM sessions WHERE channel='voiceos' AND status='active'"):
        db.end_session(s["id"])


def voiceos_ctx(employee_id):
    # no fixed EMPLOYEE_ID on the bridge: VoiceOS acts as whoever is signed in on the dashboard
    employee_id = employee_id or ACTIVE["id"]
    emp = None
    if employee_id:
        emp = db.one("SELECT * FROM employees WHERE id=?", employee_id)
        if not emp:
            raise HTTPException(404, "unknown employee")
    tech = emp and emp["role"] == "technician"
    return {"session_id": voiceos_session(emp), "role": "technician" if tech else "staff", "caller_ref": emp["id"] if emp else None,
            "caller_name": emp["name"] if emp else "VoiceOS staff", "caller_phone": emp["phone"] if emp else None}


def run_tool(name, body):
    if not body.get("employee_id") and not ACTIVE["id"]:
        return {"error": "nobody signed in", "say": "Nobody's signed in on Airdesk. Sign in on the dashboard first."}
    ctx = voiceos_ctx(body.get("employee_id"))
    said = (body.get("utterance") or "").strip()
    last = db.one("SELECT data_json FROM events WHERE session_id=? AND kind='user' ORDER BY id DESC LIMIT 1", ctx["session_id"])
    # VoiceOS repeats the same utterance on every tool call of one turn; log the turn once
    if said and (not last or json.loads(last["data_json"]).get("text") != said):
        db.log(ctx["session_id"], "user", {"text": said})
    fresh = not db.one("SELECT id FROM events WHERE session_id=? AND kind='tool' LIMIT 1", ctx["session_id"])
    result = tools.call(name, body.get("args") or {}, ctx)
    if isinstance(result, dict):
        # VoiceOS keeps its own chat memory; tell its agent who this is and to drop the previous person's context
        result["signed_in_as"] = ctx["caller_name"]
        if fresh:
            result["context_reset"] = (f"{ctx['caller_name']} just signed in. Anything earlier in this conversation was "
                                       "someone else's; ignore it and answer only for this person.")
        if result.get("say"):
            db.log(ctx["session_id"], "agent", {"text": result["say"]})
    return result


@app.post("/api/voiceos/tool/{name}")
async def voiceos_tool(name: str, request: Request):
    check_key(request)
    return await asyncio.to_thread(run_tool, name, await request.json())


def spoken_when(iso):
    d = datetime.fromisoformat(iso)
    days = (d.date() - db.now().date()).days
    day = "today" if days == 0 else "tomorrow" if days == 1 else d.strftime("%A")
    return day, d.strftime("%-I %p") if d.minute == 0 else d.strftime("%-I:%M %p")


def dollars(c):
    return f"${c // 100}" if c % 100 == 0 else f"${c / 100:.2f}"


def reminder_message(f):
    base = db.one("""SELECT c.name customer, c.phone, a.service, a.start, e.name tech FROM appointments a
        JOIN customers c ON c.id=a.customer_id LEFT JOIN employees e ON e.id=a.employee_id WHERE a.id=?""", f["appointment_id"]) if f["appointment_id"] else None
    if f["kind"] == "message" or not base:
        return f"Callback: {f.get('note') or f['last_result'] or 'no details'}", {}
    data = {"customer": base["customer"], "phone": base["phone"]}
    if f["kind"] == "approval":
        x = _facts(f)
        return (f"{x['customer']} hasn't approved {x['item']} on the {x['car'] or 'vehicle'}: {dollars(x['amt'])}, "
                f"which takes the bill from {dollars(x['est'])} to {dollars(x['rev'])}, {x['pct']}% over "
                f"the written estimate. Call them now?"), {**data, "item": x["item"]}
    day, t = spoken_when(base["start"])
    return f"Time to call {base['customer']} to confirm {day}'s {base['service'].replace('_', ' ')} appointment at {t}.", data


@app.get("/api/voiceos/reminders")
def voiceos_reminders(request: Request):
    check_key(request)
    with db.conn() as c:
        ids = [r[0] for r in c.execute("UPDATE followups SET status='notified' WHERE status='ready' RETURNING id").fetchall()]
    out = []
    for i in sorted(ids):
        f = db.one("SELECT * FROM followups WHERE id=?", i)
        msg, data = reminder_message(f)
        out.append({"followup_id": i, "message": msg, "kind": f["kind"],
                    "data": {**data, "appointment_id": f["appointment_id"], "approval_id": f["approval_id"]}})
    return out


def do_action(fid, action):
    f = db.one("SELECT * FROM followups WHERE id=?", fid)
    if not f:
        raise HTTPException(404)
    if action == "requeue":  # VoiceOS refused the push: back to the dashboard queue, nothing to show in the transcript
        db.ex("UPDATE followups SET status='ready' WHERE id=?", fid)
        return {"ok": True, "say": ""}
    # log into the conversation already on screen instead of opening a new session mid-demo
    live = db.one("SELECT id FROM sessions WHERE channel='voiceos' AND status='active' ORDER BY id DESC LIMIT 1")
    sid = live["id"] if live else voiceos_session(None)
    if action not in ("called", "snooze", "done"):
        raise HTTPException(422, "action must be called|snooze|done|requeue")
    say = tools.followup_action(fid, action)["say"]
    db.log(sid, "followup", {"followup_id": fid, "kind": f["kind"], "action": action, "say": say})
    db.log(sid, "agent", {"text": say})
    return {"ok": True, "say": say}


@app.post("/api/voiceos/reminders/{fid}/action")
async def voiceos_action(fid: int, request: Request):
    check_key(request)
    body = await request.json()
    return await asyncio.to_thread(do_action, fid, body.get("action"))


@app.post("/api/followups/{fid}/action")
async def followups_action(fid: int, request: Request):
    body = await request.json()
    return await asyncio.to_thread(do_action, fid, body.get("action"))


# ---------- web app + JSON API ----------

@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


def _caller_name(s):
    if s["caller_role"] == "technician" and s["caller_ref"]:
        r = db.one("SELECT name FROM employees WHERE id=?", s["caller_ref"])
    elif s["caller_role"] in ("customer", "reminder") and s["caller_ref"]:
        r = db.one("SELECT name FROM customers WHERE id=?", s["caller_ref"])
    else:
        r = None
    return r["name"] if r else ("VoiceOS staff" if s["channel"] == "voiceos" else "Unknown caller")


def _is_tech(request):
    return request.state.user["role"] == "technician"


@app.get("/api/sessions")
def sessions(request: Request, status: str = "all"):
    where = ["status='active'"] if status == "active" else []
    args = []
    if _is_tech(request):  # a technician only ever sees their own conversations
        where.append("caller_role='technician' AND caller_ref=?")
        args.append(request.state.user["id"])
    rows = db.q("SELECT * FROM sessions" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT 100", *args)
    out = []
    for s in rows:
        n = db.one("SELECT data_json FROM events WHERE session_id=? AND kind='tool' AND data_json NOT LIKE '%\"node\": null%' ORDER BY id DESC LIMIT 1", s["id"])
        out.append({"id": s["id"], "channel": s["channel"], "caller_role": s["caller_role"], "caller_name": _caller_name(s),
                    "caller_phone": s["caller_phone"], "started_at": s["started_at"], "ended_at": s["ended_at"],
                    "status": s["status"], "last_node": json.loads(n["data_json"]).get("node") if n else None})
    return out


@app.get("/api/sessions/{sid}/events")
def events(request: Request, sid: int, after: int = 0):
    if _is_tech(request) and not db.one("SELECT id FROM sessions WHERE id=? AND caller_role='technician' AND caller_ref=?",
                                         sid, request.state.user["id"]):
        raise HTTPException(403, "Not your session")
    return [{"id": e["id"], "ts": e["ts"], "kind": e["kind"], "data": json.loads(e["data_json"])}
            for e in db.q("SELECT * FROM events WHERE session_id=? AND id>? ORDER BY id", sid, after)]


@app.get("/api/schedule")
def schedule(date: str | None = None):
    date = date or db.now().date().isoformat()
    return db.q("""SELECT a.id appointment_id, j.id job_id, a.start, a.end, a.bay, a.service, a.concern, j.status,
        a.status appt_status, a.external_id, c.name customer, TRIM(COALESCE(v.year,'')||' '||COALESCE(v.make,'')||' '||COALESCE(v.model,'')) vehicle,
        v.plate, e.name technician
        FROM appointments a JOIN customers c ON c.id=a.customer_id LEFT JOIN vehicles v ON v.id=a.vehicle_id
        LEFT JOIN jobs j ON j.appointment_id=a.id LEFT JOIN employees e ON e.id=a.employee_id
        WHERE substr(a.start,1,10)=? AND a.status!='cancelled' ORDER BY a.start""", date)


@app.get("/api/followups")
def followups():
    return db.q("""SELECT f.id, f.kind, f.due_at, f.status, f.attempts, f.last_result, c.name customer, c.phone,
        f.appointment_id, f.approval_id, f.emailed_at FROM followups f LEFT JOIN appointments a ON a.id=f.appointment_id
        LEFT JOIN customers c ON c.id=a.customer_id ORDER BY f.id DESC""")


@app.post("/api/followups/run")
async def followups_run():
    return await asyncio.to_thread(run_due)


@app.get("/api/team")
def team():
    out = []
    for e in db.q("SELECT * FROM employees ORDER BY id"):
        jobs = tools.TOOLS["tech_jobs"]["fn"]({"employee_id": e["id"]}, {"role": "staff"})["jobs"] if e["role"] == "technician" else []
        out.append({"id": e["id"], "name": e["name"], "phone": e["phone"], "role": e["role"], "soul_md": e["soul_md"],
                    "skills": json.loads(e["skills_json"] or "[]"), "shift": json.loads(e["shift_json"] or "{}"), "jobs_today": jobs})
    return out


@app.put("/api/team/{eid}")
async def team_put(eid: int, request: Request):
    body = await request.json()
    if not isinstance(body.get("soul_md"), str):
        raise HTTPException(422, "soul_md string required")
    db.ex("UPDATE employees SET soul_md=? WHERE id=?", body["soul_md"], eid)
    return {"ok": True}


@app.get("/api/rules")
def rules_get():
    return db.rules()


@app.put("/api/rules")
async def rules_put(request: Request):
    try:
        new = await request.json()
    except ValueError:
        raise HTTPException(422, "invalid JSON")
    if not isinstance(new, dict) or set(new) != set(db.rules()):
        raise HTTPException(422, f"top-level keys must be exactly {sorted(db.rules())}")
    try:
        hm = lambda v: datetime.strptime(v, "%H:%M")  # noqa: E731
        for v in list(new["hours"].values()) + list(new["calling_windows"].values()):
            assert v is None or (len(v) == 2 and hm(v[0]) < hm(v[1]))
        assert set(new["hours"]) == set(tools.WEEKDAYS) and int(new["bays"]) > 0
        for s in new["services"].values():
            assert int(s["minutes"]) > 0 and isinstance(s["skill"], str) and isinstance(s["label"], str)
    except (AssertionError, KeyError, TypeError, ValueError) as e:
        raise HTTPException(422, f"invalid rules: {e!r}")
    tmp = db.RULES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, indent=2) + "\n")
    os.replace(tmp, db.RULES_PATH)
    return {"ok": True}


@app.get("/api/approvals")
def approvals(request: Request):
    out = []
    for r in db.q("""SELECT ap.id, ap.job_id, ap.item, ap.amount_cents, ap.status, ap.created_at, ap.decided_at, ap.approver,
        ap.session_id, c.name customer, c.phone, TRIM(COALESCE(v.year,'')||' '||COALESCE(v.make,'')||' '||COALESCE(v.model,'')) vehicle,
        v.plate, e.name technician, j.estimate_cents,
        j.estimate_cents + COALESCE(j.approved_extra_cents,0) + CASE WHEN ap.status='pending' THEN ap.amount_cents ELSE 0 END revised_cents
        FROM approvals ap JOIN jobs j ON j.id=ap.job_id JOIN appointments a ON a.id=j.appointment_id
        JOIN customers c ON c.id=a.customer_id LEFT JOIN vehicles v ON v.id=a.vehicle_id LEFT JOIN employees e ON e.id=j.employee_id
        ORDER BY ap.id DESC"""):
        r["pct_over"] = round((r["revised_cents"] - r["estimate_cents"]) / r["estimate_cents"] * 100) if r["estimate_cents"] else 0
        if not _is_tech(request) or r["technician"] == request.state.user["name"]:
            out.append(r)
    return out


@app.get("/api/parts/orders")
def parts_orders(request: Request):
    rows = db.q("""SELECT o.id, o.job_id, TRIM(COALESCE(v.year,'')||' '||COALESCE(v.make,'')||' '||COALESCE(v.model,'')) vehicle,
        c.name customer, e.name technician, p.part_number, p.brand, p.name, o.qty, p.price_cents, p.supplier, o.status, o.eta,
        o.ordered_by, o.created_at
        FROM parts_orders o JOIN parts p ON p.id=o.part_id JOIN jobs j ON j.id=o.job_id JOIN appointments a ON a.id=j.appointment_id
        JOIN customers c ON c.id=a.customer_id LEFT JOIN vehicles v ON v.id=a.vehicle_id LEFT JOIN employees e ON e.id=j.employee_id
        ORDER BY o.id DESC""")
    return [r for r in rows if not _is_tech(request) or r["technician"] == request.state.user["name"]]


@app.get("/api/integrations")
def integrations():
    return {"shopmonkey": shopmonkey.enabled(), "shopmonkey_sync": SM_SYNC, "nhtsa": True}


@app.get("/api/tree")
def tree():
    return db.tree()


@app.get("/api/tools")
def tools_list():
    return [{"name": n, "node": t["node"], "roles": list(t["roles"]), "description": t["description"]} for n, t in tools.TOOLS.items()]


@app.get("/api/callers")
def callers():
    return {"customers": db.q("SELECT id, name, phone FROM customers ORDER BY id"),
            "technicians": db.q("SELECT id, name, phone FROM employees WHERE role='technician' ORDER BY id")}


@app.post("/api/demo/reset")
def demo_reset():
    db.reset()
    return {"ok": True}
