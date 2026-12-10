import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";
import { resolve } from "node:path";

export default defineConfig({
  plugins: [vue()],
  base: "./",
  build: {
    outDir: resolve(import.meta.dirname, "../src/goldbach_ci/master/static"),
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8780",
      "/ci": "http://127.0.0.1:8780",
      "/healthz": "http://127.0.0.1:8780",
      "/metrics": "http://127.0.0.1:8780",
    },
  },
});
