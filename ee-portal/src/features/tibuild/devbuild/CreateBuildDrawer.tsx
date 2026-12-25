import CloseRounded from "@mui/icons-material/CloseRounded";
import ExpandMoreRounded from "@mui/icons-material/ExpandMoreRounded";
import { Alert, Autocomplete, Box, Button, Chip, CircularProgress, Collapse, Drawer, IconButton, MenuItem, TextField } from "@mui/material";
import { useMutation } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { useAccount } from "../account/useAccount";
import { APIError } from "../api/client";
import { createBuild, type BuildCapability, type CreateBuildRequest, type DevBuild } from "../api/devbuild";
import { verifyGSABuildSelection, type GSABuildSelection } from "../api/gsa";
import {
  builderOptions, editionPlatforms, editionRepositories, gsaEditions, initialDraft, platformLabels, platformTargets, refKinds, toCreateBuildRequest, validateBuildDraft,
  type BuildDraft, type BuildFormField, type FormErrors, type RefKind,
} from "./createBuildForm";
import { LoadError } from "./BuildUI";
import { buildScenarios, type BuildScenario } from "./buildScenarios";

const advancedFields: readonly BuildFormField[] = ["githubRepo", "version", "pluginGitRef", "builderImg"];

export function CreateBuildDrawer({ scenario, selection, products, optionsError, retryOptions, onClose, onCreated }: {
  scenario: BuildScenario;
  selection?: GSABuildSelection;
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
  const refresh = scenario === "refresh";
  const product = products.find(({ id }) => id === draft.product);
  const account = useAccount();
  const upstreams = editionRepositories(product, draft.edition);
  const editions = selection ? gsaEditions(product, selection.source.upstream) : product?.editions ?? [];
  const mutation = useMutation({
    mutationFn: async (request: CreateBuildRequest) => {
      if (selection) await verifyGSABuildSelection(selection);
      return createBuild(scenario, request, account.data?.email);
    },
    retry: false,
    networkMode: "always",
  });
  const errors = validateBuildDraft(draft, product, selection);
  const builders = builderOptions(product, draft.platform);
  const [defaultRepository, ...repositories] = upstreams;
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
    if (!refresh && (!selection || name !== "githubRepo") && advancedFields.some((field) => field === name)) setAdvanced(true);
    requestAnimationFrame(() => document.getElementById(`create-build-${name}`)?.focus());
  }

  const blocked = mutation.isPending || uncertain || !account.isSuccess || !products.length;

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
    mutation.mutate(toCreateBuildRequest(draft, selection), {
      onSuccess: onCreated,
      onError: (error) => {
        if (error instanceof APIError && error.field && Object.hasOwn(draft, error.field) && error.field !== "kind" &&
            !(refresh && ["version", "pluginGitRef", "builderImg"].includes(error.field))) {
          setRemoteErrors({ [error.field]: error.message });
          focusField(error.field);
        }
      },
    });
  }

  function close() {
    if (!mutation.isPending) onClose();
  }

  const repositoryField = (
    <TextField {...fieldProps("githubRepo")} select label="GitHub repository" value={draft.githubRepo}
      slotProps={{ inputLabel: { shrink: true }, select: { displayEmpty: true } }}
      disabled={!product || mutation.isPending}
      onChange={(event) => update({ githubRepo: event.target.value, gitRef: "", pluginGitRef: "" })}>
      <MenuItem value="">{defaultRepository ? `${defaultRepository} · Default` : "Choose a product first"}</MenuItem>
      {repositories.map((repo) => <MenuItem key={repo} value={repo}>{repo}</MenuItem>)}
    </TextField>
  );

  return (
    <Drawer anchor="right" open onClose={close} slotProps={{
      paper: { role: "dialog", "aria-modal": true, "aria-labelledby": "create-build-heading", className: "create-build-drawer" },
    }}>
      <Box component="form" className="create-build-form" noValidate onSubmit={submit} aria-busy={mutation.isPending}>
        <header className="create-build-heading">
          <h2 id="create-build-heading">New {buildScenarios[scenario].name} build</h2>
          <IconButton aria-label="Close create build" disabled={mutation.isPending} onClick={close}><CloseRounded /></IconButton>
        </header>
        <div className="create-build-fields">
          {account.isError ? (
            <LoadError error={account.error} retry={() => void account.refetch()} />
          ) : optionsError ? (
            <LoadError error={optionsError} retry={retryOptions} />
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
          {selection && (
            <dl className="create-build-source">
              <dt>Advisory</dt><dd>{selection.source.advisoryId}</dd>
              <dt>GSA repository</dt><dd>{selection.source.repository}</dd>
              <dt>Pull request</dt><dd>#{selection.pullNumber}</dd>
            </dl>
          )}
          <Autocomplete
            id="create-build-product"
            options={products}
            value={product ?? null}
            getOptionLabel={(option) => option.label}
            isOptionEqualToValue={(option, value) => option.id === value.id}
            disabled={mutation.isPending}
            onChange={(_, option) => {
              let edition = option?.defaultEdition ?? "";
              let platform = option?.defaultPlatform ?? "";
              if (refresh && option) {
                const platforms = editionPlatforms(option, edition);
                platform = platforms.find((value) => value === "linux" || value === "darwin") ?? platform;
              }
              if (selection && option) {
                const supported = gsaEditions(option, selection.source.upstream);
                if (!supported.includes(edition)) edition = supported[0] ?? "";
                const platforms = editionPlatforms(option, edition);
                if (!platforms.includes(platform)) platform = platforms[0] ?? "";
              }
              update({
                product: option?.id ?? "", edition, platform,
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
              {product ? editions.map((value) => (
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
          {refresh && (
            <>
              {repositoryField}
              <TextField {...fieldProps("gitRef")} label="Branch" required placeholder={refKinds.branch.placeholder}
                value={draft.gitRef} onChange={(event) => update({ gitRef: event.target.value })} />
              <Alert severity="warning">Tekton applies the automatic build rules for this branch and edition. The build uses the latest commit and may overwrite official branch tags.</Alert>
            </>
          )}
          {!selection && !refresh && (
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
          {!refresh && <div>
            <Button className="create-build-advanced" color="inherit" aria-expanded={advanced} aria-controls="create-build-advanced"
              endIcon={<ExpandMoreRounded className={advanced ? "expanded" : undefined} />} onClick={() => setAdvanced(!advanced)}>
              Advanced options
            </Button>
            <Collapse in={advanced} id="create-build-advanced">
              <div className="create-build-advanced-fields">
                {!selection && repositoryField}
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
          </div>}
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
