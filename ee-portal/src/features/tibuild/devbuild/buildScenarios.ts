export const gsaBuildsEnabled = import.meta.env.VITE_HOLD_GSA_BUILDS !== "true";

export const buildScenarios = {
  dev: { name: "development", path: "/tibuild", label: "Development builds" },
  refresh: { name: "refresh", path: "/tibuild/refresh", label: "Refresh Build" },
  gsa: { name: "GSA", path: "/tibuild/gsa", label: "GSA builds" },
  hotfix: { name: "hotfix", path: "/tibuild/hotfix", label: "Hotfix builds" },
} as const;

export type BuildScenario = keyof typeof buildScenarios;
