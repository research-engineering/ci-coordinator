import { expect, type Locator, type Page, type Route, test } from "@playwright/test";
import { analyticsQuerySchema } from "../../src/api/ciEconomics/analyticsSchema";
import { archiveQuerySchema } from "../../src/api/ciEconomics/archiveReadSchema";
import { activityContinuation, activityRequest } from "../activityFixture";
import { analyticsReport } from "../analyticsFixture";
import { archiveDetailPage, archivePage } from "../archiveFixture";
import {
  configEpoch,
  configStatus,
  configurationSource,
  configValidation,
} from "../configurationFixture";
import { budgetPolicies, budgetSignals } from "../economicsBudgetFixture";
import {
  economicsDiscovery,
  economicsMeasurements,
  economicsReport,
  economicsReportPage,
  economicsSource,
  economicsSourceItem,
  economicsSourcePage,
} from "../economicsConsoleFixture";
import {
  configActivationFixture,
  controlPlaneSessionFixture,
  installationCatalogFixture,
  repositoryFixture,
  repositoryPageFixture,
  workbenchFixture,
  workflowDiscoveryFixture,
} from "../fixture";
import { governanceBaselineApprovalFixture } from "../governanceBaselineFixture";
import { governanceComparisonFixture } from "../governanceComparisonFixture";
import { historyStatus } from "../historyFixture";
import { purposeSnapshot } from "../purposeSettingsFixture";

const SCOPE = { installationId: 1, repositoryId: 1 };
const RESPONSE_DELAY_MS = 150;
/** Outlasts the second after which its container holds the position of a disabled control. */
const SLOW_RESPONSE_MS = 2_000;
const latest = economicsSource(4220);

