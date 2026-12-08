import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  base: "/tibuild/",
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/tibuild/web/api/v2": process.env.TIBUILD_API_TARGET ?? "http://127.0.0.1:8080",
    },
  },
});
