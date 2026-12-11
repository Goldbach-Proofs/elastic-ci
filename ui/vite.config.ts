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
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "vendor-zrender",
              test: /node_modules[\\/]zrender/,
              priority: 30,
            },
            {
              name: "vendor-echarts",
              test: /node_modules[\\/]echarts/,
              priority: 25,
            },
            {
              name: "vendor-vue",
              test: /node_modules[\\/](?:vue|@vue|@tanstack)/,
              priority: 20,
            },
            {
              name: "vendor-icons",
              test: /node_modules[\\/]lucide-vue-next/,
              priority: 15,
            },
          ],
        },
      },
    },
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
