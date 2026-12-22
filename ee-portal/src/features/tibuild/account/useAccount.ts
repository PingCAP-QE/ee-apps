import { useQuery } from "@tanstack/react-query";
import { useLocation, useMatch } from "react-router-dom";
import { account, sharedAccountKey, sharedDelivery } from "../../delivery/api";
import { githubEnabled, githubReader } from "../../github/access";
import { isGsaSnapshotPath, readerOptions } from "../../gsa/access";
import { api, read } from "../api/client";

export function useAccount() {
  const github = !!useMatch("/github/*") && githubEnabled;
  const gsa = isGsaSnapshotPath(useLocation().pathname);
  const delivery = !!useMatch("/delivery/*") && sharedDelivery;
  return useQuery(github ? githubReader : gsa ? readerOptions : {
    queryKey: delivery ? sharedAccountKey : ["account"],
    queryFn: async ({ signal }) => {
      if (delivery) return account(signal);
      const profile = read(await api.GET("/api/v2/me", { signal }));
      if (!profile?.email) throw new Error("No profile returned.");
      return profile;
    },
    staleTime: delivery ? 0 : 60_000,
    ...(delivery && { gcTime: 0, retry: false }),
  });
}
