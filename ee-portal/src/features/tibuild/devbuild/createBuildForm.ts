import type { BuildCapability, CreateBuildRequest } from "../api/devbuild";
import type { GSABuildSelection } from "../api/gsa";

export const refKinds = {
  branch: { label: "Branch", placeholder: "master" },
  tag: { label: "Tag", placeholder: "v8.5.0" },
  pull: { label: "Pull request", placeholder: "11851" },
  commit: { label: "Commit", placeholder: "40-character commit SHA" },
} as const;

export type RefKind = keyof typeof refKinds;

export const initialDraft = {
  product: "", edition: "", platform: "", kind: "branch" as RefKind, gitRef: "",
  githubRepo: "", version: "", pluginGitRef: "", builderImg: "",
};

export type BuildDraft = typeof initialDraft;
export type BuildFormField = Exclude<keyof BuildDraft, "kind">;
export type FormErrors = Partial<Record<BuildFormField, string>>;

export const platformLabels: Record<string, string> = {
  linux: "Linux · both architectures",
  "linux/amd64": "Linux · amd64",
  "linux/arm64": "Linux · arm64",
  darwin: "macOS · both architectures",
  "darwin/amd64": "macOS · amd64",
  "darwin/arm64": "macOS · arm64",
};

export function editionPlatforms(product: BuildCapability | undefined, edition: string) {
  return product?.editionPlatforms?.[edition] ?? product?.platforms ?? [];
}

export function editionRepositories(product: BuildCapability | undefined, edition: string) {
  return product?.editionRepositories?.[edition] ?? product?.repositories ??
    (product?.defaultRepository ? [product.defaultRepository] : []);
}

export function gsaEditions(product: BuildCapability | undefined, upstream: string) {
  return product?.editions.filter((edition) => editionRepositories(product, edition).some((repository) =>
    repository.toLowerCase() === upstream.toLowerCase())) ?? [];
}

export function platformTargets(platform: string) {
  if (!platform) return [];
  return platform === "linux" || platform === "darwin" ? [`${platform}/amd64`, `${platform}/arm64`] : [platform];
}

export function builderOptions(product: BuildCapability | undefined, platform: string) {
  return product?.builderImages?.filter((option) => option.platforms.includes(platform)) ?? [];
}

function validRefName(value: string) {
  return value !== "@" && !value.startsWith("-") && !value.endsWith(".") &&
    !value.includes("..") && !value.includes("@{") &&
    !/[\s\p{Cc}~^:?*[\\]/u.test(value) &&
    value.split("/").every((part) => part && !part.startsWith(".") && !part.endsWith(".lock"));
}

export function normalizedGitRef(kind: RefKind, input: string) {
  const value = input.trim().replace(new RegExp(`^${kind}/`), "");
  const ref = `${kind}/${value}`;
  if (!value || Array.from(ref).length > 128) return;
  if (kind === "pull") {
    if (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value)) || Number(value) < 1) return;
    return `pull/${Number(value)}`;
  }
  if (kind === "commit") return /^[a-f\d]{40}$/i.test(value) ? ref : undefined;
  return validRefName(value) ? ref : undefined;
}

export function validateBuildDraft(draft: BuildDraft, product?: BuildCapability, selection?: GSABuildSelection): FormErrors {
  const errors: FormErrors = {};
  if (!product) errors.product = "Choose a product.";
  const editions = selection ? gsaEditions(product, selection.source.upstream) : product?.editions;
  if (product && !editions?.includes(draft.edition)) {
    errors.edition = "Choose a supported edition.";
  }
  if (product && !editionPlatforms(product, draft.edition).includes(draft.platform)) {
    errors.platform = "Choose a supported platform.";
  }
  if (!selection && !normalizedGitRef(draft.kind, draft.gitRef)) {
    const guidance = { branch: "branch name", tag: "tag name", pull: "positive pull request number", commit: "40-character commit SHA" };
    errors.gitRef = `Enter a valid ${guidance[draft.kind]}.`;
  }
  if (!selection && draft.githubRepo && !editionRepositories(product, draft.edition).includes(draft.githubRepo)) {
    errors.githubRepo = "Choose a repository supported by this edition.";
  }
  if (Array.from(draft.version.trim()).length > 128 || /\p{Cc}/u.test(draft.version.trim())) {
    errors.version = "Use at most 128 characters with no control characters.";
  }
  const plugin = draft.pluginGitRef.trim();
  if (plugin && (!product?.pluginEditions?.includes(draft.edition) ||
    !(plugin.startsWith("branch/") && normalizedGitRef("branch", plugin) ||
      plugin.startsWith("tag/") && normalizedGitRef("tag", plugin)))) {
    errors.pluginGitRef = "Use branch/<name> or tag/<name> for a supported enterprise edition.";
  }
  if (draft.builderImg && !builderOptions(product, draft.platform).some((option) => option.image === draft.builderImg)) {
    errors.builderImg = "Choose an approved builder image for this platform.";
  }
  return errors;
}

export function toCreateBuildRequest(draft: BuildDraft, selection?: GSABuildSelection): CreateBuildRequest {
  return {
    product: draft.product as CreateBuildRequest["product"],
    edition: draft.edition as CreateBuildRequest["edition"],
    platform: draft.platform as CreateBuildRequest["platform"],
    scenario: selection ? "gsa" : undefined,
    gitRef: selection ? `pull/${selection.pullNumber}` : normalizedGitRef(draft.kind, draft.gitRef)!,
    githubRepo: selection?.source.repository ?? (draft.githubRepo || undefined),
    version: draft.version.trim() || undefined,
    pluginGitRef: draft.pluginGitRef.trim() || undefined,
    builderImg: draft.builderImg || undefined,
  };
}
