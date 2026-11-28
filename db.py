import hashlib
import hmac
import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
DB_PATH = os.environ.get("AIRDESK_DB", str(ROOT / "airdesk.db"))
RULES_PATH = ROOT / "config" / "rules.json"
TREE_PATH = ROOT / "config" / "decision_tree.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, name TEXT, phone TEXT UNIQUE, email TEXT,
  timezone TEXT DEFAULT 'America/Toronto', consent_calls INTEGER DEFAULT 0, consent_sms INTEGER DEFAULT 0,
  consent_at TEXT, consent_source TEXT, dnc INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS vehicles(id INTEGER PRIMARY KEY, customer_id INTEGER, year INTEGER, make TEXT, model TEXT, plate TEXT, vin TEXT);
CREATE TABLE IF NOT EXISTS employees(id INTEGER PRIMARY KEY, name TEXT, phone TEXT UNIQUE, role TEXT,
  soul_md TEXT, skills_json TEXT, shift_json TEXT, pin_hash TEXT);
CREATE TABLE IF NOT EXISTS appointments(id INTEGER PRIMARY KEY, customer_id INTEGER, vehicle_id INTEGER, service TEXT,
  concern TEXT, start TEXT, end TEXT, bay INTEGER, employee_id INTEGER, status TEXT DEFAULT 'booked', external_id TEXT);
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, appointment_id INTEGER, employee_id INTEGER,
  status TEXT DEFAULT 'scheduled', estimate_cents INTEGER DEFAULT 0, approved_extra_cents INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, job_id INTEGER, author TEXT, text TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, job_id INTEGER, item TEXT, amount_cents INTEGER,
  status TEXT DEFAULT 'pending', decided_at TEXT, session_id INTEGER, approver TEXT, created_at TEXT, requested_by TEXT);
CREATE TABLE IF NOT EXISTS followups(id INTEGER PRIMARY KEY, appointment_id INTEGER, approval_id INTEGER, kind TEXT,
  due_at TEXT, status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, last_result TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY, channel TEXT, caller_role TEXT, caller_ref INTEGER,
  caller_phone TEXT, started_at TEXT, ended_at TEXT, status TEXT DEFAULT 'active', summary TEXT, focus_json TEXT);
CREATE TABLE IF NOT EXISTS parts(id INTEGER PRIMARY KEY, part_number TEXT, brand TEXT, name TEXT, category TEXT, fits_json TEXT,
  price_cents INTEGER, supplier TEXT, stock INTEGER, eta_days INTEGER);
CREATE TABLE IF NOT EXISTS parts_orders(id INTEGER PRIMARY KEY, job_id INTEGER, part_id INTEGER, qty INTEGER DEFAULT 1,
  status TEXT DEFAULT 'ordered', eta TEXT, ordered_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, session_id INTEGER, ts TEXT, kind TEXT, data_json TEXT);
