"use client";

import { useEffect, useRef, useState } from "react";
import { apiPost } from "@/lib/api";

type Block = {
  blockRef: string; procedureName: string; areaName: string; startsAt: string;
  leadStaffRef?: string; assistantRefs: unknown[]; equipmentRefs: unknown[];
  status: string; version: number;
};
const labels = {
  overrun: "Procedure overrun", absence: "Staff unavailable", closure: "Room closed",
  equipment: "Equipment unavailable", emergency: "Emergency theatre reservation",
};
type Incident = {
  kind: keyof typeof labels; blockRef: string; minutes: string; offset: string; resourceRef: string;
};
type Plan = {
  priorityDelay: number; totalDelay: number; reassignments: number;
  changes: Array<{
    blockRef: string; procedure: string; oldStart: string; oldEnd: string; start: string; end: string;
    fromRoom: string; room: string; fromLead: string; lead: string; leadName: string;
  }>;
};
type Result = {
  readOnly: true; blockCount: number; incidentCount: number; plans: Plan[];
  examined: number; limited: boolean; reasons: string[]; timingExamined?: number; timingOnly?: Plan | null;
};

function refs(values: unknown[], field: string) {
  return (values || []).map(v => {
    const item = v as Record<string, unknown>;
    return typeof v === "object" && v ? item[field] || item.id : v;
  }).filter(Boolean).map(String);
}

function resources(b: Block, kind: Incident["kind"]) {
  if (kind === "equipment") return refs(b.equipmentRefs, "equipmentRef");
  if (kind === "absence") return Array.from(new Set([
    ...(b.leadStaffRef ? [b.leadStaffRef] : []), ...refs(b.assistantRefs, "staffRef"),
  ]));
  return [];
}

function time(value: string | number) {
  return new Date(value).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
}

function Options({ result }: { result: Result }) {
  const difference = result.timingOnly && result.plans.length
    ? result.timingOnly.totalDelay - result.plans[0].totalDelay : 0;
  return <div aria-live="polite" className="recoveryResult" style={{padding:8, background:"#edf8f7"}}>
    <p>{result.incidentCount} disruptions · {result.blockCount} blocks · {result.examined + (result.timingExamined || 0)} search steps</p>
    {result.timingOnly && <div style={{background:"#103f49",color:"white",borderRadius:8,padding:12}}>
      <b>Combined start delays</b>
      <div>Keep rooms and staff · {result.timingOnly.totalDelay} min</div>
      <div>Best found · {result.plans[0].totalDelay} min</div>
      {difference > 0 && <strong style={{color:"#8ce4cf"}}>{difference} fewer minutes across work blocks</strong>}
    </div>}
    {result.timingOnly === null && <p>No timing-only plan passed the checks.</p>}
    {!result.plans.length && <strong>No plan passed the checks. Review manually.</strong>}
    {result.reasons.map(reason => <p key={reason}>{reason}</p>)}
    {result.plans.map((plan, i) => <details key={i} open={i === 0} style={{
      margin: "8px 0", padding: 10, background: "white", borderRadius: 8, border: "1px solid #b8d5d2",
    }}>
      <summary style={{cursor:"pointer", fontWeight:700}}>
        {i === 0 ? "Best found" : "Option " + (i+1)} · {plan.totalDelay} min total delay
      </summary>
      <p>{plan.reassignments} reassigned {plan.reassignments === 1 ? "block" : "blocks"} · Priority score {plan.priorityDelay}</p>
      {plan.changes.map(c => <div key={c.blockRef} style={{borderTop:"1px solid #cee2df",padding:"6px 0"}}>
        <b>{c.procedure} · {c.blockRef}</b><br />
        {c.fromRoom === c.room ? c.room : c.fromRoom + " → " + c.room}<br />
        {time(c.oldStart)}–{time(c.oldEnd)} → <b>{time(c.start)}–{time(c.end)}</b>
        {c.fromLead !== c.lead && <div>Lead {c.fromLead} → {c.leadName} ({c.lead})</div>}
      </div>)}
    </details>)}
    <p>Lower scores come first. Each start delay is multiplied by its priority. Ties favour less delay, then fewer reassignments.
      {result.limited ? " Search bounded. Other options may exist." : ""} Review staffing, linked work and approvals before acting.</p>
  </div>;
}

