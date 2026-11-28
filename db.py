import hashlib
import hmac
import json
import os
import random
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
# make|model|from|to|weight: the shop's customer fleet and the span of years each parts platform covers
GROUPS = [g.split("|") for g in """Honda|Civic|2012|2015|2
Honda|Civic|2016|2021|5
Honda|Civic|2022|2024|2
Honda|CR-V|2012|2016|2
Honda|CR-V|2017|2022|4
Honda|Odyssey|2011|2017|1
Honda|Odyssey|2018|2024|1
Toyota|Corolla|2009|2013|1
Toyota|Corolla|2014|2019|3
Toyota|Corolla|2020|2024|3
Toyota|RAV4|2013|2018|3
Toyota|RAV4|2019|2023|4
Toyota|Camry|2012|2017|2
Toyota|Camry|2018|2024|2
Toyota|Highlander|2014|2019|2
Toyota|Sienna|2011|2020|2
Toyota|Tacoma|2016|2023|2
Toyota|Prius|2010|2015|1
Ford|F-150|2009|2014|2
Ford|F-150|2015|2023|5
Ford|Escape|2013|2016|2
Ford|Escape|2017|2022|3
Ford|Fusion|2013|2020|1
Ford|Transit|2015|2023|1
Chevrolet|Silverado 1500|2007|2013|1
Chevrolet|Silverado 1500|2014|2018|2
Chevrolet|Silverado 1500|2019|2024|2
Chevrolet|Equinox|2018|2023|2
Chevrolet|Malibu|2016|2022|1
Ram|1500|2013|2018|2
Ram|1500|2019|2024|2
Hyundai|Elantra|2017|2020|2
Hyundai|Elantra|2021|2023|2
Hyundai|Tucson|2016|2021|2
Hyundai|Tucson|2022|2024|2
Hyundai|Sonata|2020|2023|1
Hyundai|Ioniq 5|2022|2024|1
Kia|Sportage|2017|2022|2
Kia|Forte|2014|2023|1
Mazda|Mazda3|2014|2018|2
Mazda|Mazda3|2019|2024|2
Mazda|CX-5|2017|2023|2
Nissan|Rogue|2014|2020|3
Nissan|Rogue|2021|2024|2
Nissan|Sentra|2020|2024|1
Nissan|Altima|2013|2018|1
Subaru|Outback|2015|2019|2
Subaru|Forester|2014|2018|1
Subaru|Impreza|2017|2023|1
Volkswagen|Jetta|2011|2018|2
Volkswagen|Golf|2015|2021|1
Volkswagen|Tiguan|2018|2024|1
Tesla|Model 3|2017|2023|2
Tesla|Model Y|2020|2024|2
Dodge|Grand Caravan|2011|2020|2
Chrysler|Pacifica|2017|2023|1
Jeep|Cherokee|2014|2018|1
BMW|328i|2012|2015|1
Mercedes-Benz|Sprinter|2014|2023|1""".split("\n")]
MODEL_SPECS = """Civic|215/55R16|A|51R|26/16
CR-V|235/60R18|B|51R|26/17
Odyssey|235/65R17|B|24F|26/16
Corolla|205/55R16|A|35|26/16
RAV4|225/65R17|B|35|26/16
Camry|215/55R17|B|24F|26/18
Highlander|245/60R18|B|24F|26/18
Sienna|235/60R17|B|24F|26/18
Tacoma|265/70R16|C|27F|22/20
Prius|195/65R15|A|35|26/16
F-150|265/65R18|D|65|22/22
Escape|225/60R17|C|96R|26/16
Fusion|235/50R17|C|96R|26/20
Transit|235/65R16|D|65|24/24
Silverado 1500|265/65R18|D|78|22/22
Equinox|235/65R17|B|47|26/17
Malibu|235/55R17|B|47|26/18
1500|275/55R20|D|27F|22/22
Elantra|205/55R16|A|47|26/16
Tucson|235/60R18|B|124R|26/16
Sonata|225/55R17|B|124R|26/18
Ioniq 5|235/55R19|-|H5|26/16
Sportage|235/60R18|B|124R|26/16
Forte|205/55R16|A|47|26/16
Mazda3|205/60R16|A|51R|26/16
CX-5|225/55R19|B|51R|26/17
Rogue|225/65R17|B|35|26/16
Sentra|205/60R16|A|35|26/16
Altima|215/55R17|B|35|26/18
Outback|225/60R17|C|35|26/16
Forester|225/60R17|C|35|26/17
Impreza|205/55R16|C|35|26/16
Jetta|205/55R16|E|H5|24/19
Golf|225/45R17|E|H5|24/19
Tiguan|235/55R17|E|H6|26/18
Model 3|235/45R18|-|H5|26/16
Model Y|255/45R19|-|H5|26/16
Grand Caravan|225/65R17|B|34|26/17
Pacifica|235/65R17|B|H6|26/16
Cherokee|225/65R17|B|H6|26/16
328i|225/50R17|E|H6|24/19
Sprinter|235/65R16|D|H7|24/24"""  # model|tire size|plug type|12V group|wiper sizes (EVs have no plugs)
EV = {"Model 3", "Model Y", "Ioniq 5"}
SIZES = {"Civic": "215/55R16", "Corolla": "205/55R16", "RAV4": "225/65R17", "CR-V": "235/60R18", "F-150": "265/65R18", "Silverado 1500": "265/65R18",
         "1500": "275/55R20", "Escape": "225/60R17", "Rogue": "225/65R17", "Elantra": "205/55R16", "Tucson": "235/60R18", "Mazda3": "205/60R16",
         "CX-5": "225/55R19", "Model 3": "235/45R18", "Model Y": "255/45R19", "Ioniq 5": "235/55R19", "Outback": "225/60R17", "Jetta": "205/55R16",
         "Sienna": "235/60R17", "Odyssey": "235/65R17", "Grand Caravan": "225/65R17", "Sprinter": "235/65R16C"}
