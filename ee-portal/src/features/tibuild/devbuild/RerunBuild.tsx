import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle } from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { APIError } from "../api/client";
import { rerunBuild, type DevBuild } from "../api/devbuild";
import { buildScenarios, type BuildScenario } from "./buildScenarios";

export function RerunBuild({ scenario, build, email, search }: {
  scenario: BuildScenario;
  build: DevBuild;
  email?: string;
  search: string;
}) {
  const { name, path } = buildScenarios[scenario];
  const [open, setOpen] = useState(false);
  const navigate = useNavigate();
  const client = useQueryClient();
  const mutation = useMutation({
    mutationFn: () => rerunBuild(scenario, build.id, email),
    retry: false,
    networkMode: "always",
  });
  const uncertain = mutation.error && (!(mutation.error instanceof APIError) || mutation.error.status >= 500);

  function submit() {
    mutation.mutate(undefined, {
      onSuccess: ({ id }) => {
        void client.invalidateQueries({ queryKey: ["devbuilds"] });
        navigate({ pathname: `${path}/${id}`, search }, { state: { createdBuildID: id } });
      },
    });
  }

  return (
    <>
      <Button variant="contained" onClick={() => setOpen(true)}>Rerun build</Button>
      <Dialog open={open} onClose={() => !mutation.isPending && setOpen(false)} aria-labelledby="rerun-title">
        <DialogTitle id="rerun-title">Rerun {name} build #{build.id}?</DialogTitle>
        <DialogContent>
          {build.spec.gitHash
            ? <p>This reruns the original commit <code>{build.spec.gitHash}</code> for <code>{build.spec.gitRef}</code>.</p>
            : <p>No commit was recorded. TiBuild will resolve <code>{build.spec.gitRef}</code> again.</p>}
          {scenario === "refresh" && (
            <Alert severity="warning">This may overwrite official branch tags even if the branch has advanced.</Alert>
          )}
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
