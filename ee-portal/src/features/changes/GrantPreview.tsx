import { Alert, TextField, ToggleButton, ToggleButtonGroup } from "@mui/material";
import { useState } from "react";
import type { Schema } from "../github/access";
import { callerName } from "../github/policy";
import { Difference, Preview } from "./Preview";

type Grant = Schema["Grant"];
type Action = "Add" | "Replace" | "Revoke";
const literal = (s:string) => /^[\w.-]{1,100}$/.test(s) && s!=="." && s!=="..";
const label = (s:string) => /^[a-z0-9]([-a-z0-9]*[a-z0-9])?$/.test(s) && s.length<=63;
function workload(value:string) {
  const [ns,sa,...rest] = value.split("/");
  return !rest.length && label(ns) && sa && sa.length<=253 && sa.split(".").every(label);
}
const split = (s:string) => s.split(",").map(v=>v.trim());
const ceiling = (g:Grant) => Object.entries(g.maxPermissions).map(([key,level])=>key+":"+level);
const canonical = (values:string[]) => [...values].sort().join(",");

function GrantSummary({actor,owner,repos,permissions}: {actor:string;owner:string;repos:string[];permissions:string[]}) {
  return <><code>{actor}</code>{repos.map((repo,i)=><code key={i}>{owner}/{repo}</code>)}
    <div>{permissions.join(", ")}</div></>;
}

function Edit({entries,action,prior}: {entries:Grant[];action:Action;prior?:Grant}) {
  const [caller,setCaller] = useState(prior ? callerName(prior) : "");
  const [owner,setOwner] = useState(prior?.owner ?? "");
  const [names,setNames] = useState(prior?.repositories.join(", ") ?? "");
  const [levels,setLevels] = useState(prior ? ceiling(prior).join(", ") : "contents:read");
  const repos = split(names), permissions = split(levels);
  const revoke = action === "Revoke";
  const problem = revoke ? (entries.length < 2 ? "Removing the last grant would empty the policy." : "") :
    !workload(caller) ? "Enter a namespace/service-account caller." :
    !literal(owner) ? "Use an exact owner." :
    !repos.every(literal) || new Set(repos.map(r=>r.toLowerCase())).size !== repos.length ?
      "Use exact repository names without patterns or duplicates." :
    !permissions.every(v=>/^[a-z][a-z0-9_]{0,63}:(read|write)$/.test(v)) ||
    new Set(permissions.map(v=>v.split(":")[0])).size!==permissions.length ?
      "Use distinct permission names with read or write levels." :
    entries.some(g=>callerName(g)===caller && g.owner.toLowerCase()===owner.toLowerCase() &&
      canonical(g.repositories.map(r=>r.toLowerCase()))===canonical(repos.map(r=>r.toLowerCase())) && canonical(ceiling(g))===canonical(permissions)) ?
      "This grant already exists. Change the scope or permissions." : "";
  return <>
    {!revoke && <div className="policy-fields">
      <TextField label="Workload caller" autoComplete="off" value={caller} disabled={!!prior} onChange={e=>setCaller(e.target.value)} />
      <TextField label="Repository owner" autoComplete="off" value={owner} onChange={e=>setOwner(e.target.value)} />
      <TextField label="Repository names" autoComplete="off" value={names} helperText="Comma-separated names"
        onChange={e=>setNames(e.target.value)} />
      <TextField label="Permission ceiling" autoComplete="off" value={levels} helperText="contents:read, issues:write"
        onChange={e=>setLevels(e.target.value)} />
    </div>}
    <Difference before={prior ? <GrantSummary actor={callerName(prior)} owner={prior.owner} repos={prior.repositories}
      permissions={ceiling(prior)} /> : "New grant"} after={problem || (revoke ? "Grant removed" :
        <GrantSummary actor={caller} owner={owner} repos={repos} permissions={permissions}/>)} />
    <small>Only this grant is compared. Other rules may overlap. Existing tokens may remain valid.
      Repository eligibility and permission names are unverified. GSA private forks require separate authorization.</small>
  </>;
}

function Editor({entries}: {entries:Grant[]}) {
  const [action,setAction] = useState<Action>("Add");
  const [index,setIndex] = useState(0);
  return <>
    <div><ToggleButtonGroup exclusive size="small" aria-label="Grant change" value={action}
      onChange={(_,next)=>{if(next)setAction(next);}}>
      {["Add","Replace","Revoke"].map(v=><ToggleButton key={v} value={v}>{v}</ToggleButton>)}
    </ToggleButtonGroup></div>
    {action!=="Add" && <label>Existing grant
      <select value={index} onChange={e=>setIndex(Number(e.target.value))}>
        {entries.map((g,i)=><option value={i} key={i}>Rule {g.rule} · Entry {g.entry} · {callerName(g)} · {g.owner}/{g.repositories.join(", ")}</option>)}
      </select>
    </label>}
    {action!=="Add" && !entries[index] ? <Alert severity="warning">No existing grant available.</Alert> :
      <Edit entries={entries} action={action} prior={action==="Add" ? undefined : entries[index]} key={action+index}/>}
  </>;
}

export function GrantPreview({entries}: {entries:Grant[]}) {
  return <Preview scope="Based on the displayed GCP snapshot. GCP and Tencent Cloud share the policy source with hourly refresh. Tencent loading is unverified.">
    <Editor entries={entries}/>
  </Preview>;
}
