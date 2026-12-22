import { build } from "esbuild";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const pluginRoot = resolve(here, "..");
const outDir = resolve(pluginRoot, "dist");
mkdirSync(outDir, { recursive: true });

const result = await build({
  entryPoints: [resolve(here, "src", "main.ts")],
  bundle: true,
  minify: true,
  format: "esm",
  target: ["es2022"],
  write: false,
});

const js = result.outputFiles[0].text;
const css = readFileSync(resolve(here, "src", "styles.css"), "utf8");
const template = readFileSync(resolve(here, "src", "template.html"), "utf8");

const html = template
  .replace("/*__INLINE_CSS__*/", () => css)
  .replace("/*__INLINE_JS__*/", () => js);

const outFile = resolve(outDir, "panel.html");
writeFileSync(outFile, html, "utf8");
console.log(`Built ${outFile} (${Buffer.byteLength(html, "utf8")} bytes)`);
