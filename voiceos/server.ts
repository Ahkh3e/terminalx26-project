// VoiceOS local-mcp bridge: tools -> shop backend over HTTP; due follow-ups -> spoken VoiceOS reminders with buttons.
import { readFileSync } from "node:fs";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { CallToolRequestSchema, ListToolsRequestSchema } from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";

const manifest = JSON.parse(readFileSync(new URL("./voiceos.integration.json", import.meta.url), "utf8"));
const BASE = (process.env.AIRDESK_URL || "http://localhost:8000").replace(/\/$/, "");
const EMPLOYEE_ID = process.env.EMPLOYEE_ID ? Number(process.env.EMPLOYEE_ID) : undefined;
const HEADERS = { "content-type": "application/json", ...(process.env.AIRDESK_API_KEY ? { "x-airdesk-key": process.env.AIRDESK_API_KEY } : {}) };

async function api(path: string, body?: unknown) {
  const res = await fetch(BASE + path, {
    method: body === undefined ? "GET" : "POST", headers: HEADERS,
    body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(8000),
  });
  if (!res.ok) throw new Error(`backend ${res.status}: ${(await res.text()).slice(0, 200)}`);
  return res.json();
}

const when = (iso: string) => new Date(iso).toLocaleString("en-CA", { weekday: "short", hour: "numeric", minute: "2-digit" });

function glance(name: string, r: any) {
  if (r.error) return undefined;
  if (name === "check_availability" && r.slots?.length)
    return [{ type: "header", title: `Open slots: ${r.service}`, trailing: `${r.minutes} min` },
            { type: "keyValue", pairs: r.slots.map((s: any) => [s.spoken, s.technician]) }];
  if (name === "book_appointment")
    return [{ type: "header", title: "Booked", trailing: `Bay ${r.bay}` },
            { type: "keyValue", pairs: [["When", r.when], ["Tech", r.technician], ["Reminder", r.reminder_followup_id ? "Scheduled" : "No consent"], ["Shopmonkey", r.shopmonkey]] }];
  if (name === "tech_jobs")
    return [{ type: "header", title: `Plan for ${r.date}`, trailing: `${r.jobs.length} jobs` },
            { type: "keyValue", pairs: r.jobs.slice(0, 6).map((j: any) => [`Bay ${j.bay} · ${j.vehicle}`, `${when(j.start)} · ${j.status}`]) }];
  if (name === "request_customer_approval")
    return [{ type: "header", title: "Approval needed" },
            { type: "bars", labels: ["Written estimate", "Revised total"], values: [r.estimate_dollars, r.revised_total_dollars] },
            { type: "keyValue", pairs: [["Over estimate", `${r.pct_over_estimate}%`], ["Ontario 10% cap", r.exceeds_estimate_cap ? "Exceeded: customer must approve" : "Within cap"]] }];
  if (name === "record_approval")
    return [{ type: "header", title: "Approval recorded", trailing: r.status },
            { type: "keyValue", pairs: [["Item", r.item], ["Amount", `$${r.amount_dollars.toFixed(2)}`], ["Approver", r.approver]] }];
  if (name === "search_notes" && r.notes?.length)
    return [{ type: "header", title: "Shop memory", trailing: `${r.notes.length} found` },
            { type: "keyValue", pairs: r.notes.map((n: any) => [`${n.technician} · ${n.date} · ${n.vehicle}`, `$${n.cost_dollars.toFixed(0)}: ${n.note.slice(0, 110)}`]) }];
  if (name === "lookup_parts" && r.parts?.length)
    return [{ type: "header", title: `Parts for the ${r.vehicle}`, trailing: "demo catalog" },
            { type: "keyValue", pairs: r.parts.map((p: any) => [`${p.brand} ${p.name}`, `$${p.price_dollars} · ${p.in_stock ? "in stock" : p.eta}`]) }];
  if (name === "decode_vin")
    return [{ type: "header", title: `${r.year} ${r.make} ${r.model}` },
            { type: "keyValue", pairs: [["Trim", r.trim || "n/a"], ["Engine", r.engine || "n/a"], ["VIN", r.vin]] }];
  if (name === "check_recalls")
    return [{ type: "header", title: `${r.count} open recalls` },
            { type: "keyValue", pairs: r.recalls.map((x: any) => [`${x.campaign} · ${x.component.split(":")[0]}`, x.summary.slice(0, 120)]) }];
  return undefined;
}

const server = new Server({ name: "airdesk", version: manifest.version }, { capabilities: { tools: {} } });

server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: manifest.tools.map((t: any) => ({ name: t.name, title: t.title, description: t.description, inputSchema: t.inputSchema })),
}));

server.setRequestHandler(CallToolRequestSchema, async (req) => {
  const { utterance, ...args } = (req.params.arguments ?? {}) as Record<string, unknown>;
  try {
    const r = await api(`/api/voiceos/tool/${req.params.name}`, { args, employee_id: EMPLOYEE_ID, utterance });
    const blocks = glance(req.params.name, r);
    const payload = blocks ? { ...r, _voiceos_glance: { blocks } } : r;
    return { content: [{ type: "text", text: JSON.stringify(payload) }], isError: Boolean(r.error) };
  } catch (e) {
    return { content: [{ type: "text", text: `Shop system unreachable: ${(e as Error).message}` }], isError: true };
  }
});

const ACTIONS = [{ id: "called", label: "I called" }, { id: "snooze", label: "Snooze 15m" }];
const handled = new Set<string>();
const followupFor = new Map<string, number>(); // notificationId -> followup_id, in case VoiceOS doesn't echo data

server.setRequestHandler(
  z.object({ method: z.literal("voiceos/reminders/action"), params: z.object({ notificationId: z.string(), actionId: z.string(), data: z.any().optional() }) }),
  async ({ params }) => {
    const key = `${params.notificationId}:${params.actionId}`;
    if (!handled.has(key) && ACTIONS.some((a) => a.id === params.actionId)) {
      handled.add(key);
      const fid = params.data?.followup_id ?? followupFor.get(params.notificationId);
      if (fid !== undefined) await api(`/api/voiceos/reminders/${fid}/action`, { action: params.actionId });
    }
    return { ok: true };
  },
);

let polling = false;
let pushDisabled = false; // VoiceOS rejected a push once: leave callbacks to the list_followups tool
async function pollReminders() {
  if (polling || pushDisabled) return;
  polling = true;
  try {
    for (const r of await api("/api/voiceos/reminders")) {
      if (!pushDisabled) {
        try {
          const { notificationId } = await server.request(
            { method: "voiceos/reminders/trigger", params: { message: r.message, speak: true, actions: ACTIONS, data: { followup_id: r.followup_id } } } as any,
            z.object({ notificationId: z.string() }).passthrough(),
            { timeout: 10_000 },
          );
          followupFor.set(notificationId, r.followup_id);
          continue;
        } catch (e) {
          pushDisabled = true;
          clearInterval(timer);
          console.error("reminder push rejected, polling stopped, callbacks stay in list_followups:", (e as Error).message);
        }
      }
      // the backend already marked it notified; put it back silently so it is not lost
      await api(`/api/voiceos/reminders/${r.followup_id}/action`, { action: "requeue" });
    }
  } catch (e) {
    console.error("reminder poll failed:", (e as Error).message); // stderr only: stdout is the MCP channel
  } finally {
    polling = false;
  }
}

process.stdin.on("end", () => process.exit(0)); // VoiceOS closed the pipe; the poll timer would keep us alive
await server.connect(new StdioServerTransport());
const timer = setInterval(pollReminders, 2_000);
setTimeout(pollReminders, 1_000);