OEM = {"Ford": "Motorcraft", "Chevrolet": "ACDelco", "Ram": "Mopar", "Dodge": "Mopar", "Jeep": "Mopar", "Chrysler": "Mopar"}
# category -> (brands, base dollars, code); "OEM" means the maker's own brand
CATS = {"front brake pads": (["Akebono", "Bosch", "Brembo", "ACDelco", "Raybestos"], 62, "FP"),
        "front brake rotors (pair)": (["Brembo", "Bosch", "Raybestos"], 135, "FR"),
        "rear brake pads": (["Akebono", "Bosch", "Raybestos"], 48, "RP"),
        "brake caliper": (["Brembo", "ACDelco"], 165, "BC"),
        "oil filter": (["Fram", "Wix", "Bosch", "OEM"], 11, "OF"),
        "cabin air filter": (["Fram", "Bosch", "Wix"], 24, "CF"),
        "engine air filter": (["Fram", "Wix", "Bosch", "OEM"], 28, "AF"),
        "engine oil (5 qt)": (["Castrol", "OEM", "Mobil"], 42, "EO"),
        "transmission fluid (4 L)": (["OEM", "Castrol"], 48, "TF"),
        "brake fluid (1 L)": (["Bosch", "OEM"], 16, "BF"),
        "spark plugs (set)": (["NGK", "Denso", "Bosch"], 52, "SP"),
        "ignition coil": (["Denso", "NGK", "Bosch", "OEM"], 68, "IC"),
        "wiper blades": (["Bosch", "Michelin"], 36, "WB"),
        "12V battery": (["Bosch", "Interstate", "OEM"], 185, "BT"),
        "serpentine belt": (["Gates", "Bosch"], 42, "SB"),
        "O2 sensor": (["Denso", "Bosch", "NGK"], 95, "OS"),
        "ABS wheel speed sensor": (["Bosch", "ACDelco", "Denso"], 78, "AS"),
        "TPMS sensor": (["Bosch", "ACDelco", "Continental"], 58, "TS"),
        "front strut assembly": (["Monroe", "KYB", "Moog"], 185, "ST"),
        "sway bar link": (["Moog", "Monroe"], 34, "SL"),
        "headlight bulb (pair)": (["Bosch", "Osram"], 28, "HB"),
        "winter tires (set of 4)": (["Michelin", "Bridgestone", "Nokian", "Continental"], 880, "WT"),
        "all-season tires (set of 4)": (["Michelin", "Continental", "Bridgestone"], 760, "AT")}
