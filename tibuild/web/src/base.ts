// The single /web entry and the API are siblings under the deployment prefix.
export const mountPath = new URL(".", window.location.href).pathname.replace(/\/$/, "");
