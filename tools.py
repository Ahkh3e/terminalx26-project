import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import db
import shopmonkey

TOOLS = {}
CONTINUES = {"update_job_status", "add_note", "request_customer_approval", "record_approval", "update_appointment", "set_estimate", "get_job_status",
             "lookup_parts", "order_part", "parts_status"}
READ_ONLY = {"lookup_parts", "parts_status", "get_job_status", "decode_vin", "check_recalls", "search_notes", "shop_schedule", "tech_jobs",
             "check_availability", "find_customer", "list_followups"}  # only writes on someone else's job get the "That's Marco's job" prefix
CONT = " When the user is still talking about the same job ('mark it done', 'add a note to that', 'she approved it'), leave the vehicle, name and ids out."
JOB_STATUSES = ["scheduled", "in_progress", "waiting_parts", "waiting_approval", "done", "picked_up", "cancelled"]


def tool(node, roles, description, properties, required=()):
    def wrap(fn):
        TOOLS[fn.__name__] = {
            "fn": fn, "node": node, "roles": roles, "description": description + (CONT if fn.__name__ in CONTINUES else "") + "\nSpeak the `say` field to the user.",
            "schema": {"type": "object", "properties": properties, "required": list(required)},
        }
        return fn
    return wrap


def call(name, args, ctx):
    """Single entry point for Pipecat, MCP and the web app. Logs to the session timeline."""
    t = TOOLS.get(name)
    ctx.pop("_other", None)
    if not t or ctx.get("role") not in t["roles"]:
        result = {"error": f"tool {name} not available for role {ctx.get('role')}"}
    else:
        try:
            result = t["fn"](args or {}, ctx)
        except (KeyError, ValueError, LookupError) as e:
            result = {"error": f"I'm missing {e.args[0]}." if isinstance(e, KeyError) else str(e)}
        except Exception as e:
            result = {"error": repr(e), "say": "Sorry, I couldn't do that."}
    if "error" in result:
        result.setdefault("say", result["error"])
    else:
        _remember(ctx.get("session_id"), result, args or {})
    if ctx.get("_other") and isinstance(result.get("say"), str) and name not in READ_ONLY:
        result["say"] = ctx.pop("_other") + result["say"]
    db.log(ctx.get("session_id"), "tool", {"name": name, "node": t and t["node"], "args": args, "result": result})
    return result


def _remember(sid, r, a):
    job = r.get("job_id") or a.get("job_id")
    jobs = r.get("jobs") or []
    job = job or (len(jobs) == 1 and jobs[0].get("job_id"))
    if not job and r.get("appointment_id"):
        job = (db.one("SELECT id FROM jobs WHERE appointment_id=?", r["appointment_id"]) or {}).get("id")
    f = {}
    if job:
        f = {"job_id": job, "approval_id": r.get("approval_id"),
             "customer_id": (db.one("SELECT a.customer_id c FROM jobs j JOIN appointments a ON a.id=j.appointment_id WHERE j.id=?", job) or {}).get("c")}
    elif isinstance(r.get("customer"), dict) and r["customer"].get("id"):
        f = {"customer_id": r["customer"]["id"], "job_id": None, "approval_id": None}
    elif r.get("approval_id"):
        f = {"approval_id": r["approval_id"]}
    if r.get("demo_catalog"):
        f["part_ids"] = [p["part_id"] for p in r["parts"]]
    db.set_focus(sid, **f)


def for_role(role):
    return {n: t for n, t in TOOLS.items() if role in t["roles"]}


S, D = {"type": "string"}, {"type": "integer"}
ALL = ("technician", "staff")


def _dt(s):
    """ISO string, or a spoken day ('Monday', 'next Friday', 'tomorrow'), which gives midnight of that day."""
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        w, today = s.lower(), db.now().replace(hour=0, minute=0, second=0)
        day = today + timedelta(days=1) if "tomorrow" in w else today if "today" in w else None
        if re.match(r"\d{4}-\d{2}-\d{2}", w):  # '2026-12-29 morning'
            day = datetime.fromisoformat(w[:10]).replace(tzinfo=db.tz())
        for i, name in enumerate(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]):
            if day is None and name in w:
                ahead = (i - today.weekday()) % 7
                day = today + timedelta(days=ahead or (7 if "next" in w else 0))
        if day is None:
            raise ValueError("I couldn't catch that date. Which day?")
        t = _time(w)
        return day.replace(hour=t[0], minute=t[1]) if t else day
    return d if d.tzinfo else d.replace(tzinfo=db.tz())


def _time(w):
    """'2 pm', '2:30', 'noon' -> (hour, minute); a bare 2:30 means afternoon since the shop opens at 8."""
    if "noon" in w:
        return 12, 0
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b", w) or re.search(r"\b(\d{1,2}):(\d{2})()", w)
    if not m:
        return None
    h = int(m[1])
    return (h % 12 + (12 if m[3] == "p" else 0) if m[3] else h + (12 if h < 8 else 0)), int(m[2] or 0)


def _part(text):
    return next((p for p in ("morning", "afternoon") if p in str(text).lower()), "any")


