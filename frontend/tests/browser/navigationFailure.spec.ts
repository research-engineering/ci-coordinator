import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { controlPlaneSessionFixture, installationCatalogFixture } from "../fixture";

const root = fileURLToPath(new URL("../../..", import.meta.url));

test("an expired session during a provider outage ends on a page with a way back", async ({
  page,
}) => {
  const server = spawn(
    "backend/.venv/bin/python",
    ["-B", "scripts/operator_ui_browser_server.py", "--identity-provider-outage"],
    { cwd: root, env: { PYTHONPATH: "backend/src" }, stdio: ["ignore", "pipe", "inherit"] },
  );
  try {
    const [line] = await once(createInterface({ input: server.stdout }), "line");
    const { origin } = JSON.parse(line) as { origin: string };
    const now = Date.now();
    await page.clock.install({ time: now });
    await page
      .context()
      .addCookies([{ name: "ci_coordinator_dev_session", value: "s".repeat(43), url: origin }]);
    let expired = false;
    await page.route("**/api/v1/auth/session", (route) =>
      expired
        ? route.fulfill({ status: 401, json: { ok: false, error: "unauthenticated" } })
        : route.fulfill({
            json: controlPlaneSessionFixture({
              roles: ["read"],
              expiresAt: new Date(now + 60_000).toISOString(),
            }),
          }),
    );
    await page.route("**/api/v1/workbench/installations?*", (route) =>
      route.fulfill({ json: installationCatalogFixture() }),
    );
    await page.goto(`${origin}/workbench`);
    await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();

    expired = true;
    await page.context().clearCookies();
    const outage = page.waitForResponse((response) =>
      response.url().endsWith("/api/v1/auth/keycloak/start"),
    );
    await page.clock.fastForward(60_000);
    expect((await outage).status()).toBe(503);

    await expect(
      page.getByRole("heading", { level: 1, name: "The service is temporarily unavailable" }),
    ).toBeVisible();
    await expect(page.locator("body")).not.toContainText('"ok"');
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
    const back = page.getByRole("link", { name: "Open the console" });
    await page.keyboard.press("Tab");
    await expect(back).toBeFocused();
    await back.click();
    await expect(page).toHaveURL(`${origin}/api/v1/auth/keycloak/start`);
    await expect(back).toBeVisible();
  } finally {
    server.kill("SIGTERM");
    if (server.exitCode === null && server.signalCode === null) await once(server, "exit");
  }
});
