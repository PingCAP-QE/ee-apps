import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle } from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { APIError } from "../api/client";
import { rerunRefresh, type DevBuild } from "../api/devbuild";
import { buildScenarios } from "./buildScenarios";

export function RerunRefresh({ build, email, search }: { build: DevBuild; email?: string; search: string }) {
  const [open, setOpen] = useState(false);
  const navigate = useNavigate();
  const client = useQueryClient();
  const mutation = useMutation({
    mutationFn: () => rerunRefresh(build.id, email),
    retry: false,
    networkMode: "always",
  });
  const uncertain = mutation.error && (!(mutation.error instanceof APIError) || mutation.error.status >= 500);

  function submit() {
    mutation.mutate(undefined, {
      onSuccess: ({ id }) => {
        void client.invalidateQueries({ queryKey: ["devbuilds"] });
        navigate({ pathname: `${buildScenarios.refresh.path}/${id}`, search }, { state: { createdBuildID: id } });
      },
    });
  }

  return (
    <>
      <Button variant="contained" onClick={() => setOpen(true)}>Rerun build</Button>
      <Dialog open={open} onClose={() => !mutation.isPending && setOpen(false)} aria-labelledby="rerun-title">
        <DialogTitle id="rerun-title">Rerun refresh build #{build.id}?</DialogTitle>
        <DialogContent>
          <p>This reruns the original commit <code>{build.spec.gitHash}</code> for <code>{build.spec.gitRef}</code>.</p>
          <Alert severity="warning">This may overwrite official branch tags even if the branch has advanced.</Alert>
          {mutation.error && (
            <Alert severity="error">{uncertain
              ? "The rerun may have started. Check My builds before trying again."
              : mutation.error.message}</Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button disabled={mutation.isPending} onClick={() => setOpen(false)}>Cancel</Button>
          <Button variant="contained" disabled={mutation.isPending || !!uncertain} onClick={submit}>Confirm rerun</Button>
        </DialogActions>
      </Dialog>
    </>
  );
}