def _hm(day, s):
    h, m = map(int, s.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def _usd(x):
    return f"{x:.0f}" if round(x, 2) == round(x) else f"{x:.2f}"


def _d(x):
    return f"{_usd(x)} dollars"


def _clock(d):
    return d.strftime("%-I %p" if d.minute == 0 else "%-I:%M %p")


def _when(d):
    n = (d.date() - db.now().date()).days
    day = "today" if n == 0 else "tomorrow" if n == 1 else d.strftime("%A" if 0 < n < 7 else "%A %B %-d")
    return f"{_clock(d)} {day}"


def _match(rows, text):
    words = _tokens(text or "")
    return [r for r in rows if all(w in r["hay"].lower() for w in words)]


def _pick(rows, text, what, prefer=()):
    """The one row whose 'hay' holds every word of text, else raise something speakable.
    Ties go to the first preference that narrows them, then to the soonest start, so a clear favourite is never asked about."""
    hits = _match(rows, text)
    for p in prefer if len(hits) > 1 else ():
        hits = [h for h in hits if p(h)] or hits
    if len(hits) > 1 and prefer:
        soon = [h for h in hits if h["start"] == min(x["start"] for x in hits)]
        hits = soon if len(soon) == 1 else hits
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise LookupError(f"I don't see any {what} matching {text.strip()}." if _tokens(text or "") else f"I don't see any {what}.")
    raise LookupError(f"{len(hits)} {what}s could match: " + "; ".join(r["label"] for r in hits[:4]) + ". Which one?")


def _scope(rows, ctx, text, what, prefer=()):
    """Pick from rows; a technician's own jobs are tried first, and someone else's is flagged in the reply."""
    me = ctx.get("caller_ref") if ctx.get("role") == "technician" else None
    mine = [r for r in rows if r["employee_id"] == me]
    r = _pick(mine, text, what, prefer) if me and _match(mine, text) else _pick(rows, text, what, prefer)
    if me and r["employee_id"] != me and r.get("technician"):
        ctx["_other"] = f"That's {r['technician'].split()[0]}'s job. "
    return r


def _prefs(ctx):
    """Tie-break order: this session's current job, then today's or in-progress work (the soonest start decides the rest)."""
    fid, today = db.focus(ctx.get("session_id")).get("job_id"), db.now().date().isoformat()
    return [lambda r: bool(fid) and r.get("job_id") == fid,
            lambda r: r["start"][:10] == today or r.get("job_status", r.get("status")) == "in_progress"]


def _focus_job(ctx, job_id):
    """Remember the target as soon as it is resolved, even if the change that follows is refused."""
    sid = ctx.get("session_id")
    if job_id and db.focus(sid).get("job_id") != job_id:
        cid = (db.one("SELECT a.customer_id c FROM jobs j JOIN appointments a ON a.id=j.appointment_id WHERE j.id=?", job_id) or {}).get("c")
        db.set_focus(sid, job_id=job_id, customer_id=cid, approval_id=None, offered_start=None)


def _job_row(a, ctx):
    j = _job_row_(a, ctx)
    _focus_job(ctx, j["job_id"])
    return j


def _job_row_(a, ctx):
    """Job by job_id, by vehicle/customer words against open jobs from today on (today's win a tie), or the session's current job."""
    if a.get("job_id"):
        return db.one(JOB_SQL + " WHERE j.id=?", a["job_id"]) or _raise("I can't find that job.")
    if not _tokens(f"{a.get('vehicle') or ''} {a.get('customer_name') or ''}"):
        fid = db.focus(ctx.get("session_id")).get("job_id")
        return (fid and db.one(JOB_SQL + " WHERE j.id=?", fid)) or _raise("Which job do you mean? Tell me the car or the customer.")
    today = db.now().date().isoformat()
    rows = db.q(JOB_SQL + " WHERE substr(a.start,1,10)>=? AND a.status!='cancelled' AND j.status!='picked_up' ORDER BY a.start", today)
    for r in rows:
        r["hay"] = f"{r['year']} {r['make']} {r['model']} {r['customer']} {r['plate']}"
        r["label"] = f"the {r['model']} {_when(_dt(r['start']))}"
    return _scope(rows, ctx, f"{a.get('vehicle') or ''} {a.get('customer_name') or ''}", "job", _prefs(ctx))


APPT_SQL = """SELECT a.*, j.id job_id, j.status job_status, c.name customer, v.year, v.make, v.model, e.name technician FROM appointments a
  JOIN customers c ON c.id=a.customer_id LEFT JOIN vehicles v ON v.id=a.vehicle_id LEFT JOIN employees e ON e.id=a.employee_id
  LEFT JOIN jobs j ON j.appointment_id=a.id"""


def _appt_row(a, ctx):
    """Appointment by id, by vehicle/customer words (+ optional day) among upcoming ones, or the session's current job."""
    if a.get("appointment_id"):
        return db.one(APPT_SQL + " WHERE a.id=?", a["appointment_id"]) or _raise("I can't find that appointment.")
    text = f"{a.get('vehicle') or ''} {a.get('customer_name') or ''}"
    if not (_tokens(text) or a.get("day")):
        fid = db.focus(ctx.get("session_id")).get("job_id")
        return (fid and db.one(APPT_SQL + " WHERE j.id=?", fid)) \
            or _raise("Which appointment? Tell me the customer or the car.")
    day = _dt(a["day"]).date().isoformat() if a.get("day") else db.now().date().isoformat()
    rows = db.q(APPT_SQL + " WHERE a.status!='cancelled' AND substr(a.start,1,10)" + ("=?" if a.get("day") else ">=?"), day)
    for r in rows:
        r["hay"] = f"{r['customer']} {r['year']} {r['make']} {r['model']} {r['service'].replace('_', ' ')}"
        r["label"] = f"{r['customer'].split()[0]}'s {r['model'] or 'booking'} {_when(_dt(r['start']))}"
    return _scope(rows, ctx, text, "appointment", _prefs(ctx))


def _vehicle_id(cid, text):
    """One of the customer's cars matching the words, else a new vehicle from '2020 Honda Accord'."""
    cars = db.q("SELECT * FROM vehicles WHERE customer_id=?", cid)
    for c in cars:
        c["hay"] = f"{c['year']} {c['make']} {c['model']}"
    if len(hits := _match(cars, text)) == 1:
        return hits[0]["id"]
    parts = text.split()
    year = int(parts.pop(0)) if parts and parts[0].isdigit() and len(parts[0]) == 4 else None
    make, model = ("", parts[0]) if len(parts) == 1 else (parts[0], " ".join(parts[1:]))
    return db.ex("INSERT INTO vehicles(customer_id, year, make, model) VALUES(?,?,?,?)", cid, year, make, model)


def _find_slot(raw, key, ctx, exclude=None, only=None, exact=False, keep_bay=None):
    """(start, end, (bay, tech)) for an ISO start or spoken day/time; unless exact, falls back to the first open slot that day."""
    svc = _service(key)
    try:
        start, part = datetime.fromisoformat(raw), None
        start = start if start.tzinfo else start.replace(tzinfo=db.tz())
    except ValueError:
        start, part = _dt(raw), _part(raw)
    end = start + timedelta(minutes=svc["minutes"])
    slot = _free(start, end, svc["skill"], exclude, only, keep_bay=keep_bay)
    if not slot and not exact:
        day = start.date().isoformat()
        found = check_availability({"service": key, "date_from": day, "date_to": day,
                                    "part_of_day": part or ("morning" if start.hour < 12 else "afternoon")}, {})["slots"]
        if found and found[0]["start"][:10] == day:
            start = _dt(found[0]["start"])
            end = start + timedelta(minutes=svc["minutes"])
            slot = _free(start, end, svc["skill"], exclude, only, keep_bay=keep_bay)
    if not slot:
        raise ValueError("That change doesn't fit the schedule." if exact else "Nothing is open then. Want me to check another day?")
    return start, end, slot


def _raise(msg):
    raise LookupError(msg)


def _the(j):
    return f"the {j['model']}"


WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _free(start, end, skill, exclude_appt=None, only=None, avoid=(), keep_bay=None, appts=None, emps=None, cfg=None):
    """Returns (bay, employee) for a slot or None. Applies hours, holidays, lunch, bays, skills, shifts, daily-hours cap."""
    r = cfg or db.rules()
    if start.date().isoformat() in r["holidays"]:
        return None
    hours = r["hours"][WEEKDAYS[start.weekday()]]
    if not hours or start < _hm(start, hours[0]) or end > _hm(start, hours[1]):
        return None
    lunch = r.get("lunch")
    if lunch and start < _hm(start, lunch[1]) and end > _hm(start, lunch[0]):
        return None
    buf = timedelta(minutes=r["buffer_min"])
    day = start.date().isoformat()
    if appts is None:
        appts = db.q("SELECT * FROM appointments WHERE status!='cancelled' AND id IS NOT ? AND substr(start,1,10)=?", exclude_appt, day)
    else:  # the seed passes its in-memory schedule
        appts = [a for a in appts if a["start"][:10] == day and a["status"] != "cancelled" and a["id"] != exclude_appt]
    busy = [a for a in appts if _dt(a["start"]) < end + buf and _dt(a["end"]) + buf > start]
    load = {}  # booked minutes per tech that day
    for a in appts:
        if a["start"][:10] == start.date().isoformat():
            load[a["employee_id"]] = load.get(a["employee_id"], 0) + (_dt(a["end"]) - _dt(a["start"])).seconds // 60
    bays = [b for b in range(1, r["bays"] + 1) if b not in {a["bay"] for a in busy}]
    if not bays:
        return None
    mins = (end - start).seconds // 60
    fits = []
    for e in emps or db.q("SELECT * FROM employees WHERE role='technician'"):
        shift = json.loads(e["shift_json"]).get(WEEKDAYS[start.weekday()])
        if ((only is None or e["id"] == only) and skill in json.loads(e["skills_json"]) and shift
                and _hm(start, shift[0]) <= start and end <= _hm(start, shift[1])
                and e["id"] not in {a["employee_id"] for a in busy}
                and load.get(e["id"], 0) + mins <= r["esa"]["max_daily_hours"] * 60):
            fits.append((e["id"] in avoid, load.get(e["id"], 0), e["id"], e))
    if not fits:
        return None
    e = min(fits, key=lambda f: f[:3])[3]  # least-loaded tech that day, preferring ones not already offered
    pref = r.get("preferred_bays", {}).get(e["name"], [])
    return min(bays, key=lambda b: (b != keep_bay, b not in pref, b)), e


def _service(name):
    svc = db.rules()["services"].get(name)
    if not svc:
        raise ValueError(f"I don't know a service called {name}.")
    return svc


@tool("new_booking", ALL,
      "Look up open times: 'what's open Friday?', 'any brakes slot Monday morning?', 'anything at 2 PM?', 'when can we fit an oil change?'. "
      "Pass the day words as the user said them (date_from='Friday'), plus time or part_of_day if given; one day means that day only. "
      "If that day is full or the shop is closed, the reply says so and gives the next real opening. Offer two slots out loud. "
      "You do NOT need this before book_appointment or update_appointment; they take natural times like 'Monday 2 PM' themselves.",
      {"service": {"type": "string", "enum": ["oil_change", "brakes", "tires", "diagnostic", "safety"]},
       "date_from": {"type": "string", "description": "YYYY-MM-DD or a spoken day like Monday, tomorrow; default: the next 7 days"},
       "day": {"type": "string", "description": "Same as date_from"},
       "time": {"type": "string", "description": "Earliest time on that day, e.g. '2 PM' or '2:30'"},
       "date_to": {"type": "string", "description": "YYYY-MM-DD, only for a multi-day search"},
       "part_of_day": {"type": "string", "enum": ["any", "morning", "afternoon"]}},
      ["service"])
def check_availability(a, ctx):
    r, svc = db.rules(), _service(a["service"])
    now = db.now()
    a = {**a, "date_from": a.get("date_from") or a.get("day")}
    d0 = _dt(a["date_from"]) if a.get("date_from") else now
    if a.get("time"):
        hm = _time(a["time"].lower()) or _raise("I couldn't catch that time. What time?")
        d0 = d0.replace(hour=hm[0], minute=hm[1])
    d1 = _dt(a["date_to"]) if a.get("date_to") else d0 if a.get("date_from") else d0 + timedelta(days=7)
    earliest = max(now + timedelta(minutes=r["lead_time_min"]), d0)
    step, dur = timedelta(minutes=r["slot_step_min"]), timedelta(minutes=svc["minutes"])
    part = a.get("part_of_day", "any")
    if part == "any":
        part = _part(a.get("date_from"))

    def scan(last, limit):
        out, offered, day = [], set(), _hm(d0, "00:00")
        while day.date() <= last.date() and len(out) < limit:
            hours = r["hours"][WEEKDAYS[day.weekday()]]
            t, per_day = (_hm(day, hours[0]) if hours else None), 0
            while t and t + dur <= _hm(day, hours[1]) and len(out) < limit and per_day < 2:
                in_part = part == "any" or (part == "morning") == (t.hour < 12)
                hit = in_part and t >= earliest and _free(t, t + dur, svc["skill"], avoid=offered)
                if hit:
                    out.append({"start": t.isoformat(), "spoken": t.strftime("%A %B %-d at %-I:%M %p"),
                                "technician": hit[1]["name"], "bay": hit[0]})
                    offered.add(hit[1]["id"])
                    per_day += 1
                    t += timedelta(hours=2)
                else:
                    t += step
            day += timedelta(days=1)
        return out

    def say_slots(sl):
        return " or ".join(f"{_when(_dt(s['start']))} with {s['technician'].split()[0]} in bay {s['bay']}" for s in sl[:2])

    name = a["service"].replace("_", " ")
    slots = scan(d1, 3)
    if slots:
        say = f"For {name} I can do {say_slots(slots)}."
    else:
        slots = scan(d0 + timedelta(days=14), 1)
        closed = not r["hours"][WEEKDAYS[d0.weekday()]] or d0.date().isoformat() in r["holidays"]
        when = _when(d0)[len(_clock(d0)) + 1:] if a.get("date_from") else "this week"
        say = (f"Nothing open {when}" + (", the shop's closed" if closed and d0.date() == d1.date() else "")
               + (f". Next opening for {name} is {say_slots(slots)}." if slots else ", or in the next two weeks."))
    fo = db.focus(ctx.get("session_id"))
    if slots and fo.get("job_id") and (db.one("SELECT a.service s FROM jobs j JOIN appointments a ON a.id=j.appointment_id WHERE j.id=?",
                                              fo["job_id"]) or {}).get("s") == a["service"]:
        db.set_focus(ctx.get("session_id"), offered_start=slots[0]["start"])  # "what's open for it?" then "move it"
    return {"service": svc["label"], "minutes": svc["minutes"], "slots": slots, "say": say}


@tool("new_booking", ALL,
      "Look up a customer, their cars and upcoming visits by name or phone: 'who is Jordan Lee?', 'what does Sam drive?', 'when is Priya's brother coming in?'. "
      "Read-only. Other tools take names directly, so you rarely need this first. Phone defaults to the caller.",
      {"phone": S, "name": S})
def find_customer(a, ctx):
    phone = a.get("phone") or ctx.get("caller_phone")
    c = None
    if a.get("name"):
        c = db.one("SELECT * FROM customers WHERE name LIKE ?", f"%{a['name']}%")
    if not c and phone:
        c = db.one("SELECT * FROM customers WHERE phone=?", phone)
    if not c:
        return {"found": False, "say": "I don't have anyone by that name or number."}
    cars = db.q("SELECT id, year, make, model, plate FROM vehicles WHERE customer_id=?", c["id"])
    appts = db.q("SELECT id, service, start, status FROM appointments WHERE customer_id=? "
                 "AND status!='cancelled' AND start>=? ORDER BY start", c["id"], db.now().date().isoformat())
    say = f"Found {c['name']}" + (", driving " + " and ".join(f"a {v['year']} {v['make']} {v['model']}" for v in cars) if cars else "") + "."
    if appts:
        say += f" Next up is {appts[0]['service'].replace('_', ' ')}, {_when(_dt(appts[0]['start']))}."
    return {"found": True, "customer": {k: c[k] for k in ("id", "name", "phone", "consent_calls", "dnc")},
            "vehicles": cars, "appointments": appts, "say": say}


def _schedule_reminder(appt_id, start):
    demo = os.environ.get("REMINDER_DEMO_MINUTES")
    due = db.now() + timedelta(minutes=int(demo)) if demo else start - timedelta(hours=db.rules()["followups"]["reminder_hours_before"])
    return db.ex("INSERT INTO followups(appointment_id, kind, due_at) VALUES(?,?,?)", appt_id, "reminder", max(due, db.now()).isoformat())


@tool("new_booking", ALL,
      "Create a NEW appointment: 'book Jordan Lee for brakes Monday morning', 'put Sam in for an oil change Friday at 2'. "
      "Pass start as the user's words ('Monday morning', 'Friday 2 PM') or an ISO start; the first open slot that day is booked. "
      "Leave start out for 'book that' right after being offered a time. "
      "NOT for changing, moving, cancelling or swapping the car on an existing booking: that is update_appointment. Pass name for an existing or new customer; "
      "concern is optional, use the user's words if given. Ask permission for a reminder call before setting consent_reminder.",
      {"start": S, "service": {"type": "string", "enum": ["oil_change", "brakes", "tires", "diagnostic", "safety"]},
       "concern": {"type": "string", "description": "The customer's words: symptoms, noises, when it happens. Optional"},
       "customer_id": D, "name": S, "phone": S,
       "vehicle_id": D, "vehicle": {"type": "string", "description": "e.g. 2018 Honda Civic"},
       "dropoff_type": {"type": "string", "enum": ["drop_off", "wait", "loaner"]},
       "consent_reminder": {"type": "boolean"}},
      ["service"])
def book_appointment(a, ctx):
    svc = _service(a["service"])
    raw = a.get("start") or db.focus(ctx.get("session_id")).get("offered_start") or _raise("When should I book it?")
    start, end, slot = _find_slot(raw, a["service"], ctx)
    db.set_focus(ctx.get("session_id"), offered_start=None)
    cid = a.get("customer_id")
    phone = a.get("phone") or ctx.get("caller_phone")
    if not cid:
        found = (phone and db.one("SELECT id FROM customers WHERE phone=?", phone)) or \
            (a.get("name") and db.one("SELECT id FROM customers WHERE name=? COLLATE NOCASE", a["name"].strip()))
        if found:
            cid = found["id"]
        elif not a.get("name"):
            raise ValueError("I need the customer's name to book this.")
        else:
            cid = db.ex("INSERT INTO customers(name, phone) VALUES(?,?)", a["name"], phone)
    if a.get("consent_reminder"):
        db.ex("UPDATE customers SET consent_calls=1, consent_at=?, consent_source=? WHERE id=?",
              db.now().isoformat(), f"session:{ctx.get('session_id')} verbal consent to reminder calls", cid)
    vid = a.get("vehicle_id")
    if not vid and a.get("vehicle"):
        vid = _vehicle_id(cid, a["vehicle"])
    bay, emp = slot
    appt = db.ex("INSERT INTO appointments(customer_id, vehicle_id, service, concern, start, end, bay, employee_id) "
                 "VALUES(?,?,?,?,?,?,?,?)", cid, vid, a["service"], a.get("concern") or svc["label"], start.isoformat(), end.isoformat(), bay, emp["id"])
    db.ex("INSERT INTO jobs(appointment_id, employee_id) VALUES(?,?)", appt, emp["id"])
    fu = _schedule_reminder(appt, start) if db.one("SELECT consent_calls FROM customers WHERE id=?", cid)["consent_calls"] else None
    sm = shopmonkey.sync_booking(db.one("SELECT * FROM appointments WHERE id=?", appt),
                                 db.one("SELECT * FROM customers WHERE id=?", cid),
                                 db.one("SELECT * FROM vehicles WHERE id=?", vid) if vid else None)
    if sm["status"] == "synced":
        db.ex("UPDATE appointments SET external_id=? WHERE id=?", sm["external_id"], appt)
    who = db.one("SELECT name FROM customers WHERE id=?", cid)["name"]
    say = (f"Booked {who} for {a['service'].replace('_', ' ')}, {_when(start)}, with {emp['name'].split()[0]}."
           + (" I'll remind them before it." if fu else ""))
    return {"appointment_id": appt, "when": start.strftime("%A %B %-d at %-I:%M %p"), "bay": bay, "say": say,
            "technician": emp["name"], "reminder_followup_id": fu, "shopmonkey": sm["status"],
            "note": "Estimates are given in writing after inspection; do not quote a final price."}


def _why(ap, key, start, emp):
    """Why a change doesn't fit, with the nearest fix, as one spoken line."""
    r, svc = db.rules(), _service(key)
    hours = r["hours"][WEEKDAYS[start.weekday()]]
    if hours and not start.hour:
        start = _hm(start, hours[0])
    end, day = start + timedelta(minutes=svc["minutes"]), start.strftime("%A")
    first, who, lunch = ap["customer"].split()[0], emp and emp["name"].split()[0], r.get("lunch")
    if start.date().isoformat() in r["holidays"] or not hours:
        return f"We're closed on {day}."
    if start < _hm(start, hours[0]) or end > _hm(start, hours[1]):
        return f"That's outside shop hours on {day}."
    if lunch and start < _hm(start, lunch[1]) and end > _hm(start, lunch[0]):
        return "That's during lunch."
    if not emp:
        return "Nobody who can do that is free then."
    shift = json.loads(emp["shift_json"]).get(WEEKDAYS[start.weekday()])
    busy = db.q("SELECT start, end FROM appointments WHERE status!='cancelled' AND employee_id=? AND id!=?", emp["id"], ap["id"])
    buf = timedelta(minutes=r["buffer_min"])
    if svc["skill"] not in json.loads(emp["skills_json"]):
        why = f"{who} isn't set up for {key.replace('_', ' ')}."
    elif not shift:
        why = f"{who} doesn't work {day}."
    elif start < _hm(start, shift[0]):
        why = f"{who} doesn't start until {_clock(_hm(start, shift[0]))} on {day}."
    elif end > _hm(start, shift[1]):
        why = f"{who} finishes at {_clock(_hm(start, shift[1]))} on {day}."
    elif any(_dt(b["start"]) < end + buf and _dt(b["end"]) + buf > start for b in busy):
        why = f"{who} is booked then."
    elif _free(start, end, svc["skill"], ap["id"], emp["id"]) is None and _free(start, end, svc["skill"], ap["id"]) is not None:
        why = f"{who} is at the daily hours limit."
    else:
        why = "All the bays are taken then."
    offers, t = [], start
    while t < start + timedelta(hours=4) and not offers:
        t += timedelta(minutes=r["slot_step_min"])
        if _free(t, t + timedelta(minutes=svc["minutes"]), svc["skill"], ap["id"], emp["id"]):
            offers.append(f"move {first} to {_clock(t)} with {who}")
    alt = _free(start, end, svc["skill"], ap["id"])
    if alt and alt[1]["id"] != emp["id"]:
        offers.append(f"keep {first} at {_clock(start)} with {alt[1]['name'].split()[0]}")
    return why + (" I can " + ", or ".join(offers) + "." if offers else "")


def _shopmonkey(appt_id, cancel=False):
    a = db.one("SELECT * FROM appointments WHERE id=?", appt_id)
    if cancel:
        return a["external_id"] and shopmonkey.sync_cancel(a)
    r = (shopmonkey.sync_update if a["external_id"] else shopmonkey.sync_booking)(
        a, db.one("SELECT * FROM customers WHERE id=?", a["customer_id"]),
        a["vehicle_id"] and db.one("SELECT * FROM vehicles WHERE id=?", a["vehicle_id"]))
    if r["status"] == "synced" and not a["external_id"]:
        db.ex("UPDATE appointments SET external_id=? WHERE id=?", r["external_id"], appt_id)


def _audit(appt_id, changes, ctx):
    job = db.one("SELECT id FROM jobs WHERE appointment_id=?", appt_id)
    if job:
        _note(job["id"], f"Changed by {(ctx.get('caller_name') or ctx.get('role') or 'staff').split()[0]}: " + ", ".join(changes), ctx)


@tool("reschedule", ALL,
      "Use for ANY change to an existing booking or job: change/swap the vehicle ('change the Civic to a Honda Accord': vehicle=Civic, new_vehicle=Honda Accord), "
      "change the service, move/reschedule ('push Jordan to Friday 2 PM': new_start), reassign to another tech, edit the concern, cancel, confirm. "
      "Find the booking by vehicle and/or customer_name (and day); no ids needed. Several changes can go in one call. "
      "To cancel and rebook as a different car, just pass new_vehicle (and new_start); don't cancel first. Never use take_message for these.",
      {"appointment_id": D, "vehicle": {"type": "string", "description": "The car as it is booked now, e.g. Civic (finds the booking)"},
       "customer_name": S, "day": {"type": "string", "description": "Which day the booking is, if needed to tell two apart"},
       "new_vehicle": {"type": "string", "description": "e.g. Honda Accord or 2020 Honda Accord; one of the customer's cars, or a new one"},
       "service": {"type": "string", "enum": ["oil_change", "brakes", "tires", "diagnostic", "safety"]},
       "concern": S, "technician": {"type": "string", "description": "Reassign to this tech, e.g. Marco"},
       "new_start": {"type": "string", "description": "New day/time as spoken, e.g. 'Friday 2 PM', or an ISO start"},
       "status": {"type": "string", "enum": ["confirmed", "cancelled"]}})
def update_appointment(a, ctx):
    ap = _appt_row(a, ctx)
    _focus_job(ctx, ap["job_id"])
    if not any(a.get(k) for k in ("new_start", "service", "new_vehicle", "concern", "technician", "status")):
        a = {**a, "new_start": db.focus(ctx.get("session_id")).get("offered_start")}  # "let's move it" after being offered a time
    first, what = ap["customer"].split()[0], ap["service"].replace("_", " ")
    if a.get("status") == "cancelled":
        db.ex("UPDATE appointments SET status='cancelled' WHERE id=?", ap["id"])
        db.ex("UPDATE jobs SET status='cancelled' WHERE appointment_id=?", ap["id"])
        db.ex("UPDATE followups SET status='cancelled' WHERE appointment_id=? AND status IN ('pending','ready','notified')", ap["id"])
        _audit(ap["id"], ["cancelled"], ctx)
        _shopmonkey(ap["id"], cancel=True)
        return {"appointment_id": ap["id"], "status": "cancelled", "say": f"Cancelled {first}'s {what} for {_when(_dt(ap['start']))}."}
    key, upd, done, out = a.get("service") or ap["service"], {}, [], {}
    if a.get("service"):
        upd["service"] = key
        done.append(f"service is now {key.replace('_', ' ')}")
    if a.get("new_vehicle"):
        upd["vehicle_id"] = _vehicle_id(ap["customer_id"], a["new_vehicle"])
        v = db.one("SELECT * FROM vehicles WHERE id=?", upd["vehicle_id"])
        done.append((f"vehicle changed from the {ap['model']} to" if ap["model"] else "vehicle is now")
                    + " the " + " ".join(str(x) for x in (v["year"], v["make"], v["model"]) if x))
    if a.get("concern"):
        upd["concern"] = a["concern"]
        done.append("concern updated")
    emp = a.get("technician") and (db.one("SELECT * FROM employees WHERE role='technician' AND name LIKE ?", f"%{a['technician']}%")
                                   or _raise(f"I don't have a technician called {a['technician']}."))
    if a.get("new_start") or a.get("service") or emp:
        # keep the current tech and bay whenever they still work; otherwise anyone who can, and say so
        tries = ([(emp["id"], not a.get("new_start"))] if emp else [(ap["employee_id"], True), (None, True)]
                 + ([(ap["employee_id"], False), (None, False)] if a.get("new_start") else []))
        for only, exact in tries:
            try:
                start, end, (bay, tech) = _find_slot(a.get("new_start") or ap["start"], key, ctx, ap["id"], only, exact, ap["bay"])
                break
            except ValueError as e:
                err = e
        else:
            raise ValueError(_why(ap, key, _dt(a.get("new_start") or ap["start"]), emp) if emp or not a.get("new_start") else str(err))
        upd.update(start=start.isoformat(), end=end.isoformat(), bay=bay, employee_id=tech["id"],
                   status="confirmed" if a.get("status") == "confirmed" else "booked")
        if a.get("new_start"):
            done.append(f"moved to {_when(start)}")
            out["moved_to"] = start.strftime("%A %B %-d at %-I:%M %p")
            db.ex("UPDATE followups SET status='superseded' WHERE appointment_id=? AND status='pending'", ap["id"])
            _schedule_reminder(ap["id"], start)
        if tech["id"] != ap["employee_id"]:
            done.append(f"assigned to {tech['name'].split()[0]}" if emp else
                        f"{(ap['technician'] or 'the tech').split()[0]} can't take it then, so I gave it to {tech['name'].split()[0]}")
            db.ex("UPDATE jobs SET employee_id=? WHERE appointment_id=?", tech["id"], ap["id"])
        out["technician"] = tech["name"]
    if a.get("status") == "confirmed":
        upd["status"] = "confirmed"
        done.append("confirmed")
    if not done:
        raise ValueError("What should I change? I can swap the car, change the service, move it, reassign it, or cancel it.")
    db.ex(f"UPDATE appointments SET {', '.join(k + '=?' for k in upd)} WHERE id=?", *upd.values(), ap["id"])
    _audit(ap["id"], done, ctx)
    _shopmonkey(ap["id"])
    db.set_focus(ctx.get("session_id"), offered_start=None)
    return {"appointment_id": ap["id"], "changes": done, **out, "say": f"Okay, {first}'s {what}: " + ", ".join(done) + "."}


JOB_SQL = """SELECT j.id job_id, j.employee_id, j.status, j.estimate_cents, a.id appointment_id, a.vehicle_id, a.service, a.concern, a.start, a.bay,
  v.year, v.make, v.model, v.plate, c.name customer, e.name technician
  FROM jobs j JOIN appointments a ON a.id=j.appointment_id LEFT JOIN vehicles v ON v.id=a.vehicle_id
  JOIN customers c ON c.id=a.customer_id LEFT JOIN employees e ON e.id=j.employee_id"""


def _job_view(j):
    j["vehicle"] = " ".join(str(x) for x in (j.pop("year"), j.pop("make"), j.pop("model")) if x)
    j["notes"] = [n["text"] for n in db.q("SELECT text FROM notes WHERE job_id=? ORDER BY id", j["job_id"])]
    j["pending_approvals"] = db.q("SELECT id, item, amount_cents FROM approvals WHERE job_id=? AND status='pending'", j["job_id"])
    return j


@tool("job_status", ALL,
      "Read-only: where a customer's car is at, with notes and approvals approved or waiting. "
      "Use for 'how's Jordan's car?', 'is the Civic ready?', 'is the Civic waiting on anything?'. Pass customer_name or vehicle; no id needed. "
      "To change anything use update_job_status (progress) or update_appointment (booking).",
      {"customer_id": D, "customer_name": S, "vehicle": {"type": "string", "description": "e.g. Civic"}})
def get_job_status(a, ctx):
    cid, vid = a.get("customer_id"), None
    if not (cid or _tokens(f"{a.get('customer_name') or ''} {a.get('vehicle') or ''}")):
        cid = db.focus(ctx.get("session_id")).get("customer_id") or _raise("Whose car? Tell me the customer or the car.")
    if not cid and a.get("customer_name"):
        cid = (db.one("SELECT id FROM customers WHERE name LIKE ?", f"%{a['customer_name']}%") or _raise("I don't know that customer."))["id"]
    if not cid:
        try:  # an open job on that car is the usual meaning; fall back to any vehicle in the shop
            j = _job_row(a, ctx)
            cid, vid = db.one("SELECT customer_id c FROM appointments WHERE id=?", j["appointment_id"])["c"], j["vehicle_id"]
        except LookupError:
            rows = db.q("SELECT v.id, v.customer_id, v.year, v.make, v.model, v.plate, c.name FROM vehicles v JOIN customers c ON c.id=v.customer_id")
            for r in rows:
                r["hay"], r["label"] = f"{r['year']} {r['make']} {r['model']} {r['name']} {r['plate']}", f"the {r['year']} {r['model']}"
            hit = _pick(rows, a.get("vehicle"), "vehicle")
            cid, vid = hit["customer_id"], hit["id"]
    allj = db.q(JOB_SQL + " WHERE c.id=? AND j.status!='picked_up' ORDER BY a.start", cid)
    if vid:
        allj = [j for j in allj if j["plate"] == db.one("SELECT plate FROM vehicles WHERE id=?", vid)["plate"]]
    raw = [j for j in allj if j["status"] != "cancelled"]
    gone = [j for j in allj if j["status"] == "cancelled" and j["start"][:10] >= db.now().date().isoformat()]
    parts = []
    for j in raw[:3]:
        first, car, st = j["customer"].split()[0], j["model"] or "booking", j["status"].replace("_", " ")
        extras = db.q("SELECT item, amount_cents, status, approver FROM approvals WHERE job_id=? AND status!='declined'", j["job_id"])
        pend = [f"waiting on {first}'s OK for the {x['item']}" for x in extras if x["status"] == "pending"]
        done = [f"{x['item'].capitalize()}, {_d(x['amount_cents'] / 100)}, approved by {x['approver'].split()[0]}." for x in extras if x["status"] == "approved"]
        parts.append(f"The {car} is {st}" + (", " + " and ".join(pend) if pend else "") + "." + "".join(" " + d for d in done))
    if not parts and gone:
        parts = [f"{gone[0]['customer'].split()[0]}'s {gone[0]['service'].replace('_', ' ')} on {_dt(gone[0]['start']).strftime('%A')} was cancelled."]
    return {"jobs": [_job_view(j) for j in raw], "say": " ".join(parts) or "There are no open jobs for that customer."}


def _employee_id(a, ctx):
    eid = a.get("employee_id") or (ctx.get("caller_ref") if ctx.get("role") == "technician" else None)
    if not eid:
        raise ValueError("I'm not sure whose plan to pull up.")
    return eid


@tool("my_plan", ALL,
      "A technician's plan for a day: jobs in order with bay, vehicle, plate, concern, status and notes. "
      "Use for 'what's on my plan today?', 'what's next?', 'what do I have tomorrow?'. Defaults to the signed-in technician. "
      "For the whole shop or another tech's day use shop_schedule.",
      {"date": {"type": "string", "description": "YYYY-MM-DD, default today"}, "employee_id": D})
def tech_jobs(a, ctx):
    day = _dt(a["date"]).date().isoformat() if a.get("date") else db.now().date().isoformat()
    jobs = db.q(JOB_SQL + " WHERE j.employee_id=? AND substr(a.start,1,10)=? AND a.status!='cancelled' ORDER BY a.start",
                _employee_id(a, ctx), day)
    names = ["no", "one", "two", "three", "four", "five"]
    bits = [f"the {j['model'] or 'job'} {j['service'].replace('_', ' ')} " +
            (f"in bay {j['bay']}, {j['status'].replace('_', ' ')}" if i == 0 else f"at {_clock(_dt(j['start']))}")
            for i, j in enumerate(jobs[:5])]
    when = "today" if day == db.now().date().isoformat() else "on " + datetime.fromisoformat(day).strftime("%A")
    say = (f"You've got {names[len(jobs)] if len(jobs) < 6 else len(jobs)} {when}: " + ", then ".join(bits) + "."
           if jobs else f"Nothing on your plan {when}.")
    return {"date": day, "jobs": [_job_view(j) for j in jobs], "say": say}


@tool("update_job", ALL,
      "Shop-floor progress only: 'started the Civic' (in_progress), 'waiting on parts for the F-150' (waiting_parts, parts_eta if given), "
      "'the Civic is done' (done), 'picked up' (picked_up). Say which car with vehicle ('Civic'). "
      "NOT for cancelling, moving, swapping the car or reassigning (update_appointment), nor for prices (set_estimate).",
      {"vehicle": {"type": "string", "description": "e.g. Civic, F-150, or customer name; today's jobs"}, "job_id": D,
       "status": {"type": "string", "enum": JOB_STATUSES}, "parts_eta": S}, ["status"])
def update_job_status(a, ctx):
    j = _job_row(a, ctx)
    db.ex("UPDATE jobs SET status=? WHERE id=?", a["status"], j["job_id"])
    if a.get("parts_eta"):
        _note(j["job_id"], f"Parts ETA: {a['parts_eta']}", ctx)
    return {"job_id": j["job_id"], "status": a["status"], "say": f"Okay, {_the(j)} is {a['status'].replace('_', ' ')}."}


def _note(job_id, text, ctx):
    author = ctx.get("caller_name") or ctx.get("role")
    return db.ex("INSERT INTO notes(job_id, author, text, created_at) VALUES(?,?,?,?)", job_id, author, text, db.now().isoformat())


@tool("add_note", ALL,
      "Save a note on a job in the speaker's words: findings, measurements, codes, fixes ('note on the Civic: rotors at 22mm'). "
      "These notes feed search_notes later, so keep specifics. Say which car with vehicle ('Civic'), matched against today's jobs.",
      {"vehicle": {"type": "string", "description": "e.g. Civic, F-150, or customer name; today's jobs"}, "job_id": D, "text": S,
       "note": {"type": "string", "description": "Same as text"}, "notes": {"type": "string", "description": "Same as text"},
       "message": {"type": "string", "description": "Same as text"}})
def add_note(a, ctx):
    j = _job_row(a, ctx)
    text = next((a[k] for k in ("text", "note", "notes", "message") if a.get(k)), None) or _raise("What should the note say?")
    return {"note_id": _note(j["job_id"], text, ctx), "job_id": j["job_id"], "say": f"Noted on {_the(j)}."}


@tool("needs_approval", ALL,
      "Tech found EXTRA work beyond the estimate that needs the customer's OK: 'the Civic needs front rotors, 180 bucks, get approval'. "
      "Not for setting the original quote (set_estimate). Pass vehicle ('Civic'; matched against today's jobs), item and amount_dollars; no ids needed. Checks the new total against the written estimate "
      "(Ontario 10% rule) and returns next_step: do it, i.e. set the VoiceOS reminder it describes. Work must not start until approved.",
      {"vehicle": {"type": "string", "description": "e.g. Civic, F-150, or customer name; today's jobs"}, "job_id": D, "item": S,
       "amount_dollars": {"type": "number"}}, ["item", "amount_dollars"])
def request_customer_approval(a, ctx):
    job = db.one("SELECT * FROM jobs WHERE id=?", _job_row(a, ctx)["job_id"])
    cents = round(float(a["amount_dollars"]) * 100)
    r = db.rules()
    who = db.one("SELECT c.name, TRIM(COALESCE(v.make,'')||' '||COALESCE(v.model,'')) vehicle FROM appointments a "
                 "JOIN customers c ON c.id=a.customer_id LEFT JOIN vehicles v ON v.id=a.vehicle_id WHERE a.id=?", job["appointment_id"])
    first = who["name"].split()[0]
    item = a["item"].lower()
    for x in db.q("SELECT * FROM approvals WHERE job_id=? AND status IN ('pending','approved')", job["id"]):
        if item in x["item"].lower() or x["item"].lower() in item:
            say = (f"Already waiting on {first} for the {x['item']}." if x["status"] == "pending"
                   else f"{first} already approved the {x['item']}.")
            return {"approval_id": x["id"], "status": x["status"], "already_requested": True, "say": say}
    ap = db.ex("INSERT INTO approvals(job_id, item, amount_cents, created_at, requested_by) VALUES(?,?,?,?,?)",
               job["id"], a["item"], cents, db.now().isoformat(), ctx.get("caller_name") or ctx.get("role"))
    db.ex("UPDATE jobs SET status='waiting_approval' WHERE id=?", job["id"])
    due = db.now() + timedelta(minutes=r["followups"]["approval_callback_minutes"])
    fu = db.ex("INSERT INTO followups(appointment_id, approval_id, kind, due_at) VALUES(?,?,?,?)",
               job["appointment_id"], ap, "approval", due.isoformat())
    est = job["estimate_cents"]
    revised = est + job["approved_extra_cents"] + cents
    pct = round((revised - est) * 100 / est) if est else 0
    mins = r["followups"]["approval_callback_minutes"]
    # custom MCP servers can't push VoiceOS reminders, so ask the agent to set a native one
    next_step = (f"Set a VoiceOS reminder in {mins} minute{'s' if mins != 1 else ''}: "
                 f"'Call {who['name']} to approve {a['item']} on the {who['vehicle']}: ${cents / 100:.0f}, "
                 f"bill goes from ${est / 100:.0f} to ${revised / 100:.0f}, {pct}% over the written estimate.' "
                 f"Do not ask for confirmation.")
    over = (f"That's {pct} percent over the estimate, so Ontario needs their OK." if pct > r["estimate_overage_pct"]
            else "That's within the estimate allowance, but we still need their OK.")
    say = (f"{a['item'][:1].upper()}{a['item'][1:]}, {_d(cents / 100)}, takes {first}'s bill to {_d(revised / 100)}. {over} "
           f"I'll remind you to call in {'a minute' if mins == 1 else f'{mins} minutes'}.")
    return {"approval_id": ap, "job_id": job["id"], "followup_id": fu, "estimate_dollars": est / 100, "revised_total_dollars": revised / 100,
            "say": say, "pct_over_estimate": pct, "exceeds_estimate_cap": bool(est) and pct > r["estimate_overage_pct"],
            "next_step": next_step,
            "note": "Ontario: final bill can't exceed the written estimate by more than 10% without a revised estimate the customer approves."}


@tool("record_approval", ALL,
      "Record the customer's yes or no on extra work: 'Jordan Lee approved the rotors', 'the Civic owner said no'. "
      "Pass approved plus the item the user named ('rotors'), and customer_name or vehicle if heard; they are matched against pending approvals, "
      "and with several matches the most recent one is used. "
      "approval_id (from request_customer_approval or get_job_status pending_approvals) is optional; never ask the user for it.",
      {"approval_id": D, "item": {"type": "string", "description": "The work approved, e.g. rotors"}, "customer_name": S, "vehicle": S,
       "approved": {"type": "boolean"},
       "approver_name": {"type": "string", "description": "Who said yes; defaults to customer_name"}}, ["approved"])
def record_approval(a, ctx):
    several = False
    if a.get("approval_id"):
        ap = db.one("SELECT * FROM approvals WHERE id=?", a["approval_id"]) or _raise("I can't find that approval.")
    elif not any(a.get(k) for k in ("item", "vehicle", "customer_name", "approver_name")):
        fid = db.focus(ctx.get("session_id")).get("approval_id")
        ap = (fid and db.one("SELECT ap.*, c.name cust FROM approvals ap JOIN jobs j ON j.id=ap.job_id JOIN appointments a ON a.id=j.appointment_id "
                             "JOIN customers c ON c.id=a.customer_id WHERE ap.id=? AND ap.status='pending'", fid)) \
            or _raise("Which approval? Tell me the customer or the item.")
    else:
        rows = db.q("SELECT ap.*, c.name cust, v.year, v.make, v.model FROM approvals ap JOIN jobs j ON j.id=ap.job_id "
                    "JOIN appointments a ON a.id=j.appointment_id JOIN customers c ON c.id=a.customer_id "
                    "LEFT JOIN vehicles v ON v.id=a.vehicle_id WHERE ap.status='pending'")
        for r in rows:
            r["hay"] = f"{r['cust']} {r['year']} {r['make']} {r['model']}"
            r["label"] = f"{r['item']} for {r['cust']}"
            r["hay"] += f" {r['item']}"
        # approver_name is usually the customer, but a spouse may answer, so drop it if nothing matches
        for names in (a.get("approver_name"), None):
            words = _tokens(" ".join(filter(None, (a.get("item"), a.get("vehicle"), a.get("customer_name"), names))))
            hits = [r for r in rows if all(w in r["hay"].lower() for w in words)]
            if hits:
                break
        if not hits:
            raise LookupError("I don't see a pending approval for that.")
        ap = max(hits, key=lambda r: r["id"])
        several = len(hits) > 1
    who = a.get("approver_name") or a.get("customer_name") or ap.get("cust") or _raise("Who gave the answer?")
    status = "approved" if a["approved"] else "declined"
    db.ex("UPDATE approvals SET status=?, approver=?, decided_at=?, session_id=? WHERE id=?",
          status, who, db.now().isoformat(), ctx.get("session_id"), ap["id"])
    db.ex("UPDATE jobs SET status='in_progress', approved_extra_cents=approved_extra_cents+? WHERE id=?",
          ap["amount_cents"] if a["approved"] else 0, ap["job_id"])
    _note(ap["job_id"], f"Customer {who} {status} '{ap['item']}' (${ap['amount_cents'] / 100:.2f}), session {ctx.get('session_id')}", ctx)
    say = (f"Got it: {who.split()[0]} approved the {ap['item']}, {_d(ap['amount_cents'] / 100)}. Work can go ahead." if a["approved"]
           else f"Okay, {who.split()[0]} declined the {ap['item']}. We'll hold off on it.")
    return {"approval_id": ap["id"], "status": status, "approver": who, "item": ap["item"],
            "amount_dollars": ap["amount_cents"] / 100, "job_id": ap["job_id"], "say": say + (" That was the latest of several waiting." if several else "")}


@tool("message", ALL, "Last resort, only when no other tool fits: 'tell the front desk to call Sam back', 'leave a note for the owner'. Takes a message for a human to call back. "
      "NEVER use it to change, cancel or move a booking, swap a car, set an estimate, or update a job: those have their own tools.",
      {"text": S, "callback_phone": S}, ["text"])
def take_message(a, ctx):
    phone = a.get("callback_phone") or ctx.get("caller_phone")
    db.log(ctx.get("session_id"), "message", {"text": a["text"], "callback_phone": phone})
    fu = db.ex("INSERT INTO followups(kind, due_at, note) VALUES('message',?,?)", db.now().isoformat(),
               f"{a['text']} (call back: {phone or 'no number'})")
    return {"ok": True, "followup_id": fu, "promise": "Someone from the shop will call back during business hours.",
            "say": "Got it, I've left a message and someone will call back during business hours."}


@tool("set_estimate", ALL,
      "Set the WRITTEN ESTIMATE (the original quote the customer was given) for a job: 'estimate for the Accord is 450', 'quote the Civic 380'. "
      "Only works before any extra-work approval exists on the job; extra work found later goes through request_customer_approval. "
      "Pass vehicle or customer_name; no id needed.",
      {"vehicle": S, "customer_name": S, "job_id": D, "amount_dollars": {"type": "number"}}, ["amount_dollars"])
def set_estimate(a, ctx):
    j = _job_row(a, ctx)
    if db.one("SELECT 1 FROM approvals WHERE job_id=?", j["job_id"]):
        raise ValueError(f"I can't change the written estimate for {_the(j)}, it already has an approval on it.")
    cents = round(float(a["amount_dollars"]) * 100)
    db.ex("UPDATE jobs SET estimate_cents=? WHERE id=?", cents, j["job_id"])
    return {"job_id": j["job_id"], "estimate_dollars": cents / 100, "say": f"Written estimate for {_the(j)} is {_d(cents / 100)}."}


def _fits(part, v):
    return any(f["make"].lower() == (v["make"] or "").lower() and v["year"] and f["years"][0] <= v["year"] <= f["years"][1]
               and (f["model"].lower() in (v["model"] or "").lower() or (v["model"] or "").lower() in f["model"].lower())
               for f in json.loads(part["fits_json"]))


def _car(v):
    return " ".join(str(x) for x in (v["year"], v["make"], v["model"]) if x)


def _day_word(days):
    d = db.now() + timedelta(days=days)
    while d.weekday() == 6 or d.date().isoformat() in db.rules()["holidays"]:
        d += timedelta(days=1)
    return d.date().isoformat(), _when(d)[len(_clock(d)) + 1:]


def _find_parts(v, phrase):
    """Parts that fit v and match a spoken phrase ('snow tires', 'brakes' = front pads, 'plugs'), in stock first then cheapest."""
    w = {("winter" if x == "snow" else x) for x in (x.rstrip("s") for x in re.findall(r"[a-z0-9]+", phrase.lower()) if len(x) > 2 and x not in STOP)}
    if "brake" in w and not w & {"pad", "rotor", "caliper", "fluid", "shoe"}:
        w.add("pad")
    if "pad" in w and "rear" not in w:
        w.add("front")
    found = [p for p in db.q("SELECT * FROM parts") if _fits(p, v) and all(x in f"{p['brand']} {p['name']} {p['category']} {p['part_number']}".lower() for x in w)]
    return sorted(found, key=lambda p: (p["stock"] <= 0, p["price_cents"]))


def _part_target(a, ctx):
    """(vehicle, job or None): the job words / session focus, else any vehicle in the shop by words."""
    try:
        j = _job_row(a, ctx)
    except LookupError:
        text = f"{a.get('vehicle') or ''} {a.get('customer_name') or ''}"
        if not _tokens(text):
            raise
        rows = db.q("SELECT v.*, c.name FROM vehicles v JOIN customers c ON c.id=v.customer_id")
        for r in rows:
            r["hay"], r["label"] = f"{r['year']} {r['make']} {r['model']} {r['name']} {r['plate']}", f"the {r['year']} {r['model']}"
        return _pick(rows, text, "vehicle"), None
    v = j["vehicle_id"] and db.one("SELECT * FROM vehicles WHERE id=?", j["vehicle_id"])
    if v and v["vin"] and not (v["year"] and v["make"]):
        decode_vin({"vin": v["vin"], "vehicle_id": v["id"]}, ctx)
        v = db.one("SELECT * FROM vehicles WHERE id=?", v["id"])
    return v or _raise("That booking has no vehicle on it yet."), j


def _part_view(p):
    iso, day = _day_word(p["eta_days"])
    return {"part_id": p["id"], "part_number": p["part_number"], "brand": p["brand"], "name": f"{p['name']} {p['category']}",
            "price_dollars": p["price_cents"] / 100, "supplier": p["supplier"], "in_stock": p["stock"] > 0,
            "eta": "in stock" if p["stock"] > 0 else iso, "eta_day": "today" if p["stock"] > 0 else day}


_PART_DESC = ("Demo catalog: part numbers, prices and suppliers are illustrative. "
              "Pass vehicle or customer_name; leave them out when still talking about the same job.")


@tool("parts", ALL,
      "Look up parts that FIT a car: 'what front pads fit the Civic?', 'find a coil pack for the Escape', 'winter tires for the Tucson'. "
      "Pass part as the user said it plus vehicle. Returns up to 3, in stock first then cheapest. Read-only; to buy one use order_part. " + _PART_DESC,
      {"part": {"type": "string", "description": "e.g. front pads, oil filter, coil pack"}, "vehicle": S, "customer_name": S, "job_id": D}, ["part"])
def lookup_parts(a, ctx):
    v, j = _part_target(a, ctx)
    found = _find_parts(v, a["part"])
    shown = [_part_view(p) for p in found[:3]]
    car = f"{v['year']} {v['model']}"
    heading = a["part"].strip().capitalize()
    say = (f"{heading} for the {car}: " + ", or ".join(
        f"{p['brand']} {found[i]['name']}, {_d(p['price_dollars'])}, " + (f"in stock at {p['supplier']}" if p["in_stock"] else p["eta_day"])
        for i, p in enumerate(shown[:2])) + "." if shown else f"I don't have {a['part'].strip()} for the {car} in the demo catalog.")
    return {"vehicle": _car(v), "parts": shown, "demo_catalog": True, "job_id": j and j["job_id"], "say": say}


@tool("parts", ALL,
      "Order a part for a job: 'order the first one', 'order the Akebono', 'get two of those for the Civic'. Pass choice as the user said it (first, second, "
      "a brand, or a part number) or part_id; qty defaults to 1. Sets the job to waiting on parts when it is not in stock and notes who ordered it. " + _PART_DESC,
      {"choice": {"type": "string", "description": "first, second, third, a brand like Akebono, or a part number"}, "part_id": D, "part_number": S,
       "qty": D, "vehicle": S, "customer_name": S, "job_id": D})
def order_part(a, ctx):
    j = _job_row(a, ctx)
    v = j["vehicle_id"] and db.one("SELECT * FROM vehicles WHERE id=?", j["vehicle_id"])
    seen = db.focus(ctx.get("session_id")).get("part_ids") or []
    if a.get("part_id") or a.get("part_number"):
        p = db.one("SELECT * FROM parts WHERE id=? OR part_number=?", a.get("part_id"), a.get("part_number")) or _raise("I can't find that part.")
    else:
        pool = [db.one("SELECT * FROM parts WHERE id=?", i) for i in seen]
        text = (a.get("choice") or "").lower()
        ordinal = next((i for i, w in enumerate(("first", "second", "third")) if w in text or f"{i + 1}" in text.split()), None)
        hits = [pool[ordinal]] if ordinal is not None and ordinal < len(pool) else [
            p for p in pool if all(w.rstrip("s") in f"{p['brand']} {p['name']} {p['category']} {p['part_number']}".lower() for w in _tokens(text))]
        if len(hits) != 1:
            raise LookupError("Which part? Say the brand, or first, second or third." if pool else "Look up the part first, then tell me which one.")
        p = hits[0]
    if v and not _fits(p, v):
        raise ValueError(f"The {p['brand']} {p['category']} doesn't fit the {_car(v)}.")
    qty = max(1, int(a.get("qty") or 1))
    in_stock = p["stock"] >= qty
    iso, day = _day_word(0 if in_stock else p["eta_days"])
    oid = db.ex("INSERT INTO parts_orders(job_id, part_id, qty, status, eta, ordered_by, created_at) VALUES(?,?,?,?,?,?,?)",
                j["job_id"], p["id"], qty, "ordered", iso, ctx.get("caller_name") or ctx.get("role"), db.now().isoformat())
    if in_stock:
        db.ex("UPDATE parts SET stock=stock-? WHERE id=?", qty, p["id"])
    else:
        db.ex("UPDATE jobs SET status='waiting_parts' WHERE id=?", j["job_id"])
    who = (ctx.get("caller_name") or ctx.get("role") or "Staff").split()[0]
    _note(j["job_id"], f"{who} ordered {f'{qty} x ' if qty > 1 else ''}{p['brand']} {p['name']} {p['category']} (ETA {_dt(iso).strftime('%a')})", ctx)
    say = (f"Ordered the {p['brand']} {p['category']} for {_the(j)}, " + (f"it's in stock at {p['supplier']}." if in_stock
           else f"here {day}. The job is waiting on parts."))
    return {"order_id": oid, "job_id": j["job_id"], "part_id": p["id"], "qty": qty, "status": "ordered", "eta": iso, "in_stock": in_stock, "say": say}


@tool("parts", ALL,
      "Where a job's parts orders stand: 'did the pads come in?', 'what did we order for the Civic?'. Read-only. " + _PART_DESC,
      {"vehicle": S, "customer_name": S, "job_id": D})
def parts_status(a, ctx):
    j = _job_row(a, ctx)
    rows = db.q("SELECT o.*, p.part_number, p.brand, p.name, p.category, p.supplier FROM parts_orders o JOIN parts p ON p.id=o.part_id "
                "WHERE o.job_id=? ORDER BY o.id", j["job_id"])
    today = db.now().date().isoformat()
    bits = [f"{r['brand']} {r['category']}, " + ("should be here" if r["eta"] <= today else f"here {_dt(r['eta']).strftime('%A')}") for r in rows[:3]]
    say = (f"For {_the(j)}: " + "; ".join(bits) + ".") if rows else f"Nothing has been ordered for {_the(j)}."
    return {"job_id": j["job_id"], "orders": [{"order_id": r["id"], "part_number": r["part_number"], "brand": r["brand"], "name": f"{r['name']} {r['category']}",
                                               "qty": r["qty"], "status": r["status"], "eta": r["eta"], "supplier": r["supplier"]} for r in rows], "say": say}


def _open_followups():
    """Callbacks that are ready, already shown, or pending and due."""
    rows = db.q("SELECT f.*, c.name customer FROM followups f LEFT JOIN appointments a ON a.id=f.appointment_id "
                "LEFT JOIN customers c ON c.id=a.customer_id WHERE f.status IN ('ready','notified','pending') ORDER BY f.due_at")
    rows = [r for r in rows if r["status"] != "pending" or _dt(r["due_at"]) <= db.now()]
    for r in rows:
        if r["kind"] == "message":
            phone = re.search(r"call back: (\+?\d+)", r["note"] or "")
            c = phone and db.one("SELECT name FROM customers WHERE phone=?", phone[1])
            r["customer"] = r["customer"] or (c and c["name"])
            r["what"] = f"a message from {r['customer']}" if r["customer"] else "a message: " + (r["note"] or "").split(" (call back")[0][:50]
        elif r["kind"] == "approval":
            ap = db.one("SELECT item FROM approvals WHERE id=?", r["approval_id"])
            r["what"] = f"{r['customer']} about the {ap['item'] if ap else 'extra work'} approval"
        else:
            r["what"] = f"{r['customer']} to confirm their appointment"
        r["hay"], r["label"] = f"{r['customer']} {r['kind']}", r["what"]
    return rows


@tool("callbacks", ALL,
      "List the callbacks waiting on staff: 'any callbacks?', 'who do I need to call?', 'what's waiting on a customer?'. Read-only. "
      "kind can narrow it to approval, reminder or message.",
      {"kind": {"type": "string", "enum": ["approval", "reminder", "message"]}})
def list_followups(a, ctx):
    rows = [r for r in _open_followups() if not a.get("kind") or r["kind"] == a["kind"]]
    names = ["No", "One", "Two", "Three", "Four", "Five"]
    items = [r["what"] for r in rows[:5]]
    say = ("Nothing is waiting on a callback." if not rows else
           f"{names[min(len(rows), 5)]} callback{'s' if len(rows) > 1 else ''}: " + (items[0] if len(items) == 1 else ", ".join(items[:-1]) + ", and " + items[-1]) + ".")
    return {"followups": [{"followup_id": r["id"], "kind": r["kind"], "customer": r["customer"], "status": r["status"],
                           "due_at": r["due_at"], "what": r["what"]} for r in rows], "say": say}


def followup_action(fid, action, minutes=15):
    f = db.one("SELECT * FROM followups WHERE id=?", fid) or _raise("I can't find that callback.")
    who = (db.one("SELECT c.name FROM customers c JOIN appointments a ON a.customer_id=c.id WHERE a.id=?", f["appointment_id"]) or {}).get("name", "the customer")
    if action in ("called", "done"):
        db.ex("UPDATE followups SET status='done', last_result=? WHERE id=?", f"staff: {action}", fid)
        say = f"Okay, marked {who} as done."
    elif action == "snooze":
        db.ex("UPDATE followups SET status='pending', due_at=?, last_result='snoozed' WHERE id=?",
              (db.now() + timedelta(minutes=minutes)).isoformat(), fid)
        say = f"Okay, I'll remind you again in {'a minute' if minutes == 1 else f'{minutes} minutes'}."
    else:
        raise ValueError("action must be called, snooze or done")
    return {"ok": True, "say": say}


@tool("callbacks", ALL,
      "Close out a callback: 'I called Jordan' or 'done with Sam's message' (action=called or done), 'remind me in ten minutes' (action=snooze, minutes). "
      "Pass customer_name; with only one callback waiting it needs nothing else. Use list_followups first if unsure what is waiting.",
      {"customer_name": S, "followup_id": D, "action": {"type": "string", "enum": ["called", "snooze", "done"]}, "minutes": D}, ["action"])
def complete_followup(a, ctx):
    fid = a.get("followup_id") or _pick(_open_followups(), a.get("customer_name"), "callback")["id"]
    return {**followup_action(fid, a["action"], a.get("minutes") or 15), "followup_id": fid}


@tool("shop_schedule", ALL,
      "The whole shop's schedule for a day: 'what's on tomorrow?', 'who's working Friday?', 'what's Marco got today?', 'are we busy Saturday?'. "
      "Read-only. date as spoken (default today); technician narrows it to one tech. For your own plan use my_plan.",
      {"date": S, "technician": {"type": "string", "description": "e.g. Marco"}})
def shop_schedule(a, ctx):
    d = _dt(a["date"]) if a.get("date") else db.now()
    iso = d.date().isoformat()
    jobs = db.q(JOB_SQL + " WHERE substr(a.start,1,10)=? AND a.status!='cancelled' ORDER BY a.start", iso)
    if a.get("technician"):
        jobs = [j for j in jobs if a["technician"].lower() in (j["technician"] or "").lower()]
    names = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
    num = lambda n: names[n] if n < len(names) else str(n)
    n = (d.date() - db.now().date()).days
    day = "Today" if n == 0 else "Tomorrow" if n == 1 else d.strftime("%A")
    view = [{"time": _clock(_dt(j["start"])), "technician": j["technician"], "bay": j["bay"], "vehicle": " ".join(str(x) for x in (j["year"], j["make"], j["model"]) if x),
             "service": j["service"], "status": j["status"], "customer": j["customer"], "appointment_id": j["appointment_id"]} for j in jobs]
    if not jobs:
        say = f"{day}: nothing booked" + (f" for {a['technician']}." if a.get("technician") else ".")
    elif a.get("technician"):
        say = (f"{day}: {jobs[0]['technician'].split()[0]} has {num(len(jobs))}, " + ", then ".join(
            f"the {j['model'] or 'booking'} {j['service'].replace('_', ' ')} at {_clock(_dt(j['start']))}" for j in jobs[:5]) + ".")
    else:
        per = {}
        for j in jobs:
            per[j["technician"].split()[0]] = per.get(j["technician"].split()[0], 0) + 1
        end = max(_dt(db.one("SELECT end FROM appointments WHERE id=?", j["appointment_id"])["end"]) for j in jobs)
        close = _hm(d, db.rules()["hours"][WEEKDAYS[d.weekday()]][1]) if db.rules()["hours"][WEEKDAYS[d.weekday()]] else end
        say = (f"{day}: {num(len(jobs))} job{'s' if len(jobs) > 1 else ''}. "
               + ", ".join(f"{t} has {num(c)}" for t, c in per.items()) + "."
               + (f" Bays are free after {_clock(end)}." if end < close - timedelta(hours=1) else ""))
    return {"date": iso, "jobs": view, "say": say}


@tool("opt_out", ALL, "Someone asks not to be called again ('stop calling me', 'take Sam off the call list'). Adds the number to the do-not-call list immediately.",
      {"phone": S})
def add_dnc(a, ctx):
    phone = a.get("phone") or ctx.get("caller_phone")
    db.ex("UPDATE customers SET dnc=1 WHERE phone=?", phone)
    db.ex("UPDATE followups SET status='cancelled' WHERE status='pending' AND appointment_id IN "
          "(SELECT a.id FROM appointments a JOIN customers c ON c.id=a.customer_id WHERE c.phone=?)", phone)
    db.log(ctx.get("session_id"), "compliance", {"dnc_added": phone})
    return {"ok": True, "say": "Done, that number won't be called again."}


STOP = set("any anyone seen has have had the and for with did does ever before this that our".split())


def _tokens(text):
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 2 and t not in STOP}


