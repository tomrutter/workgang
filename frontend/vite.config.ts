import { rmSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Build straight into the Python package so `workgang serve` ships the UI.
const outDir = fileURLToPath(new URL("../src/workgang/static", import.meta.url));

// Deliberate: `emptyOutDir` stays false. With true, every build also deleted the tracked placeholders in that folder
// (`.gitkeep`, `fallback.html`) and git showed them as deleted. Remove only what a build generates instead.
const cleanGenerated = () => ({
  name: "workgang-clean-generated",
  apply: "build" as const,
  buildStart() {
    rmSync(`${outDir}/assets`, { recursive: true, force: true });
    rmSync(`${outDir}/index.html`, { force: true });
  },
});

export default defineConfig({
  plugins: [react(), cleanGenerated()],
  build: { outDir, emptyOutDir: false, chunkSizeWarningLimit: 4000 },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8765",
      "/ws": { target: "ws://127.0.0.1:8765", ws: true },
    },
  },
});
