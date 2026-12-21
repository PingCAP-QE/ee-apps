import { useQuery } from "@tanstack/react-query";
import { useMatch } from "react-router-dom";
import { account, sharedAccountKey, sharedDelivery } from "../../delivery/api";
import { api, read } from "../api/client";

export function useAccount() {
  const delivery = !!useMatch("/delivery/*") && sharedDelivery;
  return useQuery({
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