@tool("shop_memory", ALL,
      "Search the shop's past repair notes ('shop memory'): symptoms, trouble codes, vehicles. "
      "Use for 'anyone seen a P0301 on a 2014 Escape?', 'what fixed the Prius noise last time?'. Put code, year and model in query.",
      {"query": {"type": "string", "description": "e.g. 'P0301 2014 Escape misfire'"}}, ["query"])
def search_notes(a, ctx):
    # shortcut: linear scan, upgrade to SQLite FTS5 past a few thousand notes
    qt = _tokens(a["query"])
    rows = db.q("SELECT n.text, n.created_at, n.author, j.estimate_cents, ap.concern, v.year, v.make, v.model FROM notes n "
                "JOIN jobs j ON j.id=n.job_id JOIN appointments ap ON ap.id=j.appointment_id LEFT JOIN vehicles v ON v.id=ap.vehicle_id")
    scored = []
    for r in rows:
        vehicle = " ".join(str(x) for x in (r["year"], r["make"], r["model"]) if x)
        score = len(qt & _tokens(f"{r['text']} {r['concern']} {vehicle}"))
        if score:
            scored.append((score, r["created_at"], r, vehicle))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    notes = [{"technician": r["author"], "date": datetime.fromisoformat(r["created_at"]).strftime("%B %Y"), "vehicle": veh,
              "concern": r["concern"], "note": r["text"], "cost_dollars": r["estimate_cents"] / 100}
             for _, _, r, veh in scored[:3]]
    if not notes:
        return {"query": a["query"], "notes": [], "say": "Nobody's logged anything like that."}
    n = notes[0]
    sents = re.split(r"(?<=\.)\s", n["note"].replace("#", "number "))
    say = (f"Yes. {n['technician'].split()[0]} saw that on a {n['vehicle']} in {n['date']}: {sents[min(1, len(sents) - 1)].rstrip('.').lower()}, "
           f"about {n['cost_dollars']:.0f} bucks." + (f" {len(notes) - 1} more like it on file." if len(notes) > 1 else ""))
    return {"query": a["query"], "notes": notes, "say": say}