ICE_ONLY = {"oil filter", "spark plugs (set)", "ignition coil", "O2 sensor", "serpentine belt", "engine air filter", "engine oil (5 qt)", "transmission fluid (4 L)"}
LINES = {"Michelin": "X-Ice Snow", "Bridgestone": "Blizzak WS90", "Nokian": "Hakkapeliitta R5", "Continental": "VikingContact 7"}
FIRST = """Aarav Adaeze Ahmed Alejandra Amelia Andrei Anika Arjun Aylin Benjamin Bilal Camila Dmitri Elias Emeka Esther Farah Gabriel Grace Hamza Hiro Imani
Isabelle Jasmine Jun Kavya Kwame Layla Leila Lucas Mateo Mei Mohammed Nadia Naveen Noah Olumide Parisa Rahul Ravi Rohan Sana Selin Shreya Thanh Theo
Tomasz Valentina Vikram Yasmin Yusuf Zainab Zoe Anita Brian Cheryl Dwayne Fiona Greg Hassan Ines""".split()
LAST = """Abdi Bakshi Bouchard Campbell Chowdhury Costa Dang Dhillon Edwards Fernandes Gagnon Gill Grewal Hassan Ibrahim Ivanov Jovanovic Kaur Khan Kim
Kowalczyk Leung MacDonald Mahmoud Mehta Morin Nguyen Novak Okoye Osei Papadakis Pereira Pham Rahimi Reyes Rodrigues Sandhu Santos Sharma Silva Singh
Sokolov Tran Wong Yilmaz Zhou Thompson Tremblay Brown Wilson Roy""".split()
AVOID = ("maria", "zara", "quinn", "wren", "jordan", "sam", "marco", "dave", "priya", "alex", "test", "lopez", "lena", "pat ")
NOTES = {
    "brakes": ["{v} front pads at {mm} mm, rotors {rot}. Replaced pads and {act}, bled the system. ${p}.",
               "{v} grinding from the rear. Rear pads metal on metal and a seized caliper slide. Freed and greased it, new rear pads. ${p}.",
               "{v} soft pedal. Weeping rear wheel cylinder, replaced it and flushed the brake fluid. ${p}.",
               "{v} pulsing under braking, front rotor runout {mm}0 microns. Resurfaced the rotors and fitted new pads. ${p}.",
               "{v} ABS light on. Front wheel speed sensor failed, replaced it and cleaned the tone ring. ${p}."],
    "diagnostic": ["{code} on the {v}. {cause}. {fix}, cleared the code and road tested. ${p}.",
                   "{v} check engine light. {code}: {cause}. {fix}. Verified no pending codes after two drive cycles. ${p}."],
    "oil_change": ["{v} oil and filter, {qt} qt {w}. Tire pressures set to {psi} psi. ${p}.",
                   "{v} oil change. Rear pads at {mm} mm, advised the customer. Cabin filter dirty, offered a replacement. ${p}.",
                   "{v} oil change and rotation. Serpentine belt showing cracks, quoted a replacement. ${p}."],
    "tires": ["{v} winter tire swap. Old tread {mm}/32, TPMS relearn done, torqued to {tq} ft-lb. ${p}.",
              "{v} slow leak in the {side} rear. Nail in the tread, plugged and rebalanced. ${p}.",
              "{v} tire rotation and balance. Uneven wear on the inner edges, alignment check recommended. ${p}."],
    "safety": ["{v} safety inspection passed. Replaced a headlight bulb and wiper blades. ${p}.",
               "{v} safety inspection failed on corroded brake lines. Replaced the lines, passed on recheck. ${p}.",
               "{v} safety inspection: front lower ball joint worn past spec. Replaced it and the certificate was issued. ${p}."]}
