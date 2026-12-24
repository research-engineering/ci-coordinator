import { readdir, readFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { normalizePath, type Plugin, type Rolldown } from "vite";

const DEVELOPMENT_DIRECTORIES = ["dev", "tests", "src/api/development"];
const FORBIDDEN_ASSET_TEXT = [
  "__ciDemoControl",
  "CI_COORDINATOR_DEMO_MODE",
  "CI_COORDINATOR_DEMO_SCENARIO",
  "Usage: node dev/cli.mjs",
  "Synthetic session",
  "Synthetic operator",
  "synthetic-service",
  "synthetic-run-",
  "workbenchFixture",
  "controlPlaneSessionFixture",
  "operator proxy target is",
  "http://ci-coordinator.local",
  "Bart Simpson",
  "bart.simpson",
  `keycloak-human:v1:${"a".repeat(64)}`,
];

function isDevelopmentSource(id: string, root: string) {
  const owner = normalizePath(resolve(root));
  return (
    DEVELOPMENT_DIRECTORIES.some((directory) => id.startsWith(`${owner}/${directory}/`)) ||
    /\/node_modules\/(?:@playwright\/|playwright(?:-core)?\/)/.test(id)
  );
}

function assertProductionSources(sources: Iterable<string>, root: string) {
  const files = new Set(Array.from(sources, (id) => normalizePath(id.split("?", 1)[0] ?? id)));
  for (const id of files)
    if (isDevelopmentSource(id, root))
      throw new Error(`Development module entered production graph: ${id}`);
  return files;
}

export function assertProductionModules(moduleIds: Iterable<string>, root: string) {
  const owner = normalizePath(resolve(root));
  const modules = assertProductionSources(moduleIds, root);
  for (const entry of ["index.html", "src/main.tsx"])
    if (!modules.has(`${owner}/${entry}`))
      throw new Error(`Production entry graph is missing ${entry}`);
}

async function* outputFiles(directory: string): AsyncGenerator<string> {
  const entries = await readdir(directory, { withFileTypes: true });
  for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) yield* outputFiles(path);
    else if (entry.isFile()) yield path;
    else throw new Error(`Unexpected production output entry: ${path}`);
  }
}

export async function assertProductionAssets(directory: string) {
  let foundIndex = false;
  let foundJavaScript = false;
  for await (const path of outputFiles(directory)) {
    if (path === join(directory, "index.html")) foundIndex = true;
    if (path.endsWith(".js")) foundJavaScript = true;
    const contents = await readFile(path);
    for (const marker of FORBIDDEN_ASSET_TEXT)
      if (contents.includes(Buffer.from(marker)))
        throw new Error(`Development data entered production asset ${path}: ${marker}`);
  }
  if (!foundIndex || !foundJavaScript)
    throw new Error("Production output must contain index.html and compiled JavaScript");
}

// Assets referenced by URL are copied into the output without a graph module.
function assertProductionBundle(bundle: Rolldown.OutputBundle, root: string) {
  for (const output of Object.values(bundle))
    if (output.type === "asset")
      assertProductionSources(
        output.originalFileNames.map((file) => resolve(root, file)),
        root,
      );
}

// Vite bundles each worker as a separate graph that the page build never sees.
function workerBoundary(): Plugin {
  let root = "";
  return {
    name: "production-demo-exclusion-worker",
    configResolved(config) {
      root = config.root;
    },
    generateBundle(_options, bundle) {
      assertProductionSources(this.getModuleIds(), root);
      assertProductionBundle(bundle, root);
    },
  };
}

// Build-only wrapper: no imports from this module enter the client entry graph.
export function productionBoundary(): Plugin {
  let root = "";
  let outputDirectory = "";
  return {
    name: "production-demo-exclusion",
    apply: "build",
    enforce: "post",
    config: () => ({
      build: {
        // An inlined asset loses its origin; emit development files so it stays visible.
        assetsInlineLimit: (file) =>
          isDevelopmentSource(normalizePath(file), root) ? false : undefined,
      },
      css: {
        postcss: {
          plugins: [
            {
              postcssPlugin: "production-demo-exclusion-styles",
              // Imported stylesheets are merged into one module; their rules keep the origin.
              OnceExit(sheet) {
                sheet.walk((node) => {
                  assertProductionSources([node.source?.input.file ?? ""], root);
                });
              },
            },
          ],
        },
      },
      worker: { plugins: () => [workerBoundary()] },
    }),
    configResolved(config) {
      root = config.root;
      outputDirectory = resolve(root, config.build.outDir);
    },
    generateBundle(_options, bundle) {
      // Resolved native graph catches aliases, re-exports and dynamic imports,
      // including demo imports whose code is later removed by tree shaking.
      assertProductionModules(this.getModuleIds(), root);
      assertProductionBundle(bundle, root);
    },
    writeBundle: {
      order: "post",
      async handler() {
        // Read actual output, including public assets copied outside the graph.
        await assertProductionAssets(outputDirectory);
      },
    },
  };
}