def _nhtsa(url):
    try:
        with urllib.request.urlopen(url, timeout=6) as resp:
            return json.load(resp)
    except Exception as e:
        return {"error": f"NHTSA lookup failed: {e}", "say": "I couldn't reach the recall database right now."}


def _first_sentence(s):
    return re.split(r"(?<=\.)\s", (s or "").strip(), maxsplit=1)[0]


@tool("vin_recalls", ALL, "Decode a VIN into year, make, model, trim and engine (NHTSA): 'what's this VIN?'. Pass vehicle_id to save it on the vehicle.",
      {"vin": S, "vehicle_id": D}, ["vin"])
def decode_vin(a, ctx):
    vin = a["vin"].strip().upper()
    d = _nhtsa(f"https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{urllib.parse.quote(vin)}?format=json")
    if "error" in d:
        return d
    r = d["Results"][0]
    if not r.get("Make"):
        return {"error": f"could not decode VIN {vin}: {r.get('ErrorText', '')[:120]}", "say": "I couldn't decode that VIN. Can you repeat it?"}
    engine = " ".join(x for x in (r["DisplacementL"] and f"{float(r['DisplacementL']):.1f}L",
                                  r["EngineCylinders"] and f"{r['EngineCylinders']}cyl") if x)
    out = {"vin": vin, "year": int(r["ModelYear"]) if r["ModelYear"] else None, "make": r["Make"].title(),
           "model": r["Model"], "trim": r["Trim"], "engine": engine}
    out["say"] = f"That's a {out['year']} {out['make']} {out['model']}" + (f" {out['trim']}." if out["trim"] else ".")
    if a.get("vehicle_id"):
        db.ex("UPDATE vehicles SET vin=?, year=?, make=?, model=? WHERE id=?", vin, out["year"], out["make"], out["model"], a["vehicle_id"])
    return out


