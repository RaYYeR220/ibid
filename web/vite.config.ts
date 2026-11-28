import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development the API runs separately (see scripts/dev_fixture.py); Vite forwards /api to it.
const api = process.env.IBID_API ?? "http://127.0.0.1:8787";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": { target: api, changeOrigin: true } },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
    assetsInlineLimit: 0,
    // the voice SDK is its own chunk, loaded only when a call starts
    chunkSizeWarningLimit: 700,
  },
});
