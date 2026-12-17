import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  base: "/web/",
  plugins: [react(), {
    name: "portal-root",
    configureServer(server) {
      server.middlewares.use((req, _res, next) => {
        if (req.url === "/web") req.url = "/web/";
        next();
      });
    },
  }],
  server: {
    host: "127.0.0.1",
    port: 5183,
    strictPort: true,
    proxy: {
      "/tibuild/api/v2/": {
        target: process.env.TIBUILD_API_TARGET ?? "http://127.0.0.1:8080",
        rewrite: path => path.slice("/tibuild".length),
      },
    },
  },
});
