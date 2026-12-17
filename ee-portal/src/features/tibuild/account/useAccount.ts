import { useQuery } from "@tanstack/react-query";
import { api, read } from "../api/client";

export function useAccount() {
  return useQuery({
    queryKey: ["account"],
    queryFn: async ({ signal }) => {
      const profile = read(await api.GET("/api/v2/me", { signal }));
      if (!profile?.email) throw new Error("No profile returned.");
      return profile;
    },
    staleTime: 60_000,
  });
}
