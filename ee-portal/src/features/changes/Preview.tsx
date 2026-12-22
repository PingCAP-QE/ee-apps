import { Alert, Button } from "@mui/material";
import { useState, type ReactNode } from "react";
import "./preview.css";

// Unmount the editor to discard the entire draft. No persistence or API client.
export function Preview({children, scope}: {children:ReactNode; scope:string}) {
  const [open,setOpen] = useState(false);
  return <div className="policy-preview">
    <Button variant="outlined" size="small" aria-expanded={open} onClick={()=>setOpen(!open)}>
      {open ? "Discard preview" : "Preview change"}
    </Button>
    {open && <section aria-label="Local preview">
      <Alert severity="info">
        <strong>Preview only</strong> · Nothing is submitted or saved. A real change would require a separate reviewer.
      </Alert>
      <small>{scope}</small>
      {children}
    </section>}
  </div>;
}

export function Difference({before,after}: {before:ReactNode; after:ReactNode}) {
  return <div className="policy-diff" aria-live="polite">
    <div><strong>Before</strong>{before}</div>
    <div><strong>After · preview</strong>{after}</div>
  </div>;
}
