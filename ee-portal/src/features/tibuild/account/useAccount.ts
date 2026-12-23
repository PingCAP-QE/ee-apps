import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useMatch } from "react-router-dom";
import { account, sharedAccountKey, sharedDelivery } from "../../delivery/api";
import { githubEnabled, githubReader } from "../../github/access";
import { isGsaSnapshotPath, readerOptions } from "../../gsa/access";
import { api, read } from "../api/client";

const tibuildAccountKey = ["account"] as const;
const profileStaleTime = 60_000;
type Profile = { email: string; name?: string };

export function useAccount() {
  const github = !!useMatch("/github/*") && githubEnabled;
  const gsa = isGsaSnapshotPath(useLocation().pathname);
  const delivery = !!useMatch("/delivery/*") && sharedDelivery;
  return useQuery<Profile>(github ? githubReader : gsa ? readerOptions : {
    queryKey: delivery ? sharedAccountKey : tibuildAccountKey,
    queryFn: async ({ signal }) => {
      if (delivery) return account(signal);
      const profile = read(await api.GET("/api/v2/me", { signal }));
      if (!profile?.email) throw new Error("No profile returned.");
      return profile;
    },
    staleTime: delivery ? 0 : profileStaleTime,
    // Recheck the Delivery identity on entry and discard it when leaving Delivery.
    ...(delivery && { gcTime: 0, retry: false }),
  });
}

export function useAccountDisplayName(profile: Profile | undefined) {
  const email = profile?.email;
  const tibuild = useQueryClient().getQueryData<Profile>(tibuildAccountKey);
  // The active module verifies the email before an optional name can be shown.
  const cached = tibuild?.email === email ? tibuild : undefined;
  const name = cached?.name?.trim() || profile?.name?.trim();
  const lookup = useQuery({
    queryKey: ["account-display-name", email],
    enabled: Boolean(email && !name && !cached),
    staleTime: profileStaleTime,
    retry: false,
    queryFn: async ({ signal }): Promise<string | null> => {
      // Keep the bounded display lookup separate from TiBuild's session-expiring client.
      try {
        const response = await fetch("/tibuild/api/v2/me", {
          signal: AbortSignal.any([signal, AbortSignal.timeout(3000)]),
          cache: "no-store", credentials: "same-origin", mode: "same-origin", redirect: "manual",
        });
        if (!response.ok) return null;
        const candidate = await response.json();
        return candidate?.email === email && typeof candidate?.name === "string"
          ? candidate.name.trim() || null : null;
      } catch {
        // Cache an unavailable name briefly so module switches do not retry a failed read.
        return null;
      }
    },
  });
  return { name: name || lookup.data, loading: lookup.isLoading };
}
