const units = [
  ["day", 86400],
  ["hour", 3600],
  ["minute", 60],
  ["second", 1],
] as const;

export function formatLifetime(seconds: number) {
  const parts = [];
  for (const [unit, size] of units) {
    const count = Math.floor(seconds / size);
    if (count > 0) {
      parts.push(`${count} ${unit}${count === 1 ? "" : "s"}`);
      seconds %= size;
    }
  }
  return parts.join(" ") || "0 seconds";
}

export function parseLifetime(value: string) {
  const match = /^(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?$/i.exec(value.trim());
  if (!match) return 0;
  return units.reduce((seconds, [, size], i) => seconds + Number(match[i + 1] ?? 0) * size, 0);
}
