"use client";

import { useState } from "react";
import { apiPost } from "@/lib/api";

type Row = { blockRef: string; version: number; status: string };
type Risk = { area: string; areaRef: string; hour: string; riskPct: number;
  shiftGapPct: number; driver: string | null };
type Forecast = {
  readOnly: true; assumptionBased: true; notes: string[]; recordedChecks: Record<string,number>;
  timezone: string; baseline: {delayMinutes:number; lateBlocks:number; finish:string};
  dayRiskPct: Record<string,number>; meanDelay: number; p90Delay:number;
  medianFinish:string; p90Finish:string; windows:Risk[];
  blocks: { procedure:string; blockRef:string; area:string; startsAt:string; riskPct:number; p90Delay:number }[];
};
const inputs = [
  ["trials","Simulated days",2000,100,10000,1],
  ["variation","Maximum extra duration (%)",40,0,100,1],
  ["recoveryVariation","Maximum recovery overrun (%)",60,0,100,1],
  ["emergencies","Mean emergency arrivals",0.5,0,8,0.1],
  ["emergencyMinutes","Emergency theatre minutes",60,15,360,1],
  ["absencePct","Absence per staff member (%)",2,0,100,0.1],
  ["coverMinutes","Minutes until cover",60,15,480,1],
  ["lateMinutes","Late start threshold (min)",15,1,180,1],
  ["closingHour","Closing hour (1–24)",19,1,24,1],
  ["seed","Repeatable random seed",132,0,2147483647,1],
] as const;
const defaults = Object.fromEntries(inputs.map(([key,,value]) => [key,String(value)]));

