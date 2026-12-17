import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { defineConfig } from "astro/config";
import sitemap from "@astrojs/sitemap";

const apiExport = new URL("./site/", import.meta.url);
const apiPath = /^v1\/(?:funds\.json|nav\/(?:status\.json|(?:latest|[A-Z]{2}[A-Z0-9]{9}[0-9])\.csv)|fund-data\/(?:latest|[A-Z]{2}[A-Z0-9]{9}[0-9])\.json|portfolios\/(?:index|[0-9]+)\.json)$/;
const publicDir = new URL("./src/fondarkivet/web/public/", import.meta.url);

export default defineConfig({
  site: "https://fondarkivet.se",
  srcDir: "./src/fondarkivet/web",
  publicDir: fileURLToPath(publicDir),
  outDir: "./dist/worker",
  trailingSlash: "always",
  integrations: [sitemap({ filter: (page) => new URL(page).pathname !== "/" })],
  vite: {
    plugins: [{
      name: "fondarkivet-preview",
      apply: "serve",
      configureServer(server) {
        const publicPath = fileURLToPath(publicDir);
        server.watcher.on("change", (path) => {
          if (path.startsWith(publicPath)) server.ws.send({ type: "full-reload", path: "*" });
        });

        server.middlewares.use(async (request, response, next) => {
          const path = request.url?.slice(1).split("?")[0];
          if (!apiPath.test(path) || !["GET", "HEAD"].includes(request.method)) return next();

          try {
            const body = await readFile(new URL(path, apiExport));
            const type = path.endsWith(".csv") ? "text/csv" : "application/json";
            response.setHeader("Content-Type", `${type}; charset=utf-8`);
            response.setHeader("Content-Length", body.length);
            response.end(request.method === "HEAD" ? undefined : body);
          } catch (error) {
            next(error.code === "ENOENT" ? undefined : error);
          }
        });
      },
    }],
  },
});
