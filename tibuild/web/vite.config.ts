import { posix } from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const devBase = posix.join("/", process.env.TIBUILD_WEB_BASE_PATH || "tibuild", "/");

export default defineConfig(({ command }) => ({
  base: command === "build" ? "./" : devBase,
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      [`${devBase}api/v2/`]: {
        target: process.env.TIBUILD_API_TARGET ?? "http://127.0.0.1:8080",
        rewrite: (path) => path.slice(devBase.length - 1),
      },
    },
  },
}));
