import parseDuration from "parse-duration-ms";
import prettyMilliseconds from "pretty-ms";

const lifetimeInput = /^(?:\d+d\s*)?(?:\d+h\s*)?(?:\d+m\s*)?(?:\d+s)?$/i;

export function formatLifetime(seconds: number) {
  return seconds > 0 ? prettyMilliseconds(seconds * 1000, { verbose: true }) : "0 seconds";
}

export function parseLifetime(value: string) {
  const input = value.trim();
  if (!lifetimeInput.test(input)) return 0;
  return (parseDuration(input) ?? 0) / 1000;
}