"""


def hash_pin(pin, salt=None):
    salt = salt or os.urandom(16)
    return f"{salt.hex()}${hashlib.pbkdf2_hmac('sha256', pin.encode(), salt, 100_000).hex()}"


def check_pin(stored, pin):
    return bool(stored) and hmac.compare_digest(hash_pin(pin, bytes.fromhex(stored.split("$")[0])), stored)


def rules():
    return json.loads(RULES_PATH.read_text())


def tree():
    return json.loads(TREE_PATH.read_text())


def tz():
    return ZoneInfo(rules()["shop"]["timezone"])


def now():
    return datetime.now(tz()).replace(microsecond=0)


def conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def q(sql, *args):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def one(sql, *args):
    rows = q(sql, *args)
    return rows[0] if rows else None


def ex(sql, *args):
    with conn() as c:
        return c.execute(sql, args).lastrowid


def log(session_id, kind, data):
    if session_id:
        ex("INSERT INTO events(session_id, ts, kind, data_json) VALUES(?,?,?,?)",
           session_id, now().isoformat(), kind, json.dumps(data))


def start_session(channel, caller_role, caller_ref=None, caller_phone=None):
    return ex("INSERT INTO sessions(channel, caller_role, caller_ref, caller_phone, started_at) VALUES(?,?,?,?,?)",
              channel, caller_role, caller_ref, caller_phone, now().isoformat())


def focus(session_id):
    """What this session was last talking about: job_id, customer_id, approval_id. Never shared across sessions."""
    row = session_id and one("SELECT focus_json FROM sessions WHERE id=?", session_id)
    return json.loads(row["focus_json"] or "{}") if row else {}


def set_focus(session_id, **kw):
    if session_id and kw:
        ex("UPDATE sessions SET focus_json=? WHERE id=?", json.dumps({**focus(session_id), **kw}), session_id)


def end_session(session_id):
    ex("UPDATE sessions SET status='ended', ended_at=? WHERE id=? AND status='active'", now().isoformat(), session_id)


DAVE_SOUL = """# Dave Moreau - Lead Technician (Red Seal 310S)
- 22 years on the floor. Brakes, suspension, Ontario safety certs.
- Prefers bays 1-2 (the hoists he trusts).
- Talks short. Give him job, car, concern. No small talk on calls.
- Will not start work over estimate without customer approval logged.
- Shift: Mon-Fri 07:30-16:00.
"""

PRIYA_SOUL = """# Priya Nair - Diagnostic Technician (310S, EV/hybrid trained)
- Check-engine lights, electrical, hybrids/EVs.
- Likes the full customer concern verbatim, including noises and when they happen.
- Prefers diagnostics booked in the morning.
- Shift: Tue-Sat 09:00-17:30.
"""


MARCO_SOUL = """# Marco Silva - Technician (general, tires, brakes)
- 9 years, ex-dealer. Tires and brakes, fast clean turnarounds.
- Prefers bays 2-3 (the tire machine is in bay 2).
- Wants the job in one line plus the plate.
- Shift: Mon-Fri 10:00-18:30.
"""

ALEX_SOUL = """# Alex Chen - Owner and service writer
- Runs the front desk, approves estimates and sets the schedule.
- Wants the day's numbers and anything waiting on a customer.
- Hours: Mon-Sat 08:00-18:00.
"""

CUSTOMERS = [
    ("Aisha Rahman", "+14165550201", [(2019, "Toyota", "RAV4", "BKTM 218")]),
    ("Marcus Chen", "+16475550302", [(2017, "Honda", "CR-V", "CFLR 774")]),
    ("Olivia Tremblay", "+14165550203", [(2021, "Hyundai", "Elantra", "BNDV 361")]),
    ("Gurpreet Singh", "+16475550304", [(2016, "Ram", "1500", "CGHP 092"), (2022, "Toyota", "Corolla", "CWXN 540")]),
    ("Daniel Kowalski", "+14165550205", [(2012, "Chevrolet", "Silverado 1500", "BZRF 835")]),
    ("Fatima Hussain", "+16475550306", [(2020, "Kia", "Sportage", "CMJT 127")]),
    ("Liam O'Connor", "+14165550207", [(2015, "Subaru", "Outback", "BHVQ 659")]),
    ("Sofia Rossi", "+16475550308", [(2019, "Mazda", "CX-5", "CDSK 413")]),
    ("Wei Zhang", "+14165550209", [(2022, "Tesla", "Model 3", "CYPB 286")]),
    ("Amara Johnson", "+16475550310", [(2018, "Nissan", "Rogue", "BLGZ 970")]),
    ("Nikolai Petrov", "+14165550211", [(2013, "Volkswagen", "Jetta", "BWCT 304")]),
    ("Hannah Cohen", "+16475550312", [(2020, "Hyundai", "Sonata", "CKQM 851")]),
    ("Jamal Williams", "+14165550213", [(2016, "Dodge", "Grand Caravan", "BXNH 462")]),
    ("Elena Papadopoulos", "+16475550314", [(2014, "Toyota", "Camry", "BRFD 197")]),
    ("Raj Patel", "+14165550215", [(2019, "Chevrolet", "Equinox", "CJVL 538"), (2017, "Toyota", "Highlander", "BYTS 725")]),
    ("Chloe Martin", "+16475550316", [(2023, "Hyundai", "Tucson", "CZGW 019")]),
    ("Tariq Aziz", "+14165550217", [(2015, "BMW", "328i", "BPMA 643")]),
    ("Megan Murphy", "+16475550318", [(2018, "Ford", "Fusion", "CAEK 376")]),
    ("Andre Lafleur", "+14165550219", [(2014, "Jeep", "Cherokee", "BTHN 802")]),
    ("Yuki Tanaka", "+16475550320", [(2020, "Subaru", "Impreza", "CLRX 245")]),
    ("Carlos Mendes", "+14165550221", [(2019, "Toyota", "Tacoma", "CNYD 591")]),
    ("Beth Anderson", "+16475550322", [(2017, "Chrysler", "Pacifica", "BVQJ 148")]),
    ("Omar Haddad", "+14165550223", [(2021, "Nissan", "Sentra", "CPSF 733")]),
]
EST = {"oil_change": 8900, "brakes": 38000, "tires": 12000, "diagnostic": 14500, "safety": 15000}
CONCERNS = {"oil_change": ["Oil change", "Oil change, 8k km", "Oil and filter, synthetic"],
            "brakes": ["Squealing when braking", "Brake pedal feels soft", "Front brakes grinding"],
            "tires": ["Winter tire swap", "Tire rotation, uneven wear", "Slow leak in rear tire"],
            "diagnostic": ["Check engine light on", "Rough idle", "Warning light and hesitation"],
            "safety": ["Safety certificate for sale", "Safety certificate"]}
# (days from this week's Monday, start, service, plate, tech D/P/M, bay); bays: Dave 1, Marco 2, Priya 3
WEEK = [
    (0, "08:00", "brakes", "BKTM 218", "D", 1), (0, "10:30", "safety", "CFLR 774", "D", 1), (0, "10:00", "oil_change", "BNDV 361", "M", 2),
    (0, "13:00", "tires", "CGHP 092", "M", 2), (0, "13:00", "oil_change", "BZRF 835", "D", 1),
    (1, "08:00", "oil_change", "CMJT 127", "D", 1), (1, "09:00", "diagnostic", "CDSK 413", "P", 3), (1, "10:00", "brakes", "BLGZ 970", "M", 2),
    (1, "13:00", "brakes", "BWCT 304", "D", 1), (1, "13:30", "diagnostic", "BXNH 462", "P", 3),
    (2, "08:00", "safety", "BRFD 197", "D", 1), (2, "09:00", "diagnostic", "CJVL 538", "P", 3), (2, "10:30", "tires", "CZGW 019", "M", 2),
    (2, "13:00", "brakes", "BYTS 725", "M", 2), (2, "14:00", "oil_change", "BTHN 802", "D", 1),
    (3, "08:00", "brakes", "CLRX 245", "D", 1), (3, "10:00", "diagnostic", "CNYD 591", "P", 3), (3, "10:30", "oil_change", "BVQJ 148", "M", 2),
    (3, "13:00", "tires", "CPSF 733", "D", 1), (3, "14:00", "tires", "CMJT 127", "M", 2),
    (4, "08:00", "oil_change", "CWXN 540", "D", 1), (4, "09:30", "safety", "CYPB 286", "D", 1), (4, "10:00", "diagnostic", "BZRF 835", "P", 3),
    (4, "12:30", "brakes", "CDSK 413", "M", 2), (4, "14:00", "diagnostic", "CFLR 774", "P", 3),
    (5, "09:00", "diagnostic", "BHVQ 659", "P", 3), (5, "10:30", "oil_change", "CKQM 851", "P", 1), (5, "12:30", "tires", "CNYD 591", "P", 2),
    (7, "13:00", "tires", "BRFD 197", "M", 2), (7, "14:00", "oil_change", "BYTS 725", "D", 1),
    (8, "08:00", "brakes", "CGHP 092", "D", 1), (9, "13:00", "brakes", "CLRX 245", "M", 2),
    (10, "10:00", "diagnostic", "BWCT 304", "P", 3), (12, "09:30", "diagnostic", "CYPB 286", "P", 3),
]
PAST_NOTES = {(0, "BKTM 218"): "RAV4 front pads at 2 mm, rotors in spec. Replaced front pads, resurfaced rotors. $360.",
              (1, "BWCT 304"): "Jetta rear caliper slide seized. Freed and greased it, new rear pads. $410.",
              (3, "CLRX 245"): "Impreza front pads and rotors replaced. Advised brake fluid flush next visit."}



# (part_number, brand, name, category, fits "Make|Model|from|to" ..., dollars, supplier, stock, eta_days). Demo data: numbers, prices and suppliers are illustrative.
M, N, L = "Metro Auto Supply", "Northside Parts Depot", "Lakeshore Tire"
CIVIC, F150, ESC = ("Honda|Civic|2016|2021",), ("Ford|F-150|2015|2023",), ("Ford|Escape|2013|2016",)
PARTS = [
    ("AKB-ACT1202", "Akebono", "ProACT", "front brake pads", CIVIC, 64, M, 6, 0),
    ("BSH-QC1203", "Bosch", "QuietCast", "front brake pads", CIVIC, 52, N, 0, 1),
    ("BRM-R2218", "Brembo", "Premium Coated", "front brake rotors (pair)", CIVIC, 148, M, 3, 0),
    ("RAY-E3190", "Raybestos", "Element3", "front brake rotors (pair)", CIVIC, 119, N, 0, 2),
    ("AKB-ACT1209", "Akebono", "ProACT", "rear brake pads", CIVIC, 48, M, 4, 0),
    ("FRM-XG9688", "Fram", "Ultra Synthetic", "oil filter", CIVIC + ("Honda|CR-V|2017|2022",), 12, M, 20, 0),
    ("BSH-WB26OE", "Bosch", "ICON 26in", "wiper blades", CIVIC, 38, N, 5, 0),
    ("MC-FL500S", "Motorcraft", "FL-500S", "oil filter", F150, 9, M, 24, 0),
    ("MC-XO5W20", "Motorcraft", "5W-20 Full Synthetic", "engine oil (5 qt)", F150 + ESC, 38, M, 15, 0),
    ("CLY-90391", "Cloyes", "3.5L Timing Kit", "cam phaser kit", F150, 640, N, 0, 3),
    ("AKB-ACT1611", "Akebono", "ProACT", "front brake pads", F150, 78, M, 2, 0),
    ("MC-FA1927", "Motorcraft", "FA-1927", "engine air filter", F150, 28, N, 6, 0),
    ("MC-DG547", "Motorcraft", "DG-547", "ignition coil pack", ESC, 62, M, 4, 0),
    ("DEN-6736301", "Denso", "OEM Style", "ignition coil pack", ESC, 71, N, 0, 1),
    ("NGK-ILZKR7B", "NGK", "Iridium IX", "spark plugs (set of 4)", ESC, 54, M, 8, 0),
    ("MC-SP530", "Motorcraft", "Platinum", "spark plugs (set of 4)", ESC, 38, N, 3, 0),
    ("MC-FL910S", "Motorcraft", "FL-910S", "oil filter", ("Ford|Escape|2013|2019",), 8, M, 18, 0),
    ("AKB-ACT1392", "Akebono", "ProACT", "front brake pads", ESC, 69, N, 0, 2),
    ("AKB-ACT1184", "Akebono", "ProACT", "front brake pads", ("Toyota|Prius|2010|2015",), 58, M, 3, 0),
    ("FRM-CF10285", "Fram", "Fresh Breeze", "cabin air filter", ("Toyota|Prius|2010|2015",), 22, N, 6, 0),
    ("AKB-ACT1862", "Akebono", "ProACT", "front brake pads", ("Toyota|RAV4|2019|2023",), 66, M, 5, 0),
    ("BSH-OF3330", "Bosch", "Premium", "oil filter", ("Toyota|RAV4|2019|2023", "Toyota|Camry|2012|2017"), 11, N, 9, 0),
    ("BSH-CA4120", "Bosch", "HEPA", "cabin air filter", ("Toyota|RAV4|2019|2023",), 24, M, 4, 0),
    ("BSH-CF3M3", "Bosch", "HEPA", "cabin air filter", ("Tesla|Model 3|2017|2023",), 29, N, 5, 0),
    ("AKB-ACT3M3", "Akebono", "ProACT", "front brake pads", ("Tesla|Model 3|2017|2023",), 92, N, 0, 2),
    ("MCH-STLTH-M3", "Michelin", "Stealth Hybrid", "wiper blades", ("Tesla|Model 3|2017|2023",), 36, M, 7, 0),
    ("MCH-XICE-T", "Michelin", "X-Ice Snow 235/60R18", "winter tires (set of 4)", ("Hyundai|Tucson|2022|2024",), 980, L, 4, 0),
    ("BRG-WS90-T", "Bridgestone", "Blizzak WS90 235/60R18", "winter tires (set of 4)", ("Hyundai|Tucson|2022|2024",), 920, L, 0, 2),
    ("AKB-ACT1930", "Akebono", "ProACT", "front brake pads", ("Hyundai|Tucson|2022|2024",), 70, M, 3, 0),
    ("BRG-WS90-S", "Bridgestone", "Blizzak WS90 225/55R17", "winter tires (set of 4)", ("Hyundai|Sonata|2020|2023",), 840, L, 2, 0),
    ("MCH-XICE-S", "Michelin", "X-Ice Snow 225/55R17", "winter tires (set of 4)", ("Hyundai|Sonata|2020|2023",), 890, L, 0, 2),
    ("BSH-QC1530", "Bosch", "QuietCast", "front brake pads", ("Hyundai|Sonata|2020|2023",), 54, N, 5, 0),
    ("AKB-ACT1859", "Akebono", "ProACT", "front brake pads", ("Honda|CR-V|2017|2022",), 62, M, 4, 0),
    ("BSH-QC2110", "Bosch", "QuietCast", "front brake pads", ("Hyundai|Elantra|2021|2023",), 49, N, 6, 0),
    ("ACD-41110", "ACDelco", "Iridium", "spark plugs (set of 8)", ("Chevrolet|Silverado 1500|2007|2013",), 96, N, 2, 0),
    ("ACD-PF48E", "ACDelco", "PF48E", "oil filter", ("Chevrolet|Silverado 1500|2007|2013",), 11, M, 12, 0),
    ("MOP-68191349", "Mopar", "OEM", "oil filter", ("Ram|1500|2013|2018",), 11, M, 10, 0),
    ("AKB-ACT1941", "Akebono", "ProACT", "front brake pads", ("Toyota|Tacoma|2016|2023",), 72, N, 3, 0),
    ("AKB-ACT1293", "Akebono", "ProACT", "front brake pads", ("Toyota|Camry|2012|2017",), 56, M, 5, 0),
    ("DEN-CF2018", "Denso", "OEM Style", "cabin air filter", ("Nissan|Rogue|2014|2020",), 21, N, 4, 0),
]


def _seed_parts(c):
    if c.execute("SELECT count(*) FROM parts").fetchone()[0]:
        return
    for pn, brand, name, cat, fits, price, sup, stock, eta in PARTS:
        fl = [{"make": f.split("|")[0], "model": f.split("|")[1], "years": [int(f.split("|")[2]), int(f.split("|")[3])]} for f in fits]
        c.execute("INSERT INTO parts(part_number, brand, name, category, fits_json, price_cents, supplier, stock, eta_days) VALUES(?,?,?,?,?,?,?,?,?)",
                  (pn, brand, name, cat, json.dumps(fl), price * 100, sup, stock, eta))

def seed():
    with conn() as c:
        c.executescript(SCHEMA)
        for table, col in (("employees", "pin_hash"), ("approvals", "requested_by"), ("sessions", "focus_json"), ("followups", "emailed_at")):
            if col not in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
        _seed_parts(c)
        if c.execute("SELECT count(*) FROM employees").fetchone()[0]:
            return
    tech_phone = os.environ.get("DEMO_TECH_PHONE", "+14165550111")
    cust_phone = os.environ.get("DEMO_CUSTOMER_PHONE", "+14165550199")
    weekdays = {d: ["07:30", "16:00"] for d in ["mon", "tue", "wed", "thu", "fri"]}
    tue_sat = {d: ["09:00", "17:30"] for d in ["tue", "wed", "thu", "fri", "sat"]}
    emp = lambda name, phone, role, soul, skills, shift, pin: ex(
        "INSERT INTO employees(name, phone, role, soul_md, skills_json, shift_json, pin_hash) VALUES(?,?,?,?,?,?,?)",
        name, phone, role, soul, json.dumps(skills), json.dumps(shift), hash_pin(pin))
    dave = emp("Dave Moreau", tech_phone, "technician", DAVE_SOUL, ["general", "brakes", "safety_cert"], weekdays, "1111")
    priya = emp("Priya Nair", "+14165550112", "technician", PRIYA_SOUL, ["general", "diagnostics"], tue_sat, "2222")
    marco = emp("Marco Silva", "+14165550113", "technician", MARCO_SOUL, ["general", "tires", "brakes"],
                {d: ["10:00", "18:30"] for d in ["mon", "tue", "wed", "thu", "fri"]}, "3333")
    emp("Alex Chen", "+14165550100", "owner", ALEX_SOUL, [], {d: ["08:00", "18:00"] for d in ["mon", "tue", "wed", "thu", "fri", "sat"]}, "0000")
    ts = now().isoformat()
    jordan = ex("INSERT INTO customers(name, phone, email, consent_calls, consent_at, consent_source) VALUES(?,?,?,?,?,?)",
                "Jordan Lee", cust_phone, "jordan@example.com", 1, ts, "seed")
    sam = ex("INSERT INTO customers(name, phone, consent_calls, consent_at, consent_source) VALUES(?,?,?,?,?)",
             "Sam Okafor", "+14165550188", 1, ts, "seed")
    veh = lambda cust, y, mk, md, plate, vin: ex(
        "INSERT INTO vehicles(customer_id, year, make, model, plate, vin) VALUES(?,?,?,?,?,?)", cust, y, mk, md, plate, vin)
    civic = veh(jordan, 2018, "Honda", "Civic", "CBXR 412", "2HGFC2F58JH512345")
    f150 = veh(sam, 2020, "Ford", "F-150", "BNTK 908", "1FTEW1EP0LKD54321")
    escape = veh(sam, 2014, "Ford", "Escape", "BXKM 553", "1FMCU9GX1EUA67890")
    day = now().replace(hour=8, minute=0, second=0)
    for cust, veh_id, svc, concern, h, mins, bay, emp_id, status in [
        (jordan, civic, "brakes", "Grinding when braking", 0, 120, 1, dave, "in_progress"),
        (sam, f150, "oil_change", "Oil change, 8k km", 3, 45, 2, dave, "scheduled"),
    ]:
        start = day + timedelta(hours=h)
        appt = ex("INSERT INTO appointments(customer_id, vehicle_id, service, concern, start, end, bay, employee_id, status) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", cust, veh_id, svc, concern, start.isoformat(),
                  (start + timedelta(minutes=mins)).isoformat(), bay, emp_id, "booked")
        ex("INSERT INTO jobs(appointment_id, employee_id, status, estimate_cents) VALUES(?,?,?,?)",
           appt, emp_id, status, 38000 if svc == "brakes" else 8900)
    escape16 = veh(sam, 2016, "Ford", "Escape", "CTWL 207", None)
    prius = veh(jordan, 2015, "Toyota", "Prius", "BRPH 381", None)
    PAST = [
        (escape, sam, "diagnostic", "Check engine light, shaking at idle", dave, "2023-03-14T09:00", 14000,
         "P0301 cylinder 1 misfire on the 2014 Escape. Swapped coils to confirm, coil pack #2 failed. Replaced coil pack, cleared code, 40 min, $140."),
        (escape16, sam, "diagnostic", "Rough idle, flashing check engine", priya, "2024-01-23T09:30", 16500,
         "P0302 misfire on the 2016 Escape. Plugs were worn and gapped out. Replaced spark plugs, no coil fault. $165."),
        (civic, jordan, "brakes", "Pulsing brake pedal", dave, "2023-09-06T08:00", 42000,
         "Civic front rotors worn below minimum thickness and warped. Replaced rotors and pads. $420."),
        (f150, sam, "diagnostic", "Rattle on cold start", dave, "2024-02-13T08:30", 118000,
         "F-150 3.5 cam phaser rattle on cold start. Quoted timing chain and phaser job, customer approved. $1180."),
        (prius, jordan, "diagnostic", "Hybrid system warning, fan noise", priya, "2024-06-11T10:00", 9500,
         "Prius hybrid battery cooling fan clogged with pet hair. Cleaned fan and intake duct, no battery fault. $95."),
        (civic, jordan, "oil_change", "Oil change", dave, "2024-10-08T08:00", 8900,
         "Civic oil and filter. Rear brake pads at 4 mm, advised customer."),
        (f150, sam, "tires", "Winter tire swap", dave, "2024-11-19T09:00", 12000,
         "F-150 winter tire swap and TPMS relearn. All four sensors good."),
        (prius, jordan, "safety", "Safety certificate", priya, "2025-04-22T09:30", 15000,
         "Prius safety inspection passed. Replaced worn wiper blades and one headlight bulb."),
    ]
    # shop memory: past picked-up jobs
    for veh_id, cust, svc, concern, emp_id, d, cents, note in PAST:
        start = datetime.fromisoformat(d).replace(tzinfo=tz())
        appt = ex("INSERT INTO appointments(customer_id, vehicle_id, service, concern, start, end, bay, employee_id, status) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", cust, veh_id, svc, concern, start.isoformat(),
                  (start + timedelta(hours=1)).isoformat(), 1, emp_id, "completed")
        job = ex("INSERT INTO jobs(appointment_id, employee_id, status, estimate_cents) VALUES(?,?,?,?)", appt, emp_id, "picked_up", cents)
        ex("INSERT INTO notes(job_id, author, text, created_at) VALUES(?,?,?,?)", job, "Dave Moreau" if emp_id == dave else "Priya Nair",
           note, start.isoformat())

    # a working week around today: customers, vehicles, history, today's extras, and what's stuck on parts/approval
    owners, ids = {}, {"D": dave, "P": priya, "M": marco}
    for i, (name, phone, cars) in enumerate(CUSTOMERS):
        cid = ex("INSERT INTO customers(name, phone, consent_calls, consent_at, consent_source) VALUES(?,?,?,?,?)",
                 name, phone, int(i % 7 != 3), ts, "seed")
        for y, mk, md, plate in cars:
            owners[plate] = (cid, veh(cid, y, mk, md, plate, None))
    today = now().replace(hour=0, minute=0, second=0)
    closed = lambda d: d.weekday() == 6 or d.date().isoformat() in rules()["holidays"]
    prev = today - timedelta(days=1)
    while closed(prev):
        prev -= timedelta(days=1)
    mondays = today - timedelta(days=today.weekday())
    n = 0

    def book(d, hm, svc, plate, tech, bay, status=None, note=None):
        nonlocal n
        n += 1
        cid, vid = owners[plate]
        start = d.replace(hour=int(hm[:2]), minute=int(hm[3:]))
        end = start + timedelta(minutes=rules()["services"][svc]["minutes"])
        past = d < today
        appt = ex("INSERT INTO appointments(customer_id, vehicle_id, service, concern, start, end, bay, employee_id, status) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", cid, vid, svc, CONCERNS[svc][n % len(CONCERNS[svc])], start.isoformat(),
                  end.isoformat(), bay, ids[tech], "completed" if past else "booked")
        job = ex("INSERT INTO jobs(appointment_id, employee_id, status, estimate_cents) VALUES(?,?,?,?)",
                 appt, ids[tech], status or ("picked_up" if past else "scheduled"), EST[svc] + 1000 * (n % 3))
        if note:
            ex("INSERT INTO notes(job_id, author, text, created_at) VALUES(?,?,?,?)", job,
               {"D": "Dave Moreau", "P": "Priya Nair", "M": "Marco Silva"}[tech], note, start.isoformat())
        return job

    for off, hm, svc, plate, tech, bay in WEEK:
        d = mondays + timedelta(days=off)
        if closed(d) or d in (today, prev):
            continue
        book(d, hm, svc, plate, tech, bay, note=PAST_NOTES.get((off, plate)) if d < today else None)
    book(prev, "09:00", "brakes", "BHVQ 659", "D", 1, "done", "Outback front pads and rotors done, ready for pickup.")
    book(prev, "12:30", "oil_change", "CAEK 376", "D", 1, "done")
    book(prev, "09:00", "diagnostic", "CPSF 733", "P", 3, "waiting_parts",
         "Sentra MAF sensor failed. Parts ETA: tomorrow afternoon, sensor on order.")
    bmw = book(prev, "10:30", "diagnostic", "BPMA 643", "P", 3, "waiting_approval", "BMW 328i coolant leak at the water pump. Needs pump and thermostat.")
    ex("INSERT INTO approvals(job_id, item, amount_cents, created_at) VALUES(?,?,?,?)", bmw, "water pump and thermostat", 78000, ts)
    book(today, "09:30", "diagnostic", "CYPB 286", "P", 3, "in_progress")
    book(today, "12:30", "tires", "CKQM 851", "D", 1)
    book(today, "13:00", "tires", "CZGW 019", "M", 2)


def reset():
    Path(DB_PATH).unlink(missing_ok=True)
    seed()


if __name__ == "__main__":
    reset()
    print("seeded", DB_PATH)
