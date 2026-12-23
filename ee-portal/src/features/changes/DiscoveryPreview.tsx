import { TextField } from "@mui/material";
import { useState } from "react";
import type { components } from "../gsa/schema";
import { Difference, Preview } from "./Preview";

type Policy = components["schemas"]["Policy"];
const scope = "GCP · Source refresh every five minutes. Loading and cleanup require separate confirmation.";

export function AdvisoryPreview({item}: {item:components["schemas"]["Item"]}) {
  if (item.source!=="discovery") return <small>Fixed registrations require a new operation and separate cleanup.</small>;
  return <Preview scope={scope}>
    <strong>{item.upstream} · {item.advisory}</strong>
    <Difference before={item.paused ? "Pause recorded" : "No pause recorded"}
      after={item.paused ? "Request explicit resume" : "Pause discovery"} />
    <small>{item.paused ?
      "Resume requires confirmed pause and cleanup, a higher resume_generation and fresh authorization. Removing the pause alone cannot restart access." :
      "Pause would stop automatic access for this advisory. Existing access needs reconciliation and cleanup."}
      {item.operation?.cleanupPending && " Cleanup is still pending."} No build or delivery is triggered.</small>
  </Preview>;
}

function Revision({policy:p}: {policy:Policy}) {
  const [revision,setRevision] = useState("");
  const [lease,setLease] = useState(String(p.leaseSeconds));
  const [renew,setRenew] = useState(String(p.renewBefore));
  const changedLease = lease !== String(p.leaseSeconds);
  const positiveSeconds = /^[1-9]\d*$/;
  const error = !/^[a-zA-Z0-9][\w.-]{0,99}$/.test(revision) || revision===p.revision ?
    "Enter a different revision using letters, numbers, dots, dashes or underscores." :
    !positiveSeconds.test(lease) || (changedLease && Number(lease)>86400) ?
      "Keep the current lease or choose a new duration of up to 86400 seconds." :
    !positiveSeconds.test(renew) || Number(renew)>=Number(lease) ? "The positive renewal window must be shorter than the lease." : "";
  return <>
    <TextField label="New revision" autoComplete="off" value={revision} onChange={e=>setRevision(e.target.value)}/>
    <div className="policy-fields">
      <TextField label="Lease seconds" autoComplete="off" value={lease}
        helperText={Number(p.leaseSeconds)>86400 ? "You can keep this lease. New durations are limited to one day." : undefined}
        onChange={e=>setLease(e.target.value)}/>
      <TextField label="Renewal window seconds" autoComplete="off" value={renew} onChange={e=>setRenew(e.target.value)}/>
    </div>
    <Difference before={<><code>{p.revision}</code>Lease {p.leaseSeconds}s · Renew {p.renewBefore}s early</>}
      after={error || <><code>{revision}</code>Lease {lease}s · Renew {renew}s early</>} />
    <small>All discovery leases under {p.upstream} may need revalidation. The cutoff and fixed registrations stay unchanged.</small>
  </>;
}

export function PolicyPreview({policy}: {policy:Policy}) {
  if (!policy.revision || !policy.leaseSeconds || !policy.renewBefore) return null;
  return <Preview scope={scope}><Revision policy={policy}/></Preview>;
}
