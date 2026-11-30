import { defineConfig } from "astro/config";
import sitemap from "@astrojs/sitemap";

export default defineConfig({
  site: "https://fondarkivet.se",
  srcDir: "./src/fondarkivet/web",
  publicDir: "./src/fondarkivet/web/public",
  outDir: "./dist/worker",
  trailingSlash: "always",
  integrations: [sitemap({ filter: (page) => new URL(page).pathname !== "/" })],
});
