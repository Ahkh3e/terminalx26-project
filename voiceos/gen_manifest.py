"""Regenerate voiceos.integration.json from tools.py so schemas have one source. Run: python3 voiceos/gen_manifest.py"""
import copy
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import tools  # noqa: E402

EXPOSED = ["check_availability", "find_customer", "book_appointment", "update_appointment", "get_job_status",
           "tech_jobs", "update_job_status", "add_note", "request_customer_approval", "record_approval",
           "take_message", "add_dnc", "search_notes", "decode_vin", "check_recalls", "set_estimate", "list_followups",
           "complete_followup", "shop_schedule", "lookup_parts", "order_part", "parts_status"]

UTTERANCE = {"type": "string", "description": "The user's exact words that led to this call, verbatim. Always fill this."}


def card(title, fields, confirm):
    return {"schemaVersion": 1, "root": {
        "type": "card", "title": title,
        "children": [{"type": "textField", "bind": "{{%s}}" % f, "label": label} for f, label in fields],
        "footer": [{"type": "actions", "items": [{"label": "Cancel", "role": "cancel"},
                                                 {"label": confirm, "role": "confirm", "color": "accent"}]}]}}


CONFIRM = {
    "book_appointment": card("Book appointment", [("name", "Customer"), ("vehicle", "Vehicle"), ("concern", "Concern"), ("start", "When")], "Book it"),
    "request_customer_approval": card("Ask customer to approve", [("item", "Work"), ("amount_dollars", "Amount ($)")], "Send for approval"),
    "record_approval": card("Record customer decision", [("approver_name", "Approved by")], "Record"),
    "add_dnc": card("Add to do-not-call", [("phone", "Phone")], "Add"),
}


def manifest():
    out = []
    for name in EXPOSED:
        t = tools.TOOLS[name]
        schema = copy.deepcopy(t["schema"])
        schema["properties"]["utterance"] = UTTERANCE
        schema["additionalProperties"] = False
        entry = {"name": name, "title": name.replace("_", " ").capitalize(), "description": t["description"], "inputSchema": schema}
        if name in CONFIRM:
            entry["confirmation"] = CONFIRM[name]
        out.append(entry)
    return {
        "schemaVersion": 1,
        "id": "ca.airdesk.frontdesk",
        "version": "0.1.0",
        "name": "Airdesk Shop Copilot",
        "summary": "Voice copilot for repair shops: approvals that hold up under Ontario's 10% rule, callbacks that chase themselves, and shop memory.",
        "description": "Talk to your shop. Book against real bay and technician availability, get extra work approved with the estimate-vs-revised total checked against Ontario's 10% rule, hear spoken callback reminders, search past repair notes, and decode VINs with NHTSA recalls.",
        "categories": ["productivity", "business"],
        "publisher": {"id": "airdesk", "name": "Airdesk"},
        "runtime": {"kind": "local-mcp", "command": "node", "args": ["server.ts"]},
        "permissions": [{"kind": "network", "domains": ["localhost", "127.0.0.1"] + ([os.environ["AIRDESK_DOMAIN"]] if os.environ.get("AIRDESK_DOMAIN") else [])}, {"kind": "notify"}],
        "preferences": [
            {"name": "AIRDESK_URL", "title": "Shop backend URL", "type": "text", "required": True, "default": "http://localhost:8000"},
            {"name": "AIRDESK_API_KEY", "title": "Shop backend key", "type": "password"},
            {"name": "EMPLOYEE_ID", "title": "Who uses this computer", "type": "select", "default": "",
             "options": [{"label": "Front desk", "value": ""}, {"label": "Dave Moreau (tech)", "value": "1"},
                         {"label": "Priya Nair (tech)", "value": "2"},
                         {"label": "Marco Silva (tech)", "value": "3"}]},
        ],
        "tools": out,
        "asr": {"vocabulary": ["Northside", "Civic", "F-150", "rotors", "calipers", "brake pads", "bay", "Dave", "Priya",
                               "oil change", "safety inspection", "check engine", "Jordan Lee", "Accord", "Marco", "Akebono", "Bosch", "Michelin", "Escape", "Prius", "P0301", "coil pack", "VIN", "recalls"]},
    }


if __name__ == "__main__":
    path = Path(__file__).parent / "voiceos.integration.json"
    path.write_text(json.dumps(manifest(), indent=2) + "\n")
    print("wrote", path, len(EXPOSED), "tools")