export function RecoveryOptions({blocks, selected, premisesRef, operationalDate}: {
  blocks: Block[]; selected: Block; premisesRef: string; operationalDate: string;
}) {
  const active = blocks.filter(b => !["completed","done","cancelled"].includes(b.status));
  const initial: Incident = { kind:"overrun", blockRef:selected.blockRef, minutes:"45", offset:"0", resourceRef:"" };
  const [items, setItems] = useState<Incident[]>([initial]);
  const [result, setResult] = useState<Result | null>(null);
  const panel = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    if (result) panel.current?.scrollIntoView({block:"start"});
  }, [result]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  function update(next: Incident[]) {
    setItems(next);
    setError("");
    setResult(null);
  }
  function edit(index: number, patch: Partial<Incident>) {
    update(items.map((row,i) => {
      if (index !== i) return row;
      const next = {...row,...patch};
      if (patch.kind || patch.blockRef) {
        const block = active.find(b => b.blockRef === next.blockRef)!;
        next.resourceRef = resources(block,next.kind)[0] || "";
        next.offset = "0";
      }
      return next;
    }));
  }
  const valid = items.every(x => Number.isInteger(+x.minutes) && +x.minutes >= 1 && +x.minutes <= 720 &&
    x.offset !== "" && Number.isInteger(+x.offset) && Math.abs(+x.offset) <= 720 &&
    (!["absence","equipment"].includes(x.kind) || x.resourceRef));
  async function search() {
    setBusy(true);
    setError("");
    setResult(null);
    try {
      const data = await apiPost<Result>("/api/v11/master-board/recovery-options", {
        premisesRef, operationalDate,
        versions: Object.fromEntries(active.map(b => [b.blockRef, b.version])),
        incidents: items.map(x => ({...x, minutes:+x.minutes, offset:+x.offset, resourceRef:x.resourceRef || undefined})),
      });
      if (data?.readOnly !== true || !Array.isArray(data.plans)) throw new Error("No comparison returned. Refresh the board.");
      setResult(data);
    } catch(e) {
      setError(e instanceof Error ? e.message : "Unable to compare. Refresh the board.");
    } finally {
      setBusy(false);
    }
  }
  return <details ref={panel} className="recoveryOptions" style={{margin:"16px 0", background:"#edf8f7", color:"#113b43",
    borderRadius:10,padding:12,fontSize:14,lineHeight:1.45,overflowWrap:"anywhere"}}>
    <style>{".recoveryOptions :is(select,input){color:#113b43;background:white;min-width:0;width:100%;padding:7px;border-radius:6px}.recoveryOptions summary{cursor:pointer}.recoveryOptions button:disabled{opacity:.55}"}</style>
    <summary><b>Compare multiple disruptions</b> · Read only</summary>
    <p>Test up to 10 events together. No bookings will change. Times shown in {Intl.DateTimeFormat().resolvedOptions().timeZone}.</p>
    {result && items.some(item => item.kind === "emergency") &&
      <p>Emergency room time only. Confirm staffing, equipment and recovery separately.</p>}
    {result && <Options result={result}/>}
    <fieldset disabled={busy} style={{border:0, margin:0,padding:0,minWidth:0}}>
      {items.map((x,i) => {
        const b = active.find(row => row.blockRef === x.blockRef)!;
        const options = resources(b,x.kind);
        return <div key={i} style={{borderTop:"1px solid #b8d5d2",padding:"10px 0"}}>
          <label>Disruption {i+1}<select value={x.kind} onChange={e=>edit(i,{kind:e.target.value as Incident["kind"]})}>
            {Object.entries(labels).map(([key,label])=><option key={key} value={key}>{label}</option>)}
          </select></label>
          <label>Reference block {i+1}<select value={x.blockRef} onChange={e=>edit(i,{blockRef:e.target.value})}>
            {active.map(row=><option key={row.blockRef} value={row.blockRef}>
              {time(row.startsAt)} · {row.procedureName} · {row.areaName} · {row.blockRef}
            </option>)}
          </select></label>
          {["absence","equipment"].includes(x.kind) && (options.length ?
            <label>Unavailable ID<select value={x.resourceRef} onChange={e=>edit(i,{resourceRef:e.target.value})}>
              {options.map(id=><option key={id}>{id}</option>)}
            </select></label> : <p>No assigned resource. Choose another block.</p>)}
          <label>{x.kind==="overrun"?"Extra duration":"Duration"} (min)<input type="number" min={1} max={720} value={x.minutes}
            onChange={e=>edit(i,{minutes:e.target.value})}/></label>
          {x.kind !== "overrun" && <label>Minutes from original start · {time(Date.parse(b.startsAt)+Number(x.offset)*60000)}
            <input type="number" min={-720} max={720} value={x.offset} onChange={e=>edit(i,{offset:e.target.value})}/>
          </label>}
          {x.kind==="emergency" && <p>Theatre and turnover only. The emergency team, equipment and recovery need separate confirmation.</p>}
          {items.length>1 && <button type="button" onClick={()=>update(items.filter((_,j)=>j!==i))}>Remove {i+1}</button>}
        </div>;
      })}
      {items.length<10 && <button type="button" onClick={()=>update([...items,{...initial,kind:"closure"}])}>Add disruption</button>}
      {!valid && <p>Choose an assigned resource and whole minutes (duration 1–720, offset ±720).</p>}
      <button type="button" style={{margin:"6px 0 6px 6px",background:"#09655e"}} disabled={!valid} onClick={()=>void search()}>
        {busy?"Searching…":"Find plans"}
      </button>
    </fieldset>
    {error && <p role="alert">{error}</p>}

  </details>;
}
