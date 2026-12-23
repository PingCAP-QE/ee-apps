import { Alert, Button, Checkbox, FormControlLabel, LinearProgress, MenuItem, Paper, TextField } from "@mui/material";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { requireOnline, loadTargets, write, type Account, type Target } from "./api";
import { formatLifetime, parseLifetime } from "./lifetime";
import { legacyDraft } from "./prefill";

const keyOf = (item: Target) => JSON.stringify(item);
const lifetimePresets = [1800, 3600, 7200, 14400, 28800, 86400, 259200, 604800];

export function NewRequest({ me }: { me: Account }) {
  const [params] = useSearchParams();
  const artifactTypes = params.getAll("artifact");
  if (artifactTypes.length > 1 || (artifactTypes.length === 1 && artifactTypes[0] !== "file")) {
    return (
      <Alert severity="warning">
        This delivery link uses an unavailable artifact type. <Link to="/delivery/requests">View requests</Link>
      </Alert>
    );
  }
  return <FileRequest me={me} params={params} />;
}

function FileRequest({ me, params }: { me: Account; params: URLSearchParams }) {
  const ref = params.get("buildId");
  const id = Number(ref);
  const draft = legacyDraft(params);
  const validBuild = ref !== null && /^\d+$/.test(ref) && Number.isSafeInteger(id) && id > 0;
  const invalidLink = !draft || params.getAll("buildId").length > 1 || (ref !== null && !validBuild);
  const source = useQuery({
    queryKey: ["delivery", me.email, "artifacts", id],
    enabled: !invalidLink && validBuild,
    queryFn: ({ signal }) => loadTargets(id, signal),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  if (invalidLink)
    return (
      <Alert severity="warning">
        Invalid delivery link. <Link to="/delivery/new">Start a blank request</Link>
      </Alert>
    );
  if (ref === null) return <Form key={params.toString()} me={me} draft={draft} />;
  if (source.isError) {
    if (source.error instanceof APIError && [403, 404].includes(source.error.status)) {
      return <Alert severity="warning">
        This build is unavailable. <Link to="/tibuild">Choose an accessible build</Link>
      </Alert>;
    }
    return <Alert severity="error" action={
      <Button disabled={source.isFetching} onClick={() => void source.refetch()}>Retry</Button>
    }>
      Could not load files from this build.
    </Alert>;
  }
  if (source.isPending) return <LinearProgress aria-label="Loading build files" />;
  if (!source.data.length)
    return (
      <Alert severity="warning">
        No eligible files are available. <Link to="/tibuild">Choose a completed build</Link>
      </Alert>
    );
  return <Form key={ref} me={me} buildId={id} options={source.data} />;
}

function Form({
  me,
  buildId,
  options,
  draft,
}: {
  draft?: { raw: string; note: string };
  me: Account;
  buildId?: number;
  options?: Target[];
}) {
  const navigate = useNavigate();
  const [selection, setSelection] = useState<string[]>([]);
  const [raw, setRaw] = useState(draft?.raw ?? "");
  const [lifetime, setLifetime] = useState(String(me.defaultTTLSeconds));
  const [customLifetime, setCustomLifetime] = useState("");
  const [note, setNote] = useState(draft?.note ?? "");
  const [changed, setChanged] = useState(false);
  const lines = raw
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const files = options
    ? options.filter((item) => selection.includes(keyOf(item)))
    : lines.map((line) => {
        const [repository, tag, filename] = line.split(/\s+/);
        return { repository, tag, filename };
      });
  const invalid =
    files.length > 30 ||
    lines.some((line) => line.split(/\s+/).length !== 3) ||
    new Set(files.map(keyOf)).size !== files.length;
  const custom = lifetime === "custom";
  const lifetimeOptions = [
    ...new Set([...lifetimePresets, me.defaultTTLSeconds, me.maxTTLSeconds, Number(lifetime)]),
  ]
    .filter((seconds) => seconds > 0 && seconds <= me.maxTTLSeconds)
    .sort((a, b) => a - b);
  const ttlSeconds = custom ? parseLifetime(customLifetime) : Number(lifetime);
  const maxLifetime = formatLifetime(me.maxTTLSeconds);
  const validLifetime = Number.isSafeInteger(ttlSeconds) && ttlSeconds > 0 && ttlSeconds <= me.maxTTLSeconds;
  const customHint = ttlSeconds > me.maxTTLSeconds
    ? `Enter a duration of at most ${maxLifetime}.`
    : "Use a positive duration such as 1d, 30m or 1h 30m. Units are d, h, m and s.";
  const submit = useMutation({
    retry: false,
    networkMode: "always",
    mutationFn: async () => {
      requireOnline();
      if (buildId) {
        const fresh = await loadTargets(buildId, AbortSignal.timeout(10000));
        if (files.some((file) => !fresh.some((item) => keyOf(item) === keyOf(file)))) {
          setChanged(true);
          throw new Error("The build changed.");
        }
      }
      const result = await write(
        me.email,
        "",
        { files, note, purpose: "customer-delivery", ttlSeconds },
        crypto.randomUUID(),
      );
      if (!result.id) throw new Error("Missing receipt.");
      return result;
    },
    onSuccess: (receipt) => navigate("/delivery/requests/" + encodeURIComponent(receipt.id), { replace: true }),
  });
  const uncertain =
    submit.isError &&
    (!(submit.error instanceof APIError) || submit.error.status >= 500 || submit.error.status === 409);
  const canSubmit = files.length > 0 && !invalid && validLifetime && !submit.isPending && !uncertain;
  return (
    <Paper
      component="form"
      variant="outlined"
      className="delivery-panel"
      onSubmit={(event) => {
        event.preventDefault();
        if (canSubmit) submit.mutate();
      }}
    >
      <h2>New delivery request</h2>
      {(draft?.raw || draft?.note) && (
        <Alert severity="info">Review the files and note from this link before submitting.</Alert>
      )}
      <div>Customer delivery · Requested by {me.email}</div>
      {options ? (
        <fieldset disabled={submit.isPending}>
          <legend>
            Files from build #{buildId} · {files.length} selected
          </legend>
          {options.map((item) => (
            <FormControlLabel
              key={keyOf(item)}
              control={
                <Checkbox
                  checked={selection.includes(keyOf(item))}
                  onChange={(_, checked) =>
                    setSelection((old) =>
                      checked ? [...old, keyOf(item)] : old.filter((key) => key !== keyOf(item)),
                    )
                  }
                />
              }
              label={
                <div className="delivery-target">
                  <strong>{item.filename}</strong>
                  <code>
                    {item.repository}:{item.tag}
                  </code>
                </div>
              }
            />
          ))}
        </fieldset>
      ) : (
        <TextField
          label="Files"
          multiline
          minRows={4}
          required
          value={raw}
          helperText="One repository, tag and filename per line, separated by spaces. Up to 30 files."
          placeholder="registry.example.com/team/pd master pd.tar.gz"
          onChange={(e) => setRaw(e.target.value)}
        />
      )}
      {invalid && <Alert severity="warning">Provide up to 30 unique files with three fields each.</Alert>}
      <TextField
        id="delivery-lifetime"
        select
        label="Lifetime"
        value={custom || validLifetime ? lifetime : ""}
        helperText={`Maximum ${maxLifetime}`}
        disabled={submit.isPending}
        onChange={(e) => setLifetime(e.target.value)}
      >
        {lifetimeOptions.map((seconds) => (
          <MenuItem key={seconds} value={String(seconds)}>
            {formatLifetime(seconds)}{seconds === me.defaultTTLSeconds ? " (default)" : ""}
          </MenuItem>
        ))}
        <MenuItem value="custom">Custom duration</MenuItem>
      </TextField>
      {custom && (
        <TextField
          label="Custom lifetime"
          required
          value={customLifetime}
          placeholder="1h 30m"
          helperText={customHint}
          error={!!customLifetime.trim() && !validLifetime}
          disabled={submit.isPending}
          onChange={(e) => setCustomLifetime(e.target.value)}
        />
      )}
      <TextField
        label="Note"
        multiline
        minRows={2}
        value={note}
        onChange={(e) => setNote(e.target.value)}
        slotProps={{ htmlInput: { maxLength: 1024 } }}
      />
      {submit.isError && (
        <Alert severity="error">
          {changed
            ? "The selected files changed. Reload the build and confirm your selection again."
            : uncertain
              ? "Submission could not be confirmed. Check My requests before submitting again."
              : submit.error.message}
        </Alert>
      )}
      <div>
        <Button
          type="submit"
          variant="contained"
          disabled={!canSubmit}
        >
          Submit request
        </Button>
        <Button component={Link} to="/delivery/requests">
          My requests
        </Button>
      </div>
    </Paper>
  );
}
