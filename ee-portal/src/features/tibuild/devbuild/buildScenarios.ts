export const gsaBuildsEnabled = import.meta.env.VITE_HOLD_GSA_BUILDS !== "true";

export const buildScenarios = {
  dev: { path: "/tibuild", label: "Development builds" },
  gsa: { path: "/tibuild/gsa", label: "GSA builds" },
  hotfix: { path: "/tibuild/hotfix", label: "Hotfix builds" },
} as const;

export type BuildScenario = keyof typeof buildScenarios;
