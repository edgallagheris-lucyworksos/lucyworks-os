"use client";

import { useState } from "react";
import { apiPost } from "@/lib/api";

type Change = {
  blockRef: string; procedure: string; area: string; cause: string;
  oldStart: string; oldEnd: string; start: string; end: string; delayMinutes: number;
};
type Scenario = {
  changes: Change[]; startDelayMinutes: number;
  issues: { kind: string; blockRef: string; detail: string }[];
};
type Comparison = {
  readOnly: true; blockCount: number; notes: string[]; baseline: Scenario;
  linked: Scenario | { unavailable: string }; roomOrder: Scenario | { unavailable: string };
};

const clock = (iso: string) => new Date(iso).toLocaleTimeString("en-GB", {
  hour: "2-digit", minute: "2-digit",
});
const period = (start: string, end: string) => {
  const nextDay = new Date(start).toDateString() !== new Date(end).toDateString();
  return clock(start) + "–" + clock(end) + (nextDay ? " (+1 day)" : "");
};

function Result({ title, data }: { title: string; data: Comparison["linked"] }) {
  if ("unavailable" in data) return <p><b>{title}</b> · {data.unavailable}</p>;
  const flags = data.issues.length;
  return <section style={{ background: "white", border: "1px solid #bfd7d6", padding: 12, borderRadius: 8, marginBottom: 9 }}>
    <strong>{title}</strong>
    <div style={{ margin: "4px 0", color: flags ? "#8c4505" : "#12615c" }}>
      {data.startDelayMinutes} min total start delay · {flags} {flags === 1 ? "flag" : "flags"}
    </div>
    {data.changes.map(c => <div key={c.blockRef} style={{ borderTop: "1px solid #dee9ea", paddingTop: 6, marginTop: 6 }}>
      <b>{c.procedure} · {c.blockRef}</b> · {c.area}<br />
      <span style={{ fontVariantNumeric: "tabular-nums" }}>
        {period(c.oldStart, c.oldEnd)} → <b>{period(c.start, c.end)}</b>
      </span>
      {c.delayMinutes > 0 && <div style={{ color: "#12615c" }}>+{c.delayMinutes} min after {c.cause}</div>}
    </div>)}
    {flags > 0 && <details open={flags <= 2}>
      <summary style={{ cursor: "pointer", marginTop: 6 }}>Review flags ({flags})</summary>
      {data.issues.map((issue, i) => <p key={i}>{issue.blockRef} · {issue.detail}</p>)}
    </details>}
  </section>;
}

export function OverrunPreview(props: {
  premisesRef: string; operationalDate: string; blockRef: string; expectedVersion: number;
}) {
  const [minutes, setMinutes] = useState("45");
  const [data, setData] = useState<Comparison | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const valid = Number.isInteger(+minutes) && +minutes >= 1 && +minutes <= 720;
  async function run() {
    setData(null);
    setError("");
    setBusy(true);
    try {
      const response = await apiPost<Comparison>("/api/v11/master-board/simulate", {
        ...props, overrunMinutes: +minutes,
      });
      if (response?.readOnly !== true) throw new Error("No simulation returned. Refresh the board.");
      setData(response);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Simulation unavailable. Refresh the board.");
    } finally {
      setBusy(false);
    }
  }
  return <section aria-label="Overrun simulation" style={{
    background: "#edf8f7", color: "#113b43", fontSize: 14, lineHeight: 1.4, padding: 12, borderRadius: 10, overflowWrap: "anywhere",
  }}>
    <strong>Simulate an overrun · Read only</strong>
    <p>Keep this start time and extend the finish. No bookings will change.</p>
    <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
    <label style={{ width: 110 }}>Extra minutes<input style={{ color: "#113b43" }} type="number" min={1} max={720} value={minutes} disabled={busy}
      onChange={e => { setMinutes(e.target.value); setData(null); setError(""); }} /></label>
    {!valid && <p>Enter 1 to 720 whole minutes.</p>}
    <button type="button" disabled={busy || !valid} onClick={() => void run()}>
      {busy ? "Comparing…" : "Compare impact"}
    </button>
    </div>
    {error && <p role="alert">{error}</p>}
    {data && <div aria-live="polite">
      <p>{data.blockCount} active blocks · {Intl.DateTimeFormat().resolvedOptions().timeZone}. Delays count blocks.
        Check the current rota, capacity and approvals before acting.</p>
      {data.notes.map(note => <p key={note}>{note}</p>)}
      <Result title="Recorded schedule" data={data.baseline} />
      <Result title="Follow recorded dependencies" data={data.linked} />
      <Result title="Also preserve single-room order and turnover" data={data.roomOrder} />
      <button type="button" onClick={() => setData(null)}>Clear comparison</button>
    </div>}
  </section>;
}
