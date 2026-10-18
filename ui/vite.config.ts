import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The dev server proxies /api to ui/serve.py (python ui/serve.py --root runs/).
const api = process.env.SWARM_UI_API ?? "http://127.0.0.1:8765";

export default defineConfig({
  plugins: [react()],
  base: "./",
  server: { proxy: { "/api": { target: api, changeOrigin: false } } },
  build: { target: "es2022", chunkSizeWarningLimit: 900 },
  test: { environment: "node", include: ["src/**/*.test.ts"] },
});