/** Serves the read models of every exercised view and delays each response visibly. */
async function serve(
  page: Page,
  command: (route: Route, url: URL) => object | undefined,
  commandDelay = RESPONSE_DELAY_MS,
) {
  await page.clock.setFixedTime("2026-09-13T12:00:00Z");
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const isCommand = route.request().method() !== "GET";
    const delay = isCommand ? commandDelay : RESPONSE_DELAY_MS;
    await new Promise((resolve) => setTimeout(resolve, delay));
    const headers = { "cache-control": "no-store" };
    if (isCommand) {
      const reply = command(route, url);
      if (!reply) throw new Error(`Unexpected command ${path}`);
      return route.fulfill({ headers, ...reply });
    }
    const json = read(path, url.searchParams, url);
    if (json === undefined) throw new Error(`Unexpected read ${path}`);
    return route.fulfill({ headers, json });
  });
}
function read(path: string, query: URLSearchParams, url: URL): object | undefined {
  if (path.endsWith("/auth/session"))
    return controlPlaneSessionFixture({
      expiresAt: "2026-09-13T13:00:00Z",
      roles: ["activate", "audit", "configure", "read"],
    });
  if (path.endsWith("/workbench/installations")) return installationCatalogFixture();
  if (path.endsWith("/installations/1/repositories")) {
    const number = Number(query.get("page"));
    return repositoryPageFixture({
      page: number,
      hasNextPage: number === 1,
      totalCount: 200,
      repositories: Array.from({ length: 100 }, (_, index) => {
        const id = (number - 1) * 100 + index + 1;
        const name = `service-${id}`;
        return repositoryFixture({
          name,
          fullName: `example-org/${name}`,
          nodeId: `R_${id}`,
          scope: { installationId: 1, repositoryId: id },
        });
      }),
    });
  }
  if (path.endsWith("/workflow-discovery")) return workflowDiscoveryFixture();
  if (path.endsWith("/governance-comparison")) return governanceComparisonFixture();
  if (path.endsWith("/workbench/repositories/1/1")) return workbenchFixture();
  if (path.endsWith("/config/repositories/1/1/status")) return configStatus();
  if (path.includes("/api/v1/activity/")) {
    const request = activityRequest(url, SCOPE);
    return activityContinuation(request.query, request.cursor);
  }
  if (path.endsWith("/budget-policies")) return budgetPolicies();
  if (path.endsWith("/budget-signals")) return budgetSignals();
  if (path.endsWith("/history")) return historyStatus();
  if (path.endsWith("/analytics/settings"))
    return { outcome: "available", snapshot: purposeSnapshot(), unavailable: null };
  if (path.endsWith("/history/analytics")) {
    const report = analyticsReport(
      analyticsQuerySchema.parse({
        ...SCOPE,
        generation: 1,
        createdFrom: query.get("createdFrom"),
        createdUntil: query.get("createdUntil"),
      }),
    );
    return { outcome: "available", report, unavailable: null };
  }
  if (path.endsWith("/detail")) {
    const detail = archiveDetailPage();
    const own = { attempt: { ...detail.record.header.attempt, ...SCOPE } };
    return {
      ...detail,
      query: { ...detail.query, ...SCOPE, generation: 1 },
      record: { ...detail.record, header: { ...detail.record.header, ...own } },
      detailPayload: { ...detail.detailPayload, ...own },
    };
  }
  if (path.includes("/history/archive/")) {
    const jobs = path.endsWith("/jobs");
    const result = archivePage(
      archiveQuerySchema.parse({
        ...SCOPE,
        generation: 1,
        kind: jobs ? "jobs" : "records",
        createdFrom: query.get("created_from"),
        createdThrough: query.get("created_through"),
        workflowRunId: jobs ? 101 : null,
        runAttempt: jobs ? 1 : null,
      }),
    );
    const records = result.records.map((record) => ({
      ...record,
      header: { ...record.header, attempt: { ...record.header.attempt, ...SCOPE } },
    }));
    return { ...result, records };
  }
  if (path.endsWith("/measurements")) return economicsMeasurements(latest);
  if (path.endsWith("/reports")) return economicsReportPage(economicsReport(latest));
  if (path.includes("/reports/")) return economicsReport(latest);
  if (path.endsWith("/sources")) {
    const cursor = query.get("afterCursor");
    const first = cursor === null ? 4220 : 4200;
    const items = Array.from({ length: 20 }, (_, index) =>
      economicsSourceItem(economicsSource(first - index)),
    );
    return { ...economicsSourcePage(items), nextCursor: cursor === null ? "4201.2" : null };
  }
  return undefined;
}
async function open(page: Page, query = "") {
  const base = process.env["CI_COORDINATOR_PLAYWRIGHT_BASE_URL"];
  if (!base) throw new Error("Browser server unavailable");
  await page.goto(new URL(`/workbench${query}`, base).href);
}
const repository = (view: string) => `?installationId=1&repositoryId=1&limit=10&view=${view}`;

/** Activates a control from the keyboard and states where the keyboard position must end. */
async function press(page: Page, control: Locator, settled: Locator, position: Locator) {
  await control.focus();
  await expect(control).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(settled).toBeVisible();
  await expect(position).toBeFocused();
  await expect(position).toBeInViewport();
}
const button = (page: Page, name: string | RegExp) =>
  page.getByRole("button", { name, exact: true });
const heading = (page: Page, name: string | RegExp) =>
  page.getByRole("heading", { name, exact: true });
const region = (page: Page, name: string) => page.getByRole("region", { name, exact: true });

test("catalog and activity paging land on their results", async ({ page }) => {
  await serve(page, () => undefined);
  await open(page);
  const overview = heading(page, "Overview");
  await press(page, button(page, /^Open/).first(), overview, overview);
  await open(page);
  await press(
    page,
    button(page, "Next repository page"),
    page.getByText("service-101", { exact: true }),
    region(page, "Repository results"),
  );
  await press(
    page,
    button(page, "Refresh repositories"),
    page.getByText("service-101", { exact: true }),
    button(page, "Refresh repositories"),
  );
  await open(page, repository("activity"));
  await press(
    page,
    button(page, "Next activity page"),
    page.getByText("Page 2", { exact: true }),
    region(page, "Activity results"),
  );
});

