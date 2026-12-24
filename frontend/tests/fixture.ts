import { readFileSync } from "node:fs";
import { controlPlaneSessionFixture as deterministicSession } from "../dev/fixtures";
import type { ControlPlaneSession } from "../src/api/controlPlaneIdentity/schema";

export {
  configActivationFixture,
  governanceObservationFixture,
  installationCatalogFixture,
  installationFixture,
  repositoryFixture,
  repositoryPageFixture,
  workbenchFixture,
  workflowDiscoveryFixture,
} from "../dev/fixtures";

export function controlPlaneSessionFixture(
  overrides: Partial<ControlPlaneSession> = {},
): ControlPlaneSession {
  return deterministicSession({
    expiresAt: new Date(Date.now() + 3_600_000).toISOString(),
    ...overrides,
  });
}

/** Vitest drops stylesheet imports; this applies the shipped rules to the current document. */
export function applyStylesheets(...names: readonly string[]): void {
  const style = document.createElement("style");
  style.textContent = names
    .map((name) => readFileSync(`src/styles/${name}.css`, "utf8"))
    .join("\n");
  document.head.append(style);
}