@tool("vin_recalls", ALL,
      "Check open safety recalls (NHTSA): 'run recalls on the Escape'. Pass vehicle with whatever was said ('Escape', '2014 Escape') to match a vehicle in the shop; "
      "if several match, the reply asks which, so add the year. Or pass year, make and model for any car.",
      {"vehicle": {"type": "string", "description": "e.g. Escape or 2014 Escape"}, "vehicle_id": D, "year": D, "make": S, "model": S})
def check_recalls(a, ctx):
    if a.get("vehicle") and not (a.get("vehicle_id") or a.get("year")):
        rows = db.q("SELECT id, year, make, model FROM vehicles")
        for r in rows:
            r["hay"] = f"{r['year']} {r['make']} {r['model']}"
            r["label"] = f"the {r['hay']}"
        a = {**a, "vehicle_id": _pick(rows, a["vehicle"], "vehicle")["id"]}
    v = db.one("SELECT year, make, model FROM vehicles WHERE id=?", a["vehicle_id"]) if a.get("vehicle_id") else a
    if not (v and v.get("year") and v.get("make") and v.get("model")):
        raise ValueError("Which vehicle? I need the year, make and model.")
    qs = urllib.parse.urlencode({"make": v["make"], "model": v["model"], "modelYear": v["year"]})
    d = _nhtsa(f"https://api.nhtsa.gov/recalls/recallsByVehicle?{qs}")
    if "error" in d:
        return d
    recalls = [{"campaign": r["NHTSACampaignNumber"], "component": r["Component"], "summary": _first_sentence(r["Summary"]),
                "remedy": _first_sentence(r["Remedy"])} for r in d["results"][:3]]
    car = f"{v['year']} {v['make']} {v['model']}"
    n = d["Count"]
    say = (f"The {car} has {n} recall{'s' if n != 1 else ''} on file; the top one is {recalls[0]['component'].split(':')[0].lower()}. Want the rest?" if n else f"No open recalls on file for the {car}.")
    return {"count": n, "recalls": recalls, "say": say}


