import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
// @ts-expect-error build-time mjs helper without d.ts
import { compileGuideDocs } from "./scripts/build-guide.mjs";

export default defineConfig({
  plugins: [
    {
      name: "qpanel-static-guide-compiler",
      configResolved() {
        compileGuideDocs();
      },
      buildStart() {
        compileGuideDocs();
      },
    },
    react(),
  ],
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://localhost:8080",
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks: {
          chart: ["klinecharts"],
          vendor: ["react", "react-dom", "@tanstack/react-table"],
        },
      },
    },
  },
});
