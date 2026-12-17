import { useSyncExternalStore } from "react";

const channel = new BroadcastChannel("ee-portal-session");
const listeners = new Set<() => void>();
let expired = false;

export function expireSession(broadcast = false) {
  if (expired) return;
  expired = true;
  if (broadcast) channel.postMessage("logout");
  listeners.forEach(notify => notify());
}

channel.onmessage = event => {
  if (event.data === "logout") expireSession();
};

export function useExpired() {
  return useSyncExternalStore(subscribe, () => expired);
}

function subscribe(notify: () => void) {
  listeners.add(notify);
  return () => { listeners.delete(notify); };
}
