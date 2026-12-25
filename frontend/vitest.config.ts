import react from "@vitejs/plugin-react";
import { configDefaults, defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  resolve: {
    tsconfigPaths: true,
  },
  test: {
    environment: "jsdom",
    exclude: [...configDefaults.exclude, "scripts/serve-dist.test.mjs"],
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
  },
});