test("run, report and archive navigation lands on the heading of the shown content", async ({
  page,
}) => {
  await serve(page, () => undefined);
  await open(page, repository("economics"));
  const runs = heading(page, "Registered runs");
  await press(page, button(page, "Next page"), button(page, /Inspect run 4200/), runs);
  await press(page, button(page, "First page"), button(page, /Inspect run 4220/), runs);
  const run = heading(page, "Run 4220");
  await press(page, button(page, /Inspect run 4220/), heading(page, "Provider durations"), run);
  await press(page, button(page, /^Inspect report/), heading(page, "backend-tests"), run);
  await press(page, button(page, "Run evidence"), button(page, /^Inspect report/), run);
  await press(page, button(page, "Registered runs"), button(page, /Inspect run 4220/), runs);

  await page.getByRole("tab", { name: "History", exact: true }).click();
  const archived = heading(page, "Run #101, attempt 1");
  await press(page, button(page, /#101/), button(page, "Manage detail retention"), archived);
  await press(
    page,
    button(page, "Manage detail retention"),
    region(page, "Optional detail retention"),
    heading(page, /^Optional detail retention/),
  );
  await press(page, button(page, "Close"), button(page, "Manage detail retention"), archived);
  await press(
    page,
    button(page, "All retained runs"),
    button(page, /#101/),
    region(page, "Retained runs"),
  );
});

test("analytics drilldown and mapping removal keep a position in the changed content", async ({
  page,
}) => {
  await serve(page, () => undefined);
  await open(page, `${repository("economics")}&economicsTab=analytics`);
  await press(
    page,
    button(page, "Inspect source runs"),
    button(page, /#101/),
    heading(page, "Source runs"),
  );
  await press(
    page,
    button(page, "Back to analytics"),
    heading(page, "Retained runner usage"),
    heading(page, "Usage and performance"),
  );
  await page.getByText("Analytics settings", { exact: true }).click();
  await button(page, "Add mapping").click();
  await press(
    page,
    button(page, "Remove mapping 1"),
    button(page, "Add mapping"),
    page.getByText("Exact workflow and job categories", { exact: true }),
  );
});

test("a saved or refused budget policy keeps the keyboard in the policy panel", async ({
  page,
}) => {
  let outcome = "revision_conflict";
  await serve(page, (route) => {
    const { policyKey, configuration, expectedRevision, operationId } = route
      .request()
      .postDataJSON();
    const committed = outcome === "committed";
    return {
      status: committed ? 200 : 409,
      json: {
        schemaVersion: "ci-economics-budget-mutation/v1",
        operationId,
        outcome,
        policy: committed
          ? {
              schemaVersion: "ci-economics-budget-policy/v1",
              ...SCOPE,
              policyKey,
              revision: expectedRevision + 1,
              configuration,
            }
          : null,
      },
    };
  });
  await open(page, `${repository("economics")}&economicsTab=budgets`);
  const policies = heading(page, "Budget policies");
  await press(page, button(page, "Edit backend-cpu"), button(page, "Save policy"), policies);
  const save = button(page, "Save policy");
  const refusal = page.getByText("The policy changed. Reload before editing again.");
  await press(page, save, refusal, save.locator(".."));
  outcome = "committed";
  await press(page, button(page, "Reload policies"), button(page, "Edit backend-cpu"), policies);
  await button(page, "Edit backend-cpu").click();
  await press(page, button(page, "Save policy"), button(page, "New policy"), policies);
});

test("configuration commands return to the control or the section that owned them", async ({
  page,
}) => {
  let validations = 0;
  await serve(page, (route, url) => {
    if (url.pathname.endsWith("/rollbacks"))
      return { status: 409, json: { ok: false, error: "coverage_reducing", diagnostics: [] } };
    const { source, sourceFormat } = route.request().postDataJSON();
    const validation = configValidation(source, sourceFormat);
    if (url.pathname.endsWith("/validations")) {
      validations += 1;
      return { json: validation };
    }
    return {
      status: 201,
      json: {
        schemaVersion: "ci-config-epoch-registration-result/v1",
        ok: true,
        duplicate: false,
        epochId: validation.epochId,
      },
    };
  });
  await open(page, repository("configuration"));
  await page.getByRole("combobox", { name: "Source format" }).selectOption("json");
  await page.getByRole("textbox", { name: "Source", exact: true }).fill(configurationSource);
  const validate = button(page, "Validate source");
  const validated = page.getByText(/^Source validated for repository/);
  await press(page, validate, validated, validate);
  // Focus waits for the release of a held key, so auto-repeat cannot run the command again.
  await page.keyboard.down("Enter");
  await expect.poll(() => validations).toBe(2);
  await expect(validated).toBeVisible();
  for (let repeat = 0; repeat < 5; repeat += 1) await page.keyboard.down("Enter");
  await expect(validate).toBeEnabled();
  await page.keyboard.up("Enter");
  await expect(validate).toBeFocused();
  expect(validations).toBe(2);
  await button(page, "Review registration").click();
  await press(
    page,
    button(page, "Confirm registration"),
    page.getByText(/^Source registration confirmed/),
    region(page, "Configuration source"),
  );
  await page.getByRole("tab", { name: "Retained epochs", exact: true }).click();
  const epoch = heading(page, "Selected epoch");
  const target = configEpoch().epochId.slice(0, 12);
  await press(page, button(page, `Inspect epoch ${target}`), epoch, epoch);
  await page.getByLabel("Reason", { exact: true }).fill("Restore the reviewed configuration");
  await button(page, "Review rollback").click();
  await press(
    page,
    button(page, "Confirm rollback"),
    page.getByText(/required validation coverage would be reduced/),
    heading(page, "Retained epochs"),
  );
});

test("governance approval, verification and activation keep a position in their section", async ({
  page,
}) => {
  await serve(page, (route, url) => {
    if (url.pathname.endsWith("/github/start"))
      return { status: 409, json: { ok: false, error: "already_reviewed" } };
    if (url.pathname.endsWith("/activations")) return { json: configActivationFixture() };
    const { operationId, reason, expectedActive } = route.request().postDataJSON();
    const { baseline, ...approval } = governanceBaselineApprovalFixture();
    return {
      status: 201,
      json: {
        ...approval,
        requestOperationId: operationId,
        baseline: {
          ...baseline,
          operationId,
          reason,
          supersedes: expectedActive,
          pointer: {
            ...baseline.pointer,
            baselineId: `governance-baseline:${"8".repeat(64)}`,
            version: 2,
          },
        },
      },
    };
  });
  await open(page, repository("governance"));
  await page.getByLabel("Approval reason", { exact: true }).fill("Adopt governance");
  await press(
    page,
    button(page, "Replace baseline"),
    page.getByText("Expected governance state approved"),
    region(page, "Governance baseline").locator(":focus"),
  );

  await open(page, repository("workflows"));
  const proposal = heading(page, "Repository policy proposal");
  await press(page, button(page, "Verify authority"), button(page, "Activate proposal"), proposal);
  await press(
    page,
    button(page, "Activate proposal"),
    page.getByText("Configuration activated", { exact: true }),
    proposal,
  );
});

test("copying an identifier returns to the same control", async ({ context, page }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await serve(page, () => undefined);
  await open(page, `${repository("economics")}&economicsTab=signals`);
  await page.getByText("Evidence identity", { exact: true }).click();
  const copy = button(page, /^Copy identifier/).first();
  await press(page, copy, page.getByText("Copied", { exact: true }), copy);
});

/** Discovers a full provider page and returns a control far below the panel heading. */
async function discoverRuns(page: Page, commandDelay: number, run: number) {
  const source = (id: number, runCreatedAt: string) => ({ ...economicsSource(id), runCreatedAt });
  await serve(
    page,
    (route, url) => {
      const body = route.request().postDataJSON();
      if (url.pathname.endsWith("/source-discovery"))
        return {
          json: {
            ...economicsDiscovery(
              Array.from({ length: 100 }, (_, index) => source(4101 + index, body.createdFrom)),
            ),
            ...body,
          },
        };
      return {
        status: 201,
        json: {
          schemaVersion: "ci-economics-source-registration/v2",
          source: economicsSource(body.workflowRunId),
          outcome: "registered",
        },
      };
    },
    commandDelay,
  );
  await open(page, `${repository("economics")}&economicsTab=discover`);
  await button(page, "Search").click();
  const register = button(page, `Register run ${run}, attempt 2`);
  await register.evaluate((element) => element.scrollIntoView({ block: "center" }));
  await expect(heading(page, "Discover runs")).not.toBeInViewport();
  return register;
}
const scrollTop = (page: Page) => page.evaluate(() => scrollY);
const registered = (page: Page) => page.getByText("Registered for collection", { exact: true });

for (const device of ["keyboard", "pointer"] as const)
  test(`a slow answer to the ${device} keeps the operator at the row of a long list`, async ({
    page,
  }) => {
    const register = await discoverRuns(page, SLOW_RESPONSE_MS, 4180);
    const position = await scrollTop(page);
    if (device === "keyboard") {
      await register.focus();
      await page.keyboard.press("Enter");
    } else await register.click();
    await expect(register).toBeDisabled();
    await expect(register.locator("..")).toBeFocused();
    expect(await scrollTop(page)).toBe(position);
    await expect(registered(page)).toBeVisible();
    await expect(register).toBeFocused();
    expect(await scrollTop(page)).toBe(position);
    await page.keyboard.press("Tab");
    await expect(button(page, "Register run 4181, attempt 2")).toBeFocused();
  });

test("an answer does not scroll an operator back who scrolled on", async ({ page }) => {
  const register = await discoverRuns(page, 700, 4110);
  await register.click();
  await expect(register).toBeDisabled();
  await page.mouse.wheel(0, 2_000);
  await expect(register).not.toBeInViewport();
  const position = await scrollTop(page);
  await expect(registered(page)).toBeVisible();
  await expect(register).toBeFocused();
  expect(await scrollTop(page)).toBe(position);
});

test("a repeated read does not scroll an operator back who scrolled on by key", async ({
  page,
}) => {
  await serve(page, () => undefined);
  const answer = Promise.withResolvers<void>();
  let reads = 0;
  await page.route(
    ({ pathname }) => pathname.endsWith("/history"),
    async (route) => {
      reads += 1;
      if (reads === 2)
        return route.fulfill({ status: 503, json: { ok: false, error: "unavailable" } });
      if (reads === 3) await answer.promise;
      return route.fallback();
    },
  );
  await open(page, `${repository("economics")}&economicsTab=history`);
  await expect(button(page, /#101/)).toBeVisible();
  await button(page, "Refresh evidence").first().click();
  const retry = button(page, "Retry");
  await retry.focus();
  await page.keyboard.press("Enter");
  await expect.poll(() => reads).toBe(3);
  await expect(retry).toBeFocused();
  await page.keyboard.press("PageDown");
  await page.keyboard.press("PageDown");
  const title = heading(page, "Actions history");
  await expect(title).not.toBeInViewport();
  answer.resolve();
  await expect(retry).toBeHidden();
  await expect(title).toBeFocused();
  await expect(title).not.toBeInViewport();
});

test("an action in place gets its control back after a slow answer", async ({ page }) => {
  await serve(
    page,
    (route) => {
      const { source, sourceFormat } = route.request().postDataJSON();
      return { json: configValidation(source, sourceFormat) };
    },
    SLOW_RESPONSE_MS,
  );
  await open(page, repository("configuration"));
  await page.getByRole("combobox", { name: "Source format" }).selectOption("json");
  await page.getByRole("textbox", { name: "Source", exact: true }).fill(configurationSource);
  const validate = button(page, "Validate source");
  await validate.focus();
  const position = await scrollTop(page);
  await page.keyboard.press("Enter");
  await expect(button(page, "Reading source").locator("..")).toBeFocused();
  await expect(page.getByText(/^Source validated for repository/)).toBeVisible();
  await expect(validate).toBeFocused();
  expect(await scrollTop(page)).toBe(position);
});
