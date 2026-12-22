import { describe, expect, it, vi } from "vitest";
import { matches, snapshot } from "./policy";
import { request } from "./access";

vi.mock("./access", () => ({ request: vi.fn() }));

describe("GitHub repository lookup", () => {
  it.each([
    ["Repo-*","repo-",true], ["repo-?","repo-",false],
    ["a*b*c","abc",true], ["a*b*c","acb",false],
    ["a[^0-9]","az",true], ["a[^0-9]","a2",false],
    ["[a-cx-z]*","y0",true], ["[a-cx-z]*","p",false],
    ["a[!b]","ac",false], ["a[!b]","ab",true],
    ["a\\*","abc",false], ["a.b","axb",false],
  ] as const)("matches %s against %s", (pattern, name, wanted) => {
    expect(matches(pattern,name)).toBe(wanted);
  });

  it("discards pages read from inconsistent snapshots", async () => {
    vi.mocked(request).mockResolvedValueOnce({digest:"v1",entries:[],total:1})
      .mockResolvedValueOnce({digest:"v2",entries:[],total:0});
    await expect(snapshot({signal:new AbortController().signal})).rejects.toMatchObject({status:409});
  });
});
