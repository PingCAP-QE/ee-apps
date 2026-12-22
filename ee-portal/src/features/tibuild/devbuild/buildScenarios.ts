export const buildScenarios = {
  dev: { path: "/tibuild", label: "Development builds" },
  gsa: { path: "/tibuild/gsa", label: "GSA builds" },
} as const;

export type BuildScenario = keyof typeof buildScenarios;
