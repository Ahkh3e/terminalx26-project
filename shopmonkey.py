import json, os, re, urllib.request
from datetime import datetime, timedelta, timezone

import db

BASE = "https://api.shopmonkey.cloud/v3"
TAG = "from Shopmonkey"
_location_id = None


def enabled():
    return bool(os.environ.get("SHOPMONKEY_API_KEY"))


def _call(method, path, body=None):
    req = urllib.request.Request(
        BASE + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + os.environ["SHOPMONKEY_API_KEY"], "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.load(r)


def split_name(name):
    first, _, last = (name or "").strip().partition(" ")
    return first or "Caller", last.strip()


def e164(phone):
    d = re.sub(r"\D", "", phone or "")
    if len(d) == 10:
        d = "1" + d  # shortcut: assumes US/CA numbers without country code
    return "+" + d if d else ""


def _utc(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _local(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(db.tz()).isoformat()


def _location():
    global _location_id
    if not _location_id:
        # GET /location is not in the public docs (route exists); shape assumed {data:[{id}]}
        _location_id = _call("GET", "/location")["data"][0]["id"]
    return _location_id


def _customer(customer, loc):
    phone = e164(customer["phone"])
    found = _call("POST", "/customer/phone_number/search", {"phoneNumbers": [phone]})["data"] if phone else []
    if found:
        return found[0]["id"]
    first, last = split_name(customer["name"])
    body = {"customerType": "Customer", "firstName": first, "lastName": last, "locationId": loc,
            "phoneNumbers": [{"number": phone, "primary": True}] if phone else []}
    if customer.get("email"):
        body["emails"] = [{"email": customer["email"], "primary": True}]
    return _call("POST", "/customer", body)["data"]["id"]


def _vehicle(cid, v, loc):
    try:  # best effort: avoid duplicating a car the shop already has on file
        for x in _call("GET", f"/customer/{cid}/vehicle")["data"]:
            if (v.get("vin") and x.get("vin") == v["vin"]) or (
                    (x.get("year"), x.get("make"), x.get("model")) == (v.get("year"), v.get("make"), v.get("model"))):
                return x["id"]
    except Exception:
        pass
    b = {"size": "LightDuty", "customerId": cid, "locationId": loc, "year": v.get("year"), "make": v.get("make"),
         "model": v.get("model"), "licensePlate": v.get("plate"), "vin": v.get("vin")}
    return _call("POST", "/vehicle", {k: x for k, x in b.items() if x})["data"]["id"]


def _appt_body(a, cid, vid):
    imported = TAG in (a.get("concern") or "")  # keep the shop's own title and notes on rows we pulled
    b = {"startDate": _utc(a["start"]), "endDate": _utc(a["end"]), "customerId": cid, "vehicleId": vid}
    if not imported:
        b.update(name=a["service"].replace("_", " ").title(), note=a.get("concern"))
    return {k: x for k, x in b.items() if x}


def _push(method, appointment, customer, vehicle):
    if not enabled():
        return {"status": "off"}
    try:
        loc = _location()
        cid = _customer(customer, loc)
        vid = _vehicle(cid, vehicle, loc) if vehicle else None
        body = _appt_body(appointment, cid, vid)
        if method == "POST":
            res = _call("POST", "/appointment", {"color": "blue", **body})
        else:
            res = _call("PUT", f"/appointment/{appointment['external_id']}", body)
        return {"status": "synced", "external_id": res["data"]["id"]}
    except Exception as e:
        return {"status": "failed", "error": str(e)[:200]}


def sync_booking(appointment, customer, vehicle):
    return _push("POST", appointment, customer, vehicle)


def sync_update(appointment, customer, vehicle):
    return _push("PUT", appointment, customer, vehicle)


def sync_cancel(appointment):
    if not enabled():
        return {"status": "off"}
    try:
        _call("DELETE", f"/appointment/{appointment['external_id']}")
        return {"status": "synced", "external_id": appointment["external_id"]}
    except Exception as e:
        return {"status": "failed", "error": str(e)[:200]}


def pull(date_from, date_to):
    """Raises on HTTP errors (import_range must not mistake an outage for an empty calendar)."""
    where = {"startDate": {"gte": _utc(date_from.isoformat()), "lte": _utc(date_to.isoformat())}}
    rows = _call("POST", "/appointment/search", {"where": where, "limit": 500, "orderBy": {"startDate": "asc"}})["data"]
    out = []
    for r in rows:
        c, v = r.get("customer") or {}, r.get("vehicle")
        phones = sorted(c.get("phoneNumbers") or [], key=lambda p: not p.get("primary"))
        emails = sorted(c.get("emails") or [], key=lambda p: not p.get("primary"))
        out.append({
            "external_id": r["id"], "name": r.get("name") or "Appointment", "note": r.get("note"),
            "start": _local(r["startDate"]), "end": _local(r["endDate"]), "cancelled": bool(r.get("cancellationNote")),
            "customer": {"name": " ".join(x for x in (c.get("firstName"), c.get("lastName")) if x) or c.get("companyName") or "Shopmonkey customer",
                         "phone": e164(phones[0]["number"]) if phones else None, "email": emails[0]["email"] if emails else None},
            "vehicle": v and {"year": v.get("year"), "make": v.get("make"), "model": v.get("model"),
                              "plate": v.get("licensePlate"), "vin": v.get("vin")},
        })
    return out


def _service_key(name):
    n = (name or "").lower()
    for words, key in ((("oil",), "oil_change"), (("brake",), "brakes"), (("tire", "rotat"), "tires"), (("safety", "inspection"), "safety")):
        if any(w in n for w in words):
            return key
    return "diagnostic"


def _cancel_local(aid):
    db.ex("UPDATE appointments SET status='cancelled' WHERE id=?", aid)
    db.ex("UPDATE jobs SET status='cancelled' WHERE appointment_id=?", aid)
    db.ex("UPDATE followups SET status='cancelled' WHERE appointment_id=? AND status IN ('pending','ready','notified')", aid)


def import_range(date_from, date_to):
    """Upserts Shopmonkey appointments by external_id; never raises."""
    if not enabled():
        return {"status": "off"}
    try:
        import tools  # lazy: tools imports this module
        rows = pull(date_from, date_to)
        n = {"imported": 0, "updated": 0, "cancelled": 0}
        for r in rows:
            cur = db.one("SELECT * FROM appointments WHERE external_id=?", r["external_id"])
            if cur:
                if r["cancelled"] and cur["status"] != "cancelled":
                    _cancel_local(cur["id"]); n["cancelled"] += 1
                elif (cur["start"], cur["end"]) != (r["start"], r["end"]) and cur["status"] != "cancelled":
                    db.ex("UPDATE appointments SET start=?, end=? WHERE id=?", r["start"], r["end"], cur["id"]); n["updated"] += 1
                continue
            if r["cancelled"]:
                continue
            c = r["customer"]
            cid = (c["phone"] and db.one("SELECT id FROM customers WHERE phone=?", c["phone"])) or \
                db.one("SELECT id FROM customers WHERE name=? COLLATE NOCASE AND phone IS NULL", c["name"])
            cid = cid["id"] if cid else db.ex("INSERT INTO customers(name, phone, email) VALUES(?,?,?)", c["name"], c["phone"], c["email"])
            vid, v = None, r["vehicle"]
            if v and (v["make"] or v["vin"]):
                have = db.one("SELECT id FROM vehicles WHERE customer_id=? AND ((vin IS NOT NULL AND vin=?) OR (year IS ? AND make IS ? AND model IS ?))",
                              cid, v["vin"], v["year"], v["make"], v["model"])
                vid = have["id"] if have else db.ex("INSERT INTO vehicles(customer_id, year, make, model, plate, vin) VALUES(?,?,?,?,?,?)",
                                                    cid, v["year"], v["make"], v["model"], v["plate"], v["vin"])
            key = _service_key(r["name"])
            slot = tools._free(datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]), tools._service(key)["skill"])
            bay, emp = slot if slot else (None, None)  # no free tech/bay (e.g. outside our hours): leave unassigned
            concern = f"{r['name']} ({TAG})" + (f": {r['note']}" if r["note"] else "")
            aid = db.ex("INSERT INTO appointments(customer_id, vehicle_id, service, concern, start, end, bay, employee_id, external_id) VALUES(?,?,?,?,?,?,?,?,?)",
                        cid, vid, key, concern, r["start"], r["end"], bay, emp and emp["id"], r["external_id"])
            db.ex("INSERT INTO jobs(appointment_id, employee_id) VALUES(?,?)", aid, emp and emp["id"])
            n["imported"] += 1
        if len(rows) < 500:  # a full page may be truncated, so don't infer deletions from it
            seen = {r["external_id"] for r in rows}
            for a in db.q("SELECT * FROM appointments WHERE external_id IS NOT NULL AND status!='cancelled'"):
                if a["external_id"] not in seen and date_from <= datetime.fromisoformat(a["start"]) <= date_to:
                    _cancel_local(a["id"]); n["cancelled"] += 1
        return {"status": "synced", **n}
    except Exception as e:
        return {"status": "failed", "error": str(e)[:200]}


def _selftest():
    assert split_name("Jane Q Public") == ("Jane", "Q Public") and split_name("Cher") == ("Cher", "")
    assert e164("(555) 123-4567") == "+15551234567" and e164("+44 20 7946 0958") == "+442079460958" and e164("") == ""
    assert _utc("2026-12-01T09:00:00-08:00") == "2026-12-01T17:00:00.000Z"
    assert _service_key("Oil change") == "oil_change" and _service_key("Alignment") == "diagnostic"
    global _location_id
    import tools
    db.DB_PATH = os.environ.get("AIRDESK_DB", "/tmp/airdesk-shopmonkey-selftest.db")
    db.reset()
    os.environ["SHOPMONKEY_API_KEY"] = "test"
    sm, calls = {}, []

    def fake(method, path, body=None):  # tiny in-memory Shopmonkey
        calls.append((method, path))
        d = lambda x: {"success": True, "data": x}
        if path == "/location":
            return d([{"id": "loc1"}])
        if path == "/customer/phone_number/search":
            return d([{"id": cid} for cid, c in sm.get("cust", {}).items() if body["phoneNumbers"][0] in [p["number"] for p in c["phoneNumbers"]]])
        if path == "/customer":
            cid = f"c{len(sm.setdefault('cust', {})) + 1}"; sm["cust"][cid] = body; return d({"id": cid})
        if path.startswith("/customer/") and path.endswith("/vehicle"):
            return d([{"id": i, **v} for i, v in sm.get("veh", {}).items()])
        if path == "/vehicle":
            vid = f"v{len(sm.setdefault('veh', {})) + 1}"; sm["veh"][vid] = body; return d({"id": vid})
        if path == "/appointment" and method == "POST":
            aid = f"a{len(sm.setdefault('appt', {})) + 1}"; sm["appt"][aid] = {**body, "id": aid}; return d({"id": aid})
        if path.startswith("/appointment/") and method == "PUT":
            sm["appt"][path.split("/")[-1]].update(body); return d({"id": path.split("/")[-1]})
        if path.startswith("/appointment/") and method == "DELETE":
            del sm["appt"][path.split("/")[-1]]; return d({})
        if path == "/appointment/search":
            return d(sm.get("appt", {}).values())
        raise AssertionError((method, path))

    global _call
    real, _call, _location_id = _call, fake, None
    try:
        day = (db.now() + timedelta(days=3)).replace(hour=10, minute=0, second=0)
        a = {"id": 1, "service": "brakes", "concern": "squeal", "start": day.isoformat(), "end": (day + timedelta(hours=2)).isoformat(), "external_id": None}
        c = {"name": "Jo Doe", "phone": "4165550123", "email": None}
        v = {"year": 2018, "make": "Honda", "model": "Civic", "plate": None, "vin": None}
        r = sync_booking(a, c, v)
        assert r["status"] == "synced" and r["external_id"] == "a1" and sm["appt"]["a1"]["name"] == "Brakes", r
        a["external_id"] = "a1"
        a["start"] = (day + timedelta(hours=3)).isoformat(); a["end"] = (day + timedelta(hours=5)).isoformat()
        assert sync_update(a, c, v)["status"] == "synced" and sm["appt"]["a1"]["startDate"] == _utc(a["start"])
        assert len(sm["cust"]) == 1 and len(sm["veh"]) == 1, "update must reuse customer and vehicle"
        # a shop-made appointment, plus our own pushed one, then import twice: no duplicates
        sm["appt"]["a9"] = {"id": "a9", "name": "Oil change", "note": "walk-in", "startDate": _utc(day.replace(hour=9).isoformat()),
                            "endDate": _utc(day.replace(hour=10).isoformat()), "customer": {"firstName": "Pat", "lastName": "Lee",
                            "phoneNumbers": [{"number": "+14165550777", "primary": True}], "emails": []}, "vehicle": {"year": 2015, "make": "Ford", "model": "F-150"}}
        sm["appt"]["a1"].update(customer={"firstName": "Jo", "lastName": "Doe", "phoneNumbers": [{"number": "+14165550123"}], "emails": []},
                                startDate=_utc(a["start"]), endDate=_utc(a["end"]))
        mine = db.ex("INSERT INTO appointments(customer_id, service, concern, start, end, external_id) VALUES(1,'brakes','squeal',?,?,'a1')", a["start"], a["end"])
        rng = (day - timedelta(days=1), day + timedelta(days=2))
        r1, r2 = import_range(*rng), import_range(*rng)
        assert r1["imported"] == 1 and r2["imported"] == 0, (r1, r2)
        got = db.one("SELECT * FROM appointments WHERE external_id='a9'")
        assert got and TAG in got["concern"] and db.one("SELECT 1 FROM jobs WHERE appointment_id=?", got["id"]), got
        assert len(db.q("SELECT 1 FROM appointments WHERE external_id='a1'")) == 1
        sm["appt"]["a9"]["startDate"] = _utc(day.replace(hour=11).isoformat()); sm["appt"]["a9"]["endDate"] = _utc(day.replace(hour=12).isoformat())
        assert import_range(*rng)["updated"] == 1
        assert sync_cancel({"external_id": "a1"})["status"] == "synced" and "a1" not in sm["appt"]
        assert import_range(*rng)["cancelled"] == 1 and db.one("SELECT status FROM appointments WHERE id=?", mine)["status"] == "cancelled"
        _call = lambda *x: (_ for _ in ()).throw(OSError("down"))
        assert sync_booking(a, c, v) == {"status": "failed", "error": "down"} and import_range(*rng)["status"] == "failed"
    finally:
        _call = real
        _location_id = None
        os.environ.pop("SHOPMONKEY_API_KEY")
    assert sync_booking({}, {}, None) == {"status": "off"} and sync_cancel({}) == {"status": "off"}
    print("selftest ok")


if __name__ == "__main__":
    if enabled():
        print(_call("GET", "/auth/api_key/status"))
        print(_call("GET", "/location"))
        now = db.now()
        print("appointments this week:", len(pull(now.replace(hour=0, minute=0), now + timedelta(days=7))))
    else:
        print("off", sync_booking({}, {}, None))
        _selftest()