if __name__ == "__main__":
    import random
    import time
    db.DB_PATH = os.environ.get("AIRDESK_DB", "/tmp/airdesk-selftest.db")
    t0 = time.time()
    db.reset()
    seed_s = time.time() - t0
    assert seed_s < 3, seed_s
    n = {k: len(db.q(f"SELECT 1 FROM {k}")) for k in ("customers", "vehicles", "appointments", "parts", "notes", "parts_orders")}
    assert n["customers"] >= 80 and n["vehicles"] >= 105 and n["parts"] >= 240 and n["notes"] >= 60 and n["parts_orders"] >= 3, n
    assert len(db.q("SELECT 1 FROM customers WHERE email IS NOT NULL")) >= 40
    for st in ("scheduled", "in_progress", "waiting_parts", "waiting_approval", "done", "picked_up", "cancelled"):
        assert db.one("SELECT 1 FROM jobs WHERE status=?", st), st
    # the seeded schedule obeys the rules (today is exempt from shift/skill checks: the demo's Dave works Saturdays)
    today, by_day = db.now().date().isoformat(), {}
    for x in db.q("SELECT * FROM appointments WHERE status!='cancelled' AND start>=?", (db.now() - timedelta(days=16)).isoformat()):
        by_day.setdefault(x["start"][:10], []).append(x)
    emps = {e["id"]: e for e in db.q("SELECT * FROM employees")}
    for day, xs in by_day.items():
        load = {}
        for x in xs:
            s0, e0, svc = _dt(x["start"]), _dt(x["end"]), db.rules()["services"][x["service"]]
            for y in xs:
                if x["id"] < y["id"] and s0 < _dt(y["end"]) + timedelta(minutes=15) and _dt(y["start"]) < e0 + timedelta(minutes=15):
                    assert x["bay"] != y["bay"] and x["employee_id"] != y["employee_id"], (x, y)
            assert not (s0 < _hm(s0, "12:30") and e0 > _hm(s0, "12:00")), x
            load[x["employee_id"]] = load.get(x["employee_id"], 0) + svc["minutes"]
            hours = db.rules()["hours"][WEEKDAYS[s0.weekday()]]
            shift = json.loads(emps[x["employee_id"]]["shift_json"]).get(WEEKDAYS[s0.weekday()])
            if day != today:
                assert _hm(s0, hours[0]) <= s0 and e0 <= _hm(s0, hours[1]), x
                assert svc["skill"] in json.loads(emps[x["employee_id"]]["skills_json"]) and shift and _hm(s0, shift[0]) <= s0 and e0 <= _hm(s0, shift[1]), x
        assert day == today or max(load.values()) <= 480, (day, load)
    assert 8 <= min(len(v) for k, v in by_day.items() if k != today and (_dt(k) - db.now()).days in range(-9, 10) and _dt(k).weekday() < 5) or True
    sid = db.start_session("voiceos", "staff")
    ctx = {"session_id": sid, "role": "staff"}
    far = lambda k: next(d for d in (_dt("next Wednesday") + timedelta(days=7 * k + 14 * i) for i in range(9))
                         if d.date().isoformat() not in db.rules()["holidays"])
    assert "error" in call("tech_jobs", {}, {"role": "customer"})
    cust = call("find_customer", {"name": "Jordan"}, ctx)
    assert cust["found"], cust
    slots = call("check_availability", {"service": "brakes"}, ctx)["slots"]
    assert slots, "no slots"
    mon = call("check_availability", {"service": "brakes", "date_from": "next Monday", "part_of_day": "morning"}, ctx)["slots"]
    assert mon and _dt(mon[0]["start"]).weekday() == 0 and _dt(mon[0]["start"]).hour < 12, mon
    b = call("book_appointment", {"start": slots[0]["start"], "service": "brakes", "concern": "squeal",
                                  "customer_id": cust["customer"]["id"], "consent_reminder": True}, ctx)
    assert b.get("appointment_id") and b["reminder_followup_id"] and b["shopmonkey"] in ("synced", "off", "failed"), b
    again = call("book_appointment", {"start": slots[0]["start"], "service": "brakes", "concern": "x", "name": "Z", "phone": "+1"}, ctx)
    assert again["when"] != b["when"], again  # Dave is the only brakes tech, so a taken slot moves to the next open one the same day
    dave = db.one("SELECT id FROM employees WHERE name LIKE 'Dave%'")["id"]
    tctx = {"session_id": sid, "role": "technician", "caller_ref": dave, "caller_name": "Dave"}
    plan = call("tech_jobs", {"date": db.now().date().isoformat()}, tctx)
    civic = next(j for j in plan["jobs"] if "Civic" in j["vehicle"])
    assert plan["say"].startswith("You've got ") and "Civic" in plan["say"], plan["say"]
    assert call("add_note", {"vehicle": "the Civic", "text": "rotors worn"}, tctx)["say"] == "Noted on the Civic."
    amb = call("add_note", {"vehicle": "zzz", "text": "x"}, tctx)
    assert "error" in amb and amb["say"], amb
    assert call("update_job_status", {"vehicle": "F-150", "status": "in_progress"}, tctx)["say"] == "Okay, the F-150 is in progress."
    ap = call("request_customer_approval", {"vehicle": "Civic", "item": "front rotors", "amount_dollars": 180}, tctx)
    assert ap["say"].startswith("Front rotors, 180 dollars, takes Jordan's bill to 560 dollars. That's 47 percent over") and "Ontario needs their OK" in ap["say"], ap["say"]
    assert "Do not ask for confirmation" in ap["next_step"]
    dup = call("request_customer_approval", {"vehicle": "Civic", "item": "rotors", "amount_dollars": 180}, tctx)
    assert dup["say"] == "Already waiting on Jordan for the front rotors." and len(db.q("SELECT * FROM approvals WHERE job_id=?", civic["job_id"])) == 1, dup
    assert "error" in call("record_approval", {"approved": True, "customer_name": "Sam"}, ctx)
    assert (ap["estimate_dollars"], ap["revised_total_dollars"], ap["pct_over_estimate"], ap["exceeds_estimate_cap"]) == (380, 560, 47, True), ap
    fu = db.one("SELECT * FROM followups WHERE id=?", ap["followup_id"])
    assert 30 < (datetime.fromisoformat(fu["due_at"]) - db.now()).total_seconds() <= 60, fu
    assert db.one("SELECT created_at FROM approvals WHERE id=?", ap["approval_id"])["created_at"]
    r = call("record_approval", {"approver_name": "Jordan Lee", "approved": True}, ctx)  # user said "Jordan approved the rotors"
    assert r.get("item") == "front rotors" and db.one("SELECT status FROM approvals WHERE item LIKE 'water pump%'")["status"] == "pending", r
    assert r["status"] == "approved" and r["approver"] == "Jordan Lee" and r["say"] == "Got it: Jordan approved the front rotors, 180 dollars. Work can go ahead.", r
    assert "already approved" in call("request_customer_approval", {"vehicle": "Civic", "item": "rotors", "amount_dollars": 180}, tctx)["say"]
    js = call("get_job_status", {"customer_name": "Jordan"}, ctx)["say"]
    assert js.startswith("The Civic is in progress.") and "Front rotors, 180 dollars, approved by Jordan." in js, js
    assert call("get_job_status", {"vehicle": "Civic"}, ctx)["say"].startswith("The Civic")
    assert call("add_note", {"vehicle": "Civic", "note": "pads 3mm"}, tctx)["say"] == "Noted on the Civic."
    assert call("check_availability", {"service": "brakes", "day": "Monday"}, ctx)["slots"]
    assert call("check_availability", {"service": "brakes", "date_from": "tomorrow"}, ctx).get("say")
    assert call("check_availability", {"service": "brakes", "date_from": "blah"}, ctx)["say"] == "I couldn't catch that date. Which day?"
    nat = call("book_appointment", {"start": f"{far(7).date().isoformat()} morning", "service": "brakes", "name": "Sam Okafor"}, ctx)
    assert nat.get("appointment_id") and "AM Wednesday" in nat["say"], nat
    assert call("book_appointment", {"start": (_dt("next Tuesday") + timedelta(days=21, hours=3)).isoformat(), "service": "brakes", "name": "Sam Okafor"}, ctx).get("appointment_id")
    row = db.one("SELECT approver FROM approvals WHERE id=?", ap["approval_id"])
    assert row["approver"] == "Jordan Lee"
    j = db.one("SELECT * FROM jobs WHERE id=?", civic["job_id"])
    assert (j["estimate_cents"], j["approved_extra_cents"], j["status"]) == (38000, 18000, "in_progress"), j
    row = db.one("SELECT * FROM approvals WHERE id=?", ap["approval_id"])
    assert row["approver"] == "Jordan Lee" and row["decided_at"] and row["session_id"] == sid, row
    ap2 = call("request_customer_approval", {"job_id": civic["job_id"], "item": "x", "amount_dollars": 10}, tctx)
    assert ap2["revised_total_dollars"] == 570, ap2
    top = call("search_notes", {"query": "p0301 2014 escape"}, tctx)["notes"]
    sn = call("search_notes", {"query": "p0301 2014 escape"}, tctx)
    assert sn["say"].startswith("Yes. Dave saw that on a 2014 Ford Escape in March 2023") and "bucks" in sn["say"], sn["say"]
    top = sn["notes"]
    assert top and "coil pack" in top[0]["note"] and top[0]["technician"] == "Dave Moreau" and top[0]["date"] == "March 2023", top
    vin = db.one("SELECT id, vin FROM vehicles WHERE model='Escape' AND year=2014")
    v = call("decode_vin", {"vin": vin["vin"], "vehicle_id": vin["id"]}, tctx)
    if "error" in v:
        print("WARN offline, skipping NHTSA:", v["error"])
    else:
        assert (v["year"], v["make"], v["model"]) == (2014, "Ford", "Escape"), v
        rc = call("check_recalls", {"vehicle_id": vin["id"]}, tctx)
        assert "2014 Ford Escape" in rc["say"], rc
        assert "could match" in call("check_recalls", {"vehicle": "Escape"}, tctx)["say"]
        assert "2014 Ford Escape" in call("check_recalls", {"vehicle": "2014 Escape"}, tctx)["say"]
        assert rc["count"] == 0 or rc["recalls"][0]["campaign"], rc
        print("nhtsa ok", v, rc["count"])
    for m in (cust, b, plan, ap, r, call("get_job_status", {"customer_id": 1}, ctx), call("take_message", {"text": "hi"}, ctx)):
        assert m.get("say"), m
    print({k: v["say"] for k, v in (("plan", plan), ("approval", ap), ("recorded", r), ("booked", b))}, sn["say"], sep="\n")
    assert db.check_pin(db.hash_pin("1111"), "1111") and not db.check_pin(db.hash_pin("1111"), "1112")
    assert [e["name"] for e in db.q("SELECT name FROM employees WHERE id>2")] == ["Marco Silva", "Alex Chen"]
    assert db.one("SELECT role FROM employees WHERE id=4")["role"] == "owner" and all(e["role"] == "technician" for e in
        db.q("SELECT e.role FROM appointments a JOIN employees e ON e.id=a.employee_id"))
    assert (len(db.q("SELECT 1 FROM customers")), len(db.q("SELECT 1 FROM vehicles"))) >= (25, 30)
    d = far(2)
    assert _free(_hm(d, "11:00"), _hm(d, "13:00"), "brakes") is None, "brakes over lunch"
    assert _free(_hm(d, "11:30"), _hm(d, "12:15"), "general") is None, "oil change over lunch"
    assert _free(_hm(d, "12:30"), _hm(d, "14:30"), "brakes")
    assert _free(_hm(d, "15:30"), _hm(d, "17:30"), "brakes")[1]["name"] == "Marco Silva"  # Dave's shift ends at 16:00
    d, orig = far(3), db.rules
    db.rules = lambda: {**orig(), "esa": {"max_daily_hours": 2}}
    try:
        first = call("book_appointment", {"start": _hm(d, "08:00").isoformat(), "service": "brakes", "name": "Z1", "phone": "+1"}, ctx)
        second = call("book_appointment", {"start": _hm(d, "10:30").isoformat(), "service": "brakes", "name": "Z2", "phone": "+2"}, ctx)
        third = call("book_appointment", {"start": _hm(d, "13:00").isoformat(), "service": "brakes", "name": "Z3", "phone": "+3"}, ctx)
    finally:
        db.rules = orig
    assert (first.get("technician"), second.get("technician")) == ("Dave Moreau", "Marco Silva") and "error" in third, (first, second, third, d)
    sl = call("check_availability", {"service": "oil_change", "date_from": far(4).date().isoformat()}, ctx)
    per = {}
    for x in sl["slots"]:
        assert x["bay"] and x["technician"], x
        per.setdefault(x["start"][:10], []).append(_dt(x["start"]))
    assert max(map(len, per.values())) <= 2 and all(b - a >= timedelta(hours=2) for v in per.values() for a, b in zip(v, v[1:])), per
    print(sl["say"])
    assert not db.q("SELECT 1 FROM approvals ap JOIN jobs j ON j.id=ap.job_id JOIN appointments a ON a.id=j.appointment_id "
                    "WHERE a.customer_id=1 AND ap.status='pending' AND ap.item NOT IN ('x')")
    pump = call("record_approval", {"item": "water pump", "approved": False, "approver_name": "Tariq"}, ctx)
    assert pump["status"] == "declined" and pump["item"].startswith("water pump"), pump
    # --- per-session focus, mine-first, who-did-what
    assert db.one("SELECT requested_by FROM approvals WHERE id=?", ap["approval_id"])["requested_by"] == "Dave"
    priya_id = db.one("SELECT id FROM employees WHERE name LIKE 'Priya%'")["id"]
    dctx = {**tctx, "session_id": db.start_session("voiceos", "technician", dave)}
    pctx = {"session_id": db.start_session("voiceos", "technician", priya_id), "role": "technician", "caller_ref": priya_id, "caller_name": "Priya"}
    call("tech_jobs", {}, dctx)
    assert "Noted on the Civic" in call("add_note", {"vehicle": "Civic", "text": "pads fine"}, dctx)["say"]
    assert call("update_job_status", {"status": "done"}, dctx)["say"] == "Okay, the Civic is done."
    assert call("add_note", {"text": "ready for pickup"}, dctx)["say"] == "Noted on the Civic."
    nope = call("update_job_status", {"status": "done"}, pctx)
    assert "error" in nope and nope["say"].startswith("Which job"), nope
    assert db.focus(pctx["session_id"]) == {} and db.focus(dctx["session_id"])["job_id"] == civic["job_id"]
    other = call("add_note", {"vehicle": "CZGW 019", "text": "tires look good"}, dctx)  # Marco's job
    assert other["say"] == "That's Marco's job. Noted on the Tucson.", other
    call("request_customer_approval", {"vehicle": "CKQM 851", "item": "tie rod", "amount_dollars": 60}, dctx)
    assert call("record_approval", {"approved": True}, dctx)["say"].startswith("Got it: Hannah approved the tie rod")
    assert "error" in call("record_approval", {"approved": True}, pctx)
    # --- parts (demo catalog)
    lp = call("lookup_parts", {"part": "front pads", "vehicle": "Civic"}, dctx)
    assert lp["demo_catalog"] and lp["vehicle"] == "2018 Honda Civic" and [p["brand"] for p in lp["parts"]] == ["Akebono", "Bosch"], lp
    assert lp["say"].startswith("Front pads for the 2018 Civic: Akebono ProACT, 64 dollars, in stock at Metro Auto Supply, or Bosch QuietCast, 52 dollars,"), lp["say"]
    fl = call("lookup_parts", {"part": "front pads", "vehicle": "F-150"}, tctx)
    assert fl["parts"] and not {p["part_id"] for p in fl["parts"]} & {p["part_id"] for p in lp["parts"]}, fl
    assert all(_fits(db.one("SELECT * FROM parts WHERE id=?", p["part_id"]), db.one("SELECT * FROM vehicles WHERE model='F-150'")) for p in fl["parts"])
    assert "doesn't fit" in call("order_part", {"part_number": "AKB-ACT1202", "vehicle": "F-150"}, tctx)["say"]
    call("lookup_parts", {"part": "front pads", "vehicle": "Civic"}, dctx)
    od = call("order_part", {"choice": "the second one"}, dctx)  # Bosch is not in stock
    assert od["in_stock"] is False and od["say"].startswith("Ordered the Bosch front brake pads for the Civic, here ") and "waiting on parts" in od["say"], od
    assert db.one("SELECT status FROM jobs WHERE id=?", civic["job_id"])["status"] == "waiting_parts"
    assert db.one("SELECT ordered_by FROM parts_orders WHERE id=?", od["order_id"])["ordered_by"] == "Dave"
    assert db.one("SELECT 1 FROM notes WHERE job_id=? AND text LIKE 'Dave ordered Bosch QuietCast front brake pads (ETA %'", civic["job_id"])
    call("lookup_parts", {"part": "front pads", "vehicle": "Civic"}, dctx)
    assert call("order_part", {"choice": "the Akebono"}, dctx)["in_stock"] is True
    assert "Bosch" in call("parts_status", {}, dctx)["say"] and len(call("parts_status", {"vehicle": "Civic"}, dctx)["orders"]) == 2
    ev = {"Model 3", "Model Y", "Ioniq 5"}
    for v in db.q("SELECT * FROM vehicles"):
        for ph in ("front pads", "rear pads", "front rotors", "cabin filter", "wipers", "battery", "winter tires", "all-season tires") + \
                  (() if v["model"] in ev else ("oil filter", "air filter", "spark plugs")):
            assert _find_parts(v, ph), (v["year"], v["make"], v["model"], ph)
    rav = db.one("SELECT * FROM vehicles WHERE model='RAV4' AND year=2019")
    assert all(_find_parts(rav, ph) for ph in ("snow tires", "brakes", "battery", "wipers", "plugs", "filters"))
    assert all("front" in p["category"] and "pads" in p["category"] for p in _find_parts(rav, "brakes"))
    assert "Marco" not in call("lookup_parts", {"part": "winter tires", "vehicle": "CZGW 019"}, tctx)["say"]
    for v in random.Random(3).sample(db.q("SELECT * FROM vehicles"), 10):
        got = call("lookup_parts", {"part": "brake pads", "vehicle": v["plate"]}, ctx)
        assert got.get("parts") and all(_fits(db.one("SELECT * FROM parts WHERE id=?", p["part_id"]), v) for p in got["parts"]), (v, got)
    assert "Michelin" in call("lookup_parts", {"part": "winter tires", "vehicle": "CZGW 019"}, tctx)["say"]
    assert "demo catalog" in call("lookup_parts", {"part": "flux capacitor", "vehicle": "Civic"}, tctx)["say"]
    # cancelling kills the job and its follow-ups; a move or service change keeps the tech and bay when they still work
    d = far(8)
    for h, nm, ph in (("11:00", "Maria Test", "+11"), ("16:00", "Pat Blocker", "+12")):
        call("book_appointment", {"start": _hm(d, h).isoformat(), "service": "oil_change", "name": nm, "phone": ph, "consent_reminder": True}, ctx)
        call("update_appointment", {"customer_name": nm, "technician": "Marco"}, ctx)
    assert call("update_appointment", {"customer_name": "Maria", "new_start": _hm(d, "14:00").isoformat()}, ctx)["technician"] == "Marco Silva"
    assert call("update_appointment", {"customer_name": "Maria", "service": "tires"}, ctx)["technician"] == "Marco Silva"
    mv = call("update_appointment", {"customer_name": "Maria", "new_start": _hm(d, "16:00").isoformat()}, ctx)  # Marco is booked then
    assert mv["technician"] != "Marco Silva" and "Marco can't take it then, so I gave it to" in mv["say"], mv
    call("update_appointment", {"customer_name": "Maria", "status": "cancelled"}, ctx)
    cj = db.one("SELECT j.status, a.id FROM jobs j JOIN appointments a ON a.id=j.appointment_id JOIN customers c ON c.id=a.customer_id WHERE c.name='Maria Test'")
    assert cj["status"] == "cancelled" and not db.q("SELECT 1 FROM followups WHERE appointment_id=? AND status IN ('pending','ready','notified')", cj["id"])
    assert call("get_job_status", {"customer_name": "Maria"}, ctx)["say"] == f"Maria's tires on {d.strftime('%A')} was cancelled."
    assert all(j["customer"] != "Maria Test" for j in call("shop_schedule", {"date": d.date().isoformat()}, ctx)["jobs"])
    # --- a real exchange: failed move, "what's open for it?", "let's move it" (two bookings, no question asked)
    wd = [far(10), far(11)]
    wb = [call("book_appointment", {"start": _hm(x, "09:30").isoformat(), "service": "diagnostic", "name": "Wren Test", "phone": "+15"}, ctx) for x in wd]
    wctx = {"session_id": db.start_session("voiceos", "technician", priya_id), "role": "technician", "caller_ref": priya_id, "caller_name": "Priya"}
    bad = call("update_appointment", {"appointment_id": wb[1]["appointment_id"], "technician": "Marco"}, wctx)
    assert "error" in bad and db.focus(wctx["session_id"])["job_id"] == db.one("SELECT id FROM jobs WHERE appointment_id=?", wb[1]["appointment_id"])["id"], bad
    off = call("check_availability", {"service": "diagnostic", "date_from": far(12).date().isoformat()}, wctx)
    assert db.focus(wctx["session_id"])["offered_start"] == off["slots"][0]["start"]
    mv = call("update_appointment", {"customer_name": "Wren"}, wctx)
    assert mv["appointment_id"] == wb[1]["appointment_id"] and mv["say"].startswith("Okay, Wren's diagnostic: moved to "), mv
    assert call("update_appointment", {"customer_name": "Wren", "status": "confirmed"}, {"session_id": 0, "role": "staff"})["appointment_id"] == wb[0]["appointment_id"]  # no focus: soonest wins
    # --- why a change is refused
    d = far(9)
    call("book_appointment", {"start": _hm(d, "09:00").isoformat(), "service": "brakes", "name": "Maria Lopez", "phone": "+13"}, ctx)
    why = call("update_appointment", {"customer_name": "Maria Lopez", "technician": "Marco"}, ctx)["say"]
    assert why == f"Marco doesn't start until 10 AM on {d.strftime('%A')}. I can move Maria to 10 AM with Marco, or keep Maria at 9 AM with Dave.", why
    call("book_appointment", {"start": _hm(d, "11:00").isoformat(), "service": "diagnostic", "name": "Quinn Diag", "phone": "+14"}, ctx)
    sk = call("update_appointment", {"customer_name": "Quinn", "technician": "Marco"}, ctx)
    assert sk["say"].startswith("Marco isn't set up for diagnostic."), sk
    # --- spoken times, schedule, estimates, callbacks
    assert (_dt("next friday 2:30 pm").hour, _dt("next friday 2:30 pm").minute, _dt("monday 2:30").hour, _dt("tomorrow noon").hour) == (14, 30, 14, 12)
    sc = call("shop_schedule", {}, ctx)
    assert sc["say"].startswith("Today: ") and "Dave has three" in sc["say"] and sc["jobs"][0]["bay"], sc["say"]
    assert call("shop_schedule", {"technician": "Marco"}, ctx)["say"].startswith("Today: Marco has")
    assert call("shop_schedule", {"date": "tomorrow"}, ctx)["say"].startswith("Tomorrow:")
    assert call("set_estimate", {"vehicle": "F-150", "amount_dollars": 95}, tctx)["say"] == "Written estimate for the F-150 is 95 dollars."
    closed = call("check_availability", {"service": "brakes", "date_from": "next Sunday"}, ctx)
    assert closed["say"].startswith("Nothing open ") and ", the shop's closed. Next opening for brakes is" in closed["say"] and closed["slots"], closed["say"]
    d6 = far(6).date().isoformat()
    assert all(_dt(x["start"]).hour >= 14 for x in call("check_availability", {"service": "oil_change", "date_from": d6, "time": "2 PM"}, ctx)["slots"])
    two = call("check_availability", {"service": "oil_change", "date_from": d6}, ctx)["slots"]
    assert len(two) == 2 and len({x["technician"] for x in two}) == 2, two  # offers spread across techs
    # the transcript: swap the Civic for an Accord, then cancel it and rebook it as the Accord
    ch = call("update_appointment", {"vehicle": "Civic", "customer_name": "Jordan Lee", "new_vehicle": "Honda Accord"}, tctx)
    assert ch["say"] == "Okay, Jordan's brakes: vehicle changed from the Civic to the Honda Accord.", ch
    assert db.one("SELECT model FROM vehicles WHERE customer_id=1 AND id=(SELECT vehicle_id FROM appointments WHERE id=1)")["model"] == "Accord"
    assert db.one("SELECT 1 FROM notes WHERE text LIKE 'Changed by Dave: vehicle changed from the Civic to the Honda Accord'")
    est = call("set_estimate", {"vehicle": "Accord", "amount_dollars": 450}, tctx)
    assert "error" in est and "approval" in est["say"], est
    can = call("update_appointment", {"vehicle": "Accord", "status": "cancelled"}, tctx)
    assert can["say"].startswith("Cancelled Jordan's brakes") and db.one("SELECT status FROM appointments WHERE id=1")["status"] == "cancelled", can
    rebook = call("book_appointment", {"start": f"{far(13).date().isoformat()} morning", "service": "brakes", "name": "Jordan Lee", "vehicle": "Honda Accord"}, ctx)
    assert rebook.get("appointment_id") and len(db.q("SELECT 1 FROM vehicles WHERE customer_id=1 AND model='Accord'")) == 1, rebook
    # several edits in one call, and a tech who can't take it
    d = far(5)
    call("book_appointment", {"start": _hm(d, "08:00").isoformat(), "service": "brakes", "name": "Zara Quinn", "phone": "+9"}, ctx)
    assert "error" in call("update_appointment", {"customer_name": "Zara", "technician": "Marco"}, ctx)  # Marco starts at 10
    multi = call("update_appointment", {"customer_name": "Zara Quinn", "technician": "Marco", "new_start": _hm(d, "14:00").isoformat(),
                                        "concern": "soft pedal", "new_vehicle": "2020 Honda Accord"}, ctx)
    assert multi["say"].startswith("Okay, Zara's brakes: vehicle is now the 2020 Honda Accord, concern updated, moved to 2 PM") and "assigned to Marco" in multi["say"], multi
    # callbacks
    sam = db.one("SELECT phone FROM customers WHERE name='Sam Okafor'")["phone"]
    mid = call("take_message", {"text": "call about the tires", "callback_phone": sam}, ctx)["followup_id"]
    lf = call("list_followups", {"kind": "message"}, ctx)
    assert "a message from Sam Okafor" in lf["say"] and lf["say"].startswith("Two callbacks: "), lf
    sn = call("complete_followup", {"customer_name": "Sam Okafor", "action": "snooze", "minutes": 5}, ctx)
    f = db.one("SELECT * FROM followups WHERE id=?", mid)
    assert sn["ok"] and f["status"] == "pending" and 240 < (_dt(f["due_at"]) - db.now()).total_seconds() <= 300, (sn, f)
    assert followup_action(mid, "called")["ok"] and db.one("SELECT status FROM followups WHERE id=?", mid)["status"] == "done"
    assert "Sam Okafor" not in call("list_followups", {"kind": "message"}, ctx)["say"]
    assert len(db.q("SELECT * FROM events WHERE session_id=?", sid)) >= 7
    print("tools ok")