CODES = [("P0420", "Catalyst efficiency below threshold, downstream O2 reading flat", "Replaced the downstream O2 sensor"),
         ("P0171", "System too lean, cracked intake hose", "Replaced the hose and reset fuel trims"),
         ("P0455", "Large EVAP leak, gas cap seal cracked", "New gas cap"),
         ("P0300", "Random misfire, plugs worn past gap spec", "Replaced the spark plugs"),
         ("P0128", "Thermostat stuck open", "Replaced the thermostat and topped up coolant"),
         ("P0442", "Small EVAP leak at the purge valve", "Replaced the purge valve"),
         ("P0507", "High idle, dirty throttle body", "Cleaned the throttle body and relearned idle"),
         ("P2096", "Post-catalyst fuel trim lean", "Replaced the upstream O2 sensor"),
         ("U0100", "Lost comms with the ECM, loose battery ground", "Cleaned and tightened the ground strap")]
SPECIALS = [("diagnostic", "BPMA 643", "waiting_approval", "BMW 328i coolant leak at the water pump. Needs pump and thermostat."),
            ("brakes", "BHVQ 659", "done", "Outback front pads and rotors done, ready for pickup."),
            ("oil_change", "CAEK 376", "done", None),
            ("diagnostic", "CPSF 733", "waiting_parts", "Sentra MAF sensor failed. Parts ETA: tomorrow afternoon, sensor on order.")]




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
    have = {(f["make"], f["model"], *f["years"], cat) for *_, cat, fits, _p, _s, _st, _e in PARTS for f in
            [{"make": x.split("|")[0], "model": x.split("|")[1], "years": [int(x.split("|")[2]), int(x.split("|")[3])]} for x in fits]}
    used, rng = {p[0] for p in PARTS}, random.Random(11)
    by_make, spec = {}, {m: dict(zip(("tire", "plug", "batt", "wiper"), v)) for m, *v in (l.split("|") for l in MODEL_SPECS.split("\n"))}
    for mk, md, y0, y1, _ in GROUPS:
        by_make.setdefault(mk, []).append((mk, md, int(y0), int(y1)))

    def add(cat, brand, name, groups, price):
        fits = [{"make": g[0], "model": g[1], "years": [g[2], g[3]]} for g in groups
                if (*g, cat) not in have and not (g[1] in EV and cat in ICE_ONLY)]
        if not fits:
            return
        pn = f"{brand[:3].upper()}-{CATS[cat][2]}{len(used):03d}"
        used.add(pn)
        tire, stocked = "tires" in cat, rng.random() > 0.25
        c.execute("INSERT INTO parts(part_number, brand, name, category, fits_json, price_cents, supplier, stock, eta_days) VALUES(?,?,?,?,?,?,?,?,?)",
                  (pn, brand, name, cat, json.dumps(fits), round(price * rng.uniform(0.9, 1.15)) * 100,
                   rng.choice(["Lakeshore Tire", "Eglinton Tire & Brake"] if tire else ["Metro Auto Supply", "Northside Parts Depot", "Parkdale Auto Parts", "Harbourfront Parts Co."]),
                   rng.randint(1, 12) if stocked else 0, 0 if stocked else rng.randint(1, 4)))

    for mk, groups in by_make.items():  # one family per make: brakes, filters, suspension and sensors
        for cat in ("front brake pads", "rear brake pads", "front brake rotors (pair)", "oil filter", "engine air filter", "cabin air filter",
                    "front strut assembly", "O2 sensor", "TPMS sensor", "serpentine belt"):
            brands = CATS[cat][0]
            for brand in (brands[:2] if "brake" in cat else brands[:1]):
                add(cat, OEM.get(mk, "Wix") if brand == "OEM" else brand, rng.choice(["Premium", "OE Replacement", "Pro Series"]), groups, CATS[cat][1] * rng.uniform(0.9, 1.5))
    for key, cats in (("tire", ("winter tires (set of 4)", "all-season tires (set of 4)")), ("plug", ("spark plugs (set)",)),
                      ("batt", ("12V battery",)), ("wiper", ("wiper blades",))):
        for val in sorted({v[key] for v in spec.values()} - {"-"}):
            groups = [g for gs in by_make.values() for g in gs if spec.get(g[1], {}).get(key) == val]
            for cat in cats:
                for brand in rng.sample(CATS[cat][0], min(2, len(CATS[cat][0]))):
                    base = CATS[cat][1] + (int(val.split("R")[1][:2]) - 16) * 70 if key == "tire" else CATS[cat][1]
                    line = {"tire": f"{LINES.get(brand, 'CrossClimate2')} {val}", "plug": f"Iridium {val}", "batt": f"Group {val}", "wiper": f"{val} in"}[key]
                    add(cat, brand, line, groups, base)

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

    # the shop's fleet: hand-picked customers first (the tests and demo lean on them), then generated ones
    import tools  # lazy: tools imports db; the schedule below is built with the same _free rules the tools enforce
    rng, owners, ids = random.Random(7), {}, {"D": dave, "P": priya, "M": marco}
    for i, (name, phone, cars) in enumerate(CUSTOMERS):
        cid = ex("INSERT INTO customers(name, phone, email, consent_calls, consent_at, consent_source) VALUES(?,?,?,?,?,?)",
                 name, phone, f"{name.lower().replace(' ', '.').replace(chr(39), '')}@example.com" if i % 10 < 7 else None, int(i % 7 != 3), ts, "seed")
        for y, mk, md, plate in cars:
            owners[plate] = (cid, veh(cid, y, mk, md, plate, None))
    plates, names, phones = set(owners) | {"CBXR 412", "BNTK 908", "BXKM 553", "CTWL 207", "BRPH 381"}, set(), 0
    weights = [int(g[4]) for g in GROUPS]
    for n in range(57):
        while True:
            name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
            if name not in names and not any(w in name.lower() for w in AVOID):
                break
        names.add(name)
        phones += 1
        email = f"{name.lower().replace(' ', '.')}@example.com" if rng.random() < 0.7 else None
        cid = ex("INSERT INTO customers(name, phone, email, consent_calls, consent_at, consent_source) VALUES(?,?,?,?,?,?)",
                 name, f"+1{rng.choice(['416', '647', '437'])}555{400 + phones:04d}", email, int(rng.random() < 0.8), ts, "seed")
        for _ in range(1 + (n % 3 == 0 and n < 69)):
            mk, md, y0, y1, _w = rng.choices(GROUPS, weights)[0]
            year = rng.randint(int(y0), int(y1))
            while md == "Escape" and year == 2014:
                year = rng.randint(int(y0), int(y1))
            while (plate := "".join(rng.choice("BCDFGHJKLMNPRSTVWXZ") for _ in range(4)) + f" {rng.randint(100, 999)}") in plates:
                pass
            plates.add(plate)
            owners[plate] = (cid, veh(cid, year, mk, md, plate, None))
    pool = q("SELECT id, customer_id, model FROM vehicles WHERE customer_id>2 AND plate NOT IN ('CYPB 286', 'CKQM 851', 'CZGW 019')")

    # the schedule: two weeks back, today, two weeks ahead, placed with the live scheduling rules
    r, today = rules(), now().replace(hour=0, minute=0, second=0)
    closed = lambda d: d.weekday() == 6 or d.date().isoformat() in r["holidays"]
    prev = today - timedelta(days=1)
    while closed(prev):
        prev -= timedelta(days=1)
    reserve = today + timedelta(days=(7 - today.weekday()) % 7 or 7)  # next Monday morning stays open for the demo
    emps = q("SELECT * FROM employees WHERE role='technician'")
    mem = q("SELECT id, start, end, bay, employee_id, status FROM appointments WHERE start>=?", (today - timedelta(days=15)).isoformat())
    names_by_id = {dave: "Dave Moreau", priya: "Priya Nair", marco: "Marco Silva"}
    rows, n = [], 0

    def add(d, hm, svc, cid, vid, tech, bay, status, note=None):
        nonlocal n
        n += 1
        start = d.replace(hour=int(hm[:2]), minute=int(hm[3:]))
        end = start + timedelta(minutes=r["services"][svc]["minutes"])
        appt = ex("INSERT INTO appointments(customer_id, vehicle_id, service, concern, start, end, bay, employee_id, status) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", cid, vid, svc, CONCERNS[svc][n % len(CONCERNS[svc])], start.isoformat(), end.isoformat(), bay, tech,
                  "cancelled" if status == "cancelled" else "completed" if status in ("done", "picked_up") else "booked")
        job = ex("INSERT INTO jobs(appointment_id, employee_id, status, estimate_cents) VALUES(?,?,?,?)", appt, tech, status,
                 round(EST[svc] * rng.uniform(0.75, 1.35) / 500) * 500)
        mem.append({"id": appt, "start": start.isoformat(), "end": end.isoformat(), "bay": bay, "employee_id": tech, "status": "booked"})
        if note:
            ex("INSERT INTO notes(job_id, author, text, created_at) VALUES(?,?,?,?)", job, names_by_id[tech], note, start.isoformat())
        return job

    def place(d, svc, pool_emps):
        s_ = r["services"][svc]
        hours, dur = r["hours"][tools.WEEKDAYS[d.weekday()]], timedelta(minutes=s_["minutes"])
        times = [tools._hm(d, hours[0]) + timedelta(minutes=30 * i) for i in range(int(((int(hours[1][:2]) - int(hours[0][:2])) * 2)))]
        rng.shuffle(times)
        for t in times:
            if t + dur <= tools._hm(d, hours[1]) and not (d.date() == reserve.date() and t.hour < 12):
                hit = tools._free(t, t + dur, s_["skill"], appts=mem, emps=pool_emps, cfg=r)
                if hit:
                    return t, hit
        return None

    def note_for(svc, vid):
        v = one("SELECT * FROM vehicles WHERE id=?", vid)
        code, cause, fix = rng.choice(CODES)
        return rng.choice(NOTES[svc]).format(
            v=f"{v['year']} {v['model']}", mm=rng.randint(2, 9), rot=rng.choice(["warped", "grooved", "within spec", "scored"]), act=rng.choice(["rotors", "hardware"]),
            code=code, cause=cause, fix=fix, qt=rng.choice([4, 5, 6]), w=rng.choice(["0W-20", "5W-30", "5W-20"]), psi=rng.choice([32, 35, 36]),
            tq=rng.choice([80, 90, 100]), side=rng.choice(["left", "right"]), p=round(EST[svc] * rng.uniform(0.7, 1.3) / 100 / 5) * 5)

    # today's fixed extras (Dave's day stays Civic, F-150, Sonata)
    for hm, svc, plate, tech, bay, st in [("09:30", "diagnostic", "CYPB 286", "P", 3, "in_progress"), ("12:30", "tires", "CKQM 851", "D", 1, "scheduled"),
                                          ("13:00", "tires", "CZGW 019", "M", 2, "scheduled")]:
        add(today, hm, svc, *owners[plate], ids[tech], bay, st)
    # the previous open day's stuck jobs, for other customers
    for svc, plate, st, note in SPECIALS:
        d = prev
        while not (got := place(d, svc, emps)):
            d -= timedelta(days=1)
            while closed(d):
                d -= timedelta(days=1)
        job = add(d, got[0].strftime("%H:%M"), svc, *owners[plate], got[1][1]["id"], got[1][0], st, note)
        if st == "waiting_approval":
            ex("INSERT INTO approvals(job_id, item, amount_cents, created_at, requested_by) VALUES(?,?,?,?,?)", job, "water pump and thermostat", 78000, ts, "Priya")
    # everyone else, day by day
    avoid_today = {"Civic", "F-150", "Tucson", "Sonata", "Escape", "Prius"}
    for off in range(-14, 15):
        d = today + timedelta(days=off)
        if closed(d):
            continue
        busy_v, today_pool = set(), [e for e in emps if e["id"] != dave]
        for _ in range(rng.randint(5, 8) if off == 0 else rng.randint(8, 14)):
            svc = rng.choices(list(EST), [30, 20, 20, 20, 10])[0]
            cand = [v for v in pool if v["id"] not in busy_v and not (off == 0 and v["model"] in avoid_today)]
            v = rng.choice(cand)
            got = place(d, svc, today_pool if off == 0 else emps)
            if not got:
                continue
            busy_v.add(v["id"])
            t, (bay, tech) = got
            end = t + timedelta(minutes=r["services"][svc]["minutes"])
            st = ("cancelled" if rng.random() < 0.04 else "picked_up" if d < prev else rng.choice(["picked_up", "done"]) if d == prev
                  else ("done" if end <= now() else "in_progress" if t <= now() else "scheduled") if off == 0 else "scheduled")
            rows.append((add(d, t.strftime("%H:%M"), svc, v["customer_id"], v["id"], tech["id"], bay, st,
                             note_for(svc, v["id"]) if off < 0 and rng.random() < 0.5 and st != "cancelled" else None), d, svc, v, tech["id"], st))
    # a few jobs stuck on parts or on a customer's approval (never Jordan's)
    live = [x for x in rows if x[5] not in ("cancelled",) and prev - timedelta(days=2) <= x[1] <= today and x[2] in ("brakes", "diagnostic", "tires")]
    rng.shuffle(live)
    allparts = q("SELECT * FROM parts")
    for job, d, svc, v, tech, _st in live[:5]:
        veh_row = one("SELECT * FROM vehicles WHERE id=?", v["id"])
        fit = [p for p in allparts if tools._fits(p, veh_row)]
        if fit:
            p = rng.choice(fit)
            eta = (today + timedelta(days=max(p["eta_days"], 1))).date().isoformat()
            ex("UPDATE jobs SET status='waiting_parts' WHERE id=?", job)
            ex("INSERT INTO parts_orders(job_id, part_id, qty, status, eta, ordered_by, created_at) VALUES(?,?,?,?,?,?,?)", job, p["id"], 1, "ordered", eta, names_by_id[tech].split()[0], ts)
            ex("INSERT INTO notes(job_id, author, text, created_at) VALUES(?,?,?,?)", job, names_by_id[tech], f"Parts ETA: {p['brand']} {p['category']}, here {eta}.", ts)
    for job, d, svc, v, tech, _st in live[5:8]:
        ex("UPDATE jobs SET status='waiting_approval' WHERE id=?", job)
        ex("INSERT INTO approvals(job_id, item, amount_cents, created_at, requested_by) VALUES(?,?,?,?,?)", job,
           rng.choice(["rear brake pads and rotors", "front struts", "serpentine belt and tensioner", "control arm bushings"]), rng.randint(2, 9) * 10000, ts, names_by_id[tech].split()[0])


def reset():
    Path(DB_PATH).unlink(missing_ok=True)
    seed()


if __name__ == "__main__":
    reset()
    print("seeded", DB_PATH)
