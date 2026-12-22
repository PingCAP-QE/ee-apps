import CloseRounded from "@mui/icons-material/CloseRounded";
import ExpandMoreRounded from "@mui/icons-material/ExpandMoreRounded";
import { Alert, Autocomplete, Box, Button, Chip, CircularProgress, Collapse, Drawer, IconButton, MenuItem, TextField } from "@mui/material";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { useAccount } from "../account/useAccount";
import { APIError } from "../api/client";
import { createBuild, type BuildCapability, type CreateBuildRequest, type DevBuild } from "../api/devbuild";
import { getGSABuildSources } from "../api/gsa";
import {
  builderOptions, editionPlatforms, editionRepositories, initialDraft, platformLabels, platformTargets, refKinds, toCreateBuildRequest, validateBuildDraft,
  type BuildDraft, type BuildFormField, type FormErrors, type RefKind,
} from "./createBuildForm";
import { LoadError } from "./BuildUI";
import { buildScenarios, type BuildScenario } from "./buildScenarios";

const advancedFields: readonly BuildFormField[] = ["githubRepo", "version", "pluginGitRef", "builderImg"];

export function CreateBuildDrawer({ scenario, products, optionsError, retryOptions, onClose, onCreated }: {
  scenario: BuildScenario;
  optionsError: Error | null;
  retryOptions: () => void;
  products: BuildCapability[];
  onClose: () => void;
  onCreated: (build: DevBuild) => void;
}) {
  const [draft, setDraft] = useState<BuildDraft>(initialDraft);
  const [advanced, setAdvanced] = useState(false);
  const [touched, setTouched] = useState<Partial<Record<BuildFormField, boolean>>>({});
  const [submitted, setSubmitted] = useState(false);
  const [remoteErrors, setRemoteErrors] = useState<FormErrors>({});
  const product = products.find(({ id }) => id === draft.product);
  const account = useAccount();
  const gsa = scenario === "gsa";
  const catalog = useQuery({
    queryKey: ["gsa-build-sources", account.data?.email],
    queryFn: ({ signal }) => getGSABuildSources(signal),
    enabled: gsa && account.isSuccess,
    gcTime: 0,
  });
  const mutation = useMutation({
    mutationFn: (request: CreateBuildRequest) => createBuild(request, account.data?.email),
    retry: false,
    networkMode: "always",
  });
  const allowedUpstreams = editionRepositories(product, draft.edition);
  const sources = (catalog.isError ? [] : catalog.data ?? []).filter(({ upstream }) =>
    allowedUpstreams.some((repo) => repo.toLowerCase() === upstream.toLowerCase()));
  const gsaSource = sources.find(({ repository }) => repository === draft.githubRepo);
  const errors = validateBuildDraft(draft, product, gsa ? sources : undefined);
  const builders = builderOptions(product, draft.platform);
  const [defaultRepository, ...repositories] = editionRepositories(product, draft.edition);
  const selectedRepository = draft.githubRepo || defaultRepository;
  const supportsPlugin = product?.pluginEditions?.includes(draft.edition) ?? false;
  const uncertain = mutation.error != null &&
    (!(mutation.error instanceof APIError) || mutation.error.status >= 500);
  const generalError = mutation.error && Object.keys(remoteErrors).length === 0;
  const inputError = (name: BuildFormField) => remoteErrors[name] ?? (submitted || touched[name] ? errors[name] : undefined);

  function fieldProps(name: BuildFormField, help?: string) {
    const error = inputError(name);
    return {
      id: `create-build-${name}`,
      onBlur: () => setTouched((previous) => ({ ...previous, [name]: true })),
      error: Boolean(error),
      helperText: error ?? help,
      disabled: mutation.isPending,
      size: "small" as const,
      fullWidth: true,
    };
  }

  function update(change: Partial<BuildDraft>) {
    setDraft((previous) => ({ ...previous, ...change }));
    setRemoteErrors((previous) => Object.fromEntries(
      Object.entries(previous).filter(([field]) => !Object.hasOwn(change, field)),
    ));
    if (mutation.isError && !uncertain) mutation.reset();
  }

  function focusField(name: string) {
    if ((!gsa || name !== "githubRepo") && advancedFields.some((field) => field === name)) setAdvanced(true);
    requestAnimationFrame(() => document.getElementById(`create-build-${name}`)?.focus());
  }

  const blocked = mutation.isPending || uncertain || !account.isSuccess || !products.length ||
    (gsa && (!catalog.data || catalog.isError));

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (blocked) return;
    setSubmitted(true);
    const invalid = Object.keys(errors)[0];
    if (invalid) {
      focusField(invalid);
      return;
    }
    setRemoteErrors({});
    mutation.mutate(toCreateBuildRequest(draft, scenario), {
      onSuccess: onCreated,
      onError: (error) => {
        if (error instanceof APIError && error.field && Object.hasOwn(draft, error.field) && error.field !== "kind") {
          setRemoteErrors({ [error.field]: error.message });
          focusField(error.field);
        }
      },
    });
  }

  function close() {
    if (!mutation.isPending) onClose();
  }

  return (
    <Drawer anchor="right" open onClose={close} slotProps={{
      paper: { role: "dialog", "aria-modal": true, "aria-labelledby": "create-build-heading", className: "create-build-drawer" },
    }}>
      <Box component="form" className="create-build-form" noValidate onSubmit={submit} aria-busy={mutation.isPending}>
        <header className="create-build-heading">
          <h2 id="create-build-heading">{gsa ? "New GSA build" : "New development build"}</h2>
          <IconButton aria-label="Close create build" disabled={mutation.isPending} onClick={close}><CloseRounded /></IconButton>
        </header>
        <div className="create-build-fields">
          {account.isError ? (
            <LoadError error={account.error} retry={() => void account.refetch()} />
          ) : optionsError ? (
            <LoadError error={optionsError} retry={retryOptions} />
          ) : gsa && catalog.isError ? (
            <LoadError error={catalog.error} retry={() => void catalog.refetch()} />
          ) : null}
          {generalError && (
            <Alert severity="error" action={(uncertain || mutation.error instanceof APIError && mutation.error.status === 401) && (
              <Button component={Link} to={buildScenarios[scenario].path} target="_blank" rel="noopener noreferrer" color="inherit" size="small">
                {uncertain ? "Check My builds" : "Sign in"}
              </Button>
            )}>
              {uncertain ? "The build may have been created. Check My builds before trying again." :
                mutation.error instanceof APIError && mutation.error.status === 401
                  ? "Your session expired. Sign in again before submitting."
                  : mutation.error?.message}
            </Alert>
          )}
          <Autocomplete
            id="create-build-product"
            options={products}
            value={product ?? null}
            getOptionLabel={(option) => option.label}
            isOptionEqualToValue={(option, value) => option.id === value.id}
            disabled={mutation.isPending}
            onChange={(_, option) => {
              update({
                product: option?.id ?? "", edition: option?.defaultEdition ?? "", platform: option?.defaultPlatform ?? "",
                gitRef: "", githubRepo: "", pluginGitRef: "", builderImg: "",
              });
              setTouched({});
            }}
            renderInput={(params) => <TextField {...params} {...fieldProps("product")} autoFocus label="Product" required />}
          />
          <div className="create-build-selects">
            <TextField {...fieldProps("edition")} disabled={!product || mutation.isPending} select label="Edition" required
              value={draft.edition} onChange={(event) => {
                const edition = event.target.value;
                const platforms = editionPlatforms(product, edition);
                const platform = platforms.includes(draft.platform) ? draft.platform : platforms[0] ?? "";
                const nextRepositories = editionRepositories(product, edition);
                const githubRepo = nextRepositories.slice(1).includes(draft.githubRepo) ? draft.githubRepo : "";
                const nextRepository = githubRepo || nextRepositories[0];
                update({
                  edition, platform, githubRepo, pluginGitRef: "",
                  gitRef: selectedRepository === nextRepository ? draft.gitRef : "",
                  builderImg: platform === draft.platform ? draft.builderImg : "",
                });
              }}>
              {product ? product.editions.map((value) => (
                <MenuItem key={value} value={value}>
                  {product.editionLabels?.[value] ?? value}
                </MenuItem>
              )) : <MenuItem value="" disabled>Choose a product first</MenuItem>}
            </TextField>
            <TextField {...fieldProps("platform")} disabled={!product || mutation.isPending} select label="Platform" required
              value={draft.platform} onChange={(event) => update({ platform: event.target.value, builderImg: "" })}>
              {product ? editionPlatforms(product, draft.edition).map((value) => <MenuItem key={value} value={value}>{platformLabels[value] ?? value}</MenuItem>) : <MenuItem value="" disabled>Choose a product first</MenuItem>}
            </TextField>
          </div>
          {gsa ? (
            <>
              <Autocomplete
                id="create-build-githubRepo"
                options={sources}
                value={gsaSource ?? null}
                getOptionLabel={({ repository }) => repository}
                isOptionEqualToValue={(option, value) => option.repository === value.repository}
                disabled={!product || mutation.isPending || catalog.isError}
                loading={catalog.isPending}
                noOptionsText="No eligible GSA repositories for this edition"
                onChange={(_, source) => update({ githubRepo: source?.repository ?? "", gitRef: "" })}
                renderInput={(params) => <TextField {...params} {...fieldProps("githubRepo",
                  product && catalog.isSuccess && sources.length === 0
                    ? "No eligible GSA repositories for this edition." : undefined)}
                  label="GSA repository" required />}
              />
              <TextField {...fieldProps("gitRef")} select label="Pull request" required
                disabled={!gsaSource || mutation.isPending}
                value={gsaSource?.pullNumbers.includes(Number(draft.gitRef)) ? draft.gitRef : ""}
                onChange={(event) => update({ gitRef: event.target.value })}>
                {gsaSource ? gsaSource.pullNumbers.map((number) => <MenuItem key={number} value={String(number)}>#{number}</MenuItem>)
                  : <MenuItem value="" disabled>Choose a GSA repository first</MenuItem>}
              </TextField>
            </>
          ) : (
            <div className="create-build-ref">
              <TextField select label="Ref type" size="small" value={draft.kind} disabled={mutation.isPending}
                onChange={(event) => update({ kind: event.target.value as RefKind, gitRef: "" })}>
                {Object.entries(refKinds).map(([value, { label }]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
              </TextField>
              <TextField {...fieldProps("gitRef", draft.edition && draft.edition !== product?.defaultEdition
                ? "Choose a Git ref that supports the selected edition."
                : draft.kind === "pull" ? "Pull request number in the selected repository." : undefined)}
                label="Git ref" required placeholder={refKinds[draft.kind].placeholder} value={draft.gitRef}
                onChange={(event) => update({ gitRef: event.target.value })} />
            </div>
          )}
          {draft.platform && (
            <div className="create-build-targets">
              <strong>Build targets</strong>
              <div>{platformTargets(draft.platform).map((target) => <Chip label={target} key={target} size="small" />)}</div>
            </div>
          )}
          <div>
            <Button className="create-build-advanced" color="inherit" aria-expanded={advanced} aria-controls="create-build-advanced"
              endIcon={<ExpandMoreRounded className={advanced ? "expanded" : undefined} />} onClick={() => setAdvanced(!advanced)}>
              Advanced options
            </Button>
            <Collapse in={advanced} id="create-build-advanced">
              <div className="create-build-advanced-fields">
                {!gsa && <TextField {...fieldProps("githubRepo")} select label="GitHub repository" value={draft.githubRepo}
                  slotProps={{ inputLabel: { shrink: true }, select: { displayEmpty: true } }}
                  disabled={!product || mutation.isPending}
                  onChange={(event) => update({ githubRepo: event.target.value, gitRef: "", pluginGitRef: "" })}>
                  <MenuItem value="">{defaultRepository ? `${defaultRepository} · Default` : "Choose a product first"}</MenuItem>
                  {repositories.map((repo) => <MenuItem key={repo} value={repo}>{repo}</MenuItem>)}
                </TextField>}
                <TextField {...fieldProps("version", "Saved with the request. Artifact version comes from Git.")}
                  label="Requested version (optional)" value={draft.version} placeholder="v8.5.0-test.1"
                  onChange={(event) => update({ version: event.target.value })} />
                {supportsPlugin && <TextField {...fieldProps("pluginGitRef", "Use branch/<name> or tag/<name>.")}
                  label="Enterprise plugin Git ref (optional)" value={draft.pluginGitRef} placeholder="branch/master"
                  onChange={(event) => update({ pluginGitRef: event.target.value })} />}
                <TextField {...fieldProps("builderImg")} select label="Builder image" value={draft.builderImg}
                  slotProps={{ inputLabel: { shrink: true }, select: { displayEmpty: true } }}
                  disabled={!product || mutation.isPending} onChange={(event) => update({ builderImg: event.target.value })}>
                  <MenuItem value="">Automatic (product default)</MenuItem>
                  {builders.map(({ image }) => <MenuItem key={image} value={image}>{image}</MenuItem>)}
                </TextField>
              </div>
            </Collapse>
          </div>
        </div>
        <footer className="create-build-actions">
          <Button variant="outlined" disabled={mutation.isPending} onClick={close}>Cancel</Button>
          <Button type="submit" variant="contained" disabled={blocked}
            startIcon={mutation.isPending && <CircularProgress size={16} color="inherit" />}>
            {mutation.isPending ? "Creating…" : "Create build"}
          </Button>
        </footer>
      </Box>
    </Drawer>
  );
}