export function DayForecast({blocks, premisesRef, operationalDate}: {
  blocks:Row[]; premisesRef:string; operationalDate:string;
}) {
  const [config,setConfig] = useState<Record<string,string>>(defaults);
  const [result,setResult] = useState<Forecast | null>(null);
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [expanded,setExpanded] = useState(false);
  const active = blocks.filter(b=>!["done","cancelled","completed"].includes(b.status));
  const valid = inputs.every(([key,,,min,max,step]) => config[key] !== "" && +config[key]>=min &&
    +config[key]<=max && (step!==1 || Number.isInteger(+config[key])));
  const blocked = !active.length ? "Choose a date with active bookings." :
    active.some(b=>["started","in_progress"].includes(b.status)) ? "Choose a planned day without work in progress." :
    active.length > 500 ? "Forecasts support up to 500 active blocks." :
    active.length * +config.trials > 1200000 ? "Reduce the number of simulated days for this list." :
    !valid ? "Enter values within the ranges shown." : "";
  function change(next:Record<string,string>) {
    setConfig(next); setResult(null); setError(""); setExpanded(false);
  }
  async function run() {
    setBusy(true); setError(""); setResult(null);
    try {
      const data = await apiPost<Forecast>("/api/v11/master-board/forecast", {
        premisesRef, operationalDate, versions:Object.fromEntries(active.map(b=>[b.blockRef,b.version])),
        ...Object.fromEntries(inputs.map(([k])=>[k,+config[k]])),
      });
      if (!data?.readOnly || !data.assumptionBased || !Array.isArray(data.windows)) throw new Error("No forecast returned. Refresh the board.");
      setResult(data);
    } catch(e) { setError(e instanceof Error ? e.message : "Forecast unavailable."); }
    finally { setBusy(false); }
  }
  const fmt = (value:string) => new Date(value).toLocaleString("en-GB", {
    day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit",timeZone:result?.timezone,
  });
  return <details className="dayForecast">
    <style>{styles}</style>
    <summary>Forecast pressure · {operationalDate} · {active.length} blocks</summary>
    <p>Read-only scenarios using adjustable assumptions. These percentages have not been calibrated against hospital outcomes.</p>
    <details><summary>Adjust assumptions</summary>
      <fieldset disabled={busy}>
        {inputs.map(([key,label,,min,max,step])=><label key={key}>{label}
          <input type="number" value={config[key]} min={min} max={max} step={step}
            onChange={e=>change({...config,[key]:e.target.value})} />
          <small>{min}–{max}</small>
        </label>)}
      </fieldset>
      <button type="button" disabled={busy} onClick={()=>change(defaults)}>Reset assumptions</button>
      <p>Durations follow a triangular distribution centred on the booked mode. A 40% setting ranges from 20% shorter to 40% longer. No early starts. Recovery uses its own setting.</p>
      <p>Independent staff absences hold the first assignment until assumed cover arrives. Random emergency arrivals use the next scheduled theatre and turnover only. Emergency staffing, eligibility and recovery are outside this model.</p>
    </details>
    <button type="button" disabled={!!blocked || busy} onClick={()=>void run()}>
      {busy ? "Simulating…" : "Run " + Number(config.trials).toLocaleString("en-GB") + " days"}
    </button>
    {blocked && <p>{blocked}</p>}
    {error && <p role="alert">{error}</p>}
    {result && <div aria-live="polite">
      <p><b>Recorded list without random events</b> · {result.baseline.lateBlocks} late starts · {result.baseline.delayMinutes} min combined delay · finish {fmt(result.baseline.finish)}</p>
      {(result.notes.length>0 || Object.keys(result.recordedChecks).length>0) && <details className="dfWarn">
        <summary>Review data gaps and existing flags before relying on timings</summary>
        {result.notes.map(n=><p key={n}>{n}</p>)}
        {Object.entries(result.recordedChecks).map(([k,v])=><p key={k}>{k.replaceAll("_"," ")} · {v}</p>)}
      </details>}
      <section className="dfStats">
        <div>Any start ≥{config.lateMinutes} min late<b>{result.dayRiskPct.lateStart}%</b></div>
        <div>Finish after {config.closingHour}:00<b>{result.dayRiskPct.lateFinish}%</b></div>
        <div>Shift coverage gap<b>{result.dayRiskPct.shiftGap}%</b></div>
        <div>Protected work slips<b>{result.dayRiskPct.protectedAtRisk}%</b></div>
      </section>
      <p>Median finish <b>{fmt(result.medianFinish)}</b> · 90% finish by <b>{fmt(result.p90Finish)}</b> ({result.timezone})</p>
      <p>Mean combined start delay {result.meanDelay} min · 90th percentile {result.p90Delay} min. This adds delays across work blocks.</p>
      <h3>Pressure by scheduled hour</h3>
      <p>Share of days with at least one late start in the area and hour. Driver shows the most frequent last constraint on delayed work.</p>
      {result.windows.slice(0,expanded ? undefined : 5).map(w=><div className="dfRisk" key={w.areaRef+w.hour}>
        <strong>{w.area} · {w.hour}</strong><b>{w.riskPct}%</b>
        <span style={{width:w.riskPct+"%"}}/>
        <small>{w.driver || "No late starts"} · Shift gap {w.shiftGapPct}%</small>
      </div>)}
      {result.windows.length>5 && <button type="button" onClick={()=>setExpanded(!expanded)}>{expanded?"Show top five":"All hours"}</button>}
      <details><summary>Inspect scheduled blocks</summary>
        {result.blocks.map(b=><p key={b.blockRef}><b>{b.procedure} · {b.blockRef}</b> · {b.area} · {fmt(b.startsAt)} · {b.riskPct}% late · 90th percentile delay {b.p90Delay} min</p>)}
      </details>
      <p>Check named cover, handovers and downstream capacity on the board. The timing model flags conflicts and does not authorise changes.</p>
    </div>}
  </details>;
}

const styles = `
.dayForecast{background:white;border:1px solid #bed5d8;border-radius:12px;padding:15px;color:#173d4a;font-size:14px;margin:12px 0;overflow-wrap:anywhere}
.dayForecast summary{cursor:pointer;font-weight:750}.dayForecast details{margin:12px 0}.dayForecast p{margin:10px 0;line-height:1.5}
.dayForecast fieldset,.dayForecast .dfStats{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,165px),1fr));gap:10px;padding:0;border:0;min-width:0;margin:12px 0}
.dayForecast label{display:flex;flex-direction:column;justify-content:end;font-size:13px;gap:5px}.dayForecast input{background:white;border:1px solid #acc7cd;color:#143941;min-width:0}
.dayForecast button{background:#0b675d;color:white;border-radius:8px;border:0;padding:10px 14px;cursor:pointer;font-weight:bold}.dayForecast button:disabled{opacity:.55}
.dfStats div{padding:12px;background:#e6f5f1;border-radius:8px}.dfStats b{display:block;font-size:24px}
.dfWarn{background:#fff0d2;padding:12px;color:#794503}
.dfRisk{display:grid;grid-template-columns:1fr auto;gap:4px;margin:14px 0}.dfRisk span{grid-column:1/-1;height:6px;background:#0d8279;border-radius:4px}.dfRisk small{grid-column:1/-1}
`;
