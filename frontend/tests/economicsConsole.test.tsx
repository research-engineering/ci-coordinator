import { webcrypto } from "node:crypto";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { RetainedReport } from "../src/api/ciEconomics/measurementSchema";
import { ReportComparisonPanel } from "../src/features/ciEconomics/ReportComparisonPanel";
import { SourceDiscoveryPanel } from "../src/features/ciEconomics/SourceDiscoveryPanel";
import { useSourceRegistration } from "../src/features/ciEconomics/useSourceRegistration";
import { ciEconomicsAttemptPageFixture } from "./ciEconomicsFixture";
import { EconomicsConsole } from "./consoleSelectionHarness";
import { budgetSignals } from "./economicsBudgetFixture";
import {
  economicsDiscovery,
  economicsMeasurements,
  economicsReport,
  economicsReportPage,
  economicsSource,
  economicsSourceItem,
  economicsSourcePage,
} from "./economicsConsoleFixture";
import { controlPlaneSessionFixture } from "./fixture";

beforeEach(() => {
  vi.stubGlobal("crypto", webcrypto);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
const scope = { installationId: 1, repositoryId: 1, limit: 10 };
const session = controlPlaneSessionFixture({ roles: ["audit", "configure", "read"] });

function mockReads(report = economicsReport()) {
  const requests: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      requests.push(request);
      const path = new URL(request.url).pathname;
      if (path.endsWith("/budget-signals")) return Response.json(budgetSignals([]));
      if (path.endsWith("/measurements")) return Response.json(economicsMeasurements());
      if (path.includes("/sources/") && path.endsWith("/reports"))
        return Response.json(economicsReportPage());
      if (path.endsWith("/budget")) {
        return Response.json({
          schemaVersion: "ci-economics-report-budget/v1",
          ok: true,
          report,
          measurement: report.payload.measurements[1],
          maximumUs: 20,
          thresholdAuthority: "caller_supplied",
          evaluationWindow: "exact_report",
          outcome: "within_budget",
        });
      }
      if (path.includes("/reports/")) return Response.json(report);
      if (path.endsWith("/attempts"))
        return Response.json(ciEconomicsAttemptPageFixture({ items: [] }));
      return Response.json(economicsSourcePage());
    }),
  );
  return requests;
}

test("navigates retained runs, report evidence and explicit budget without provider writes", async () => {
  const requests = mockReads();
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
  await userEvent.click(await screen.findByRole("button", { name: "Inspect run 4201, attempt 2" }));
  expect(await screen.findByText("Provider durations")).toBeVisible();
  expect(await screen.findAllByText("100 ms")).toHaveLength(3);
  await userEvent.click(await screen.findByRole("button", { name: /^Inspect report/ }));
  expect(await screen.findByRole("heading", { name: "backend-tests" })).toBeVisible();
  expect(screen.getByText("20 us")).toBeVisible();
  expect(screen.getByText("Reporter elapsed")).toBeVisible();
  for (const [term, digest] of [
    ["Producer SHA-256", "c".repeat(64)],
    ["Runner class SHA-256", "e".repeat(64)],
  ] as const) {
    const value = screen.getByText(term, { selector: "dt" }).nextElementSibling;
    if (!(value instanceof HTMLElement)) throw new Error(`${term} has no value`);
    await userEvent.click(within(value).getByText(/\.\./));
    expect(within(value).getByText(digest)).toBeVisible();
  }
  await userEvent.click(screen.getByRole("button", { name: "Use as baseline" }));
  expect(screen.getByRole("button", { name: "Compare 1/2" })).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "Maximum (microseconds)" }), "20");
  await userEvent.click(screen.getByRole("button", { name: "Evaluate" }));
  expect(await screen.findByText("within budget")).toBeVisible();
  expect(requests.every((request) => request.method === "GET")).toBe(true);
});
test("run and job identifiers are never grouped as quantities", async () => {
  const report = economicsReport();
  mockReads({ ...report, payload: { ...report.payload, providerJobId: 43_210 } });
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
  expect(await screen.findByText("Run 4201", { exact: true })).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Inspect run 4201, attempt 2" }));
  await userEvent.click(await screen.findByRole("button", { name: /^Inspect report/ }));
  expect(await screen.findByText("Job 43210", { exact: true })).toBeVisible();
});
test("tabs expose only the selected operation and support keyboard navigation", async () => {
  const requests = mockReads();
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
  await screen.findByRole("button", { name: "Inspect run 4201, attempt 2" });
  screen.getByRole("tab", { name: "Registered runs" }).focus();
  await userEvent.keyboard("{ArrowRight}");
  expect(screen.getByRole("tab", { name: "Discover runs" })).toHaveFocus();
  expect(
    screen.queryByRole("button", { name: "Inspect run 4201, attempt 2" }),
  ).not.toBeInTheDocument();
  expect(requests.some((request) => request.method === "POST")).toBe(false);
  await userEvent.keyboard("{End}");
  expect(screen.getByRole("tab", { name: "Signals" })).toHaveFocus();
  expect(await screen.findByText("No retained signals match this view.")).toBeVisible();
  await userEvent.keyboard("{Home}");
  expect(screen.getByRole("tab", { name: "Registered runs" })).toHaveFocus();
});
test.each([
  ["capacity", "Repository collection capacity reached"],
  ["not-found", "Run unavailable for registration"],
  ["malformed-not-found", "Registration response could not be validated"],
  ["invalid-response", "Registration response could not be validated"],
  ["network-failure", "Registration could not be confirmed"],
] as const)(
  "discovery registration remains explicit and scoped after %s",
  async (failure, label) => {
    let registrationCount = 0;
    const requests: Request[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        requests.push(request);
        const path = new URL(request.url).pathname;
        if (request.method === "GET") return Response.json(economicsSourcePage());
        if (path.endsWith("/source-discovery")) {
          const body = await request.clone().json();
          return Response.json({
            ...economicsDiscovery(),
            createdFrom: body.createdFrom,
            createdThrough: body.createdThrough,
          });
        }
        registrationCount += 1;
        if (failure === "network-failure") throw new TypeError("Connection lost");
        if (failure === "not-found")
          return Response.json({ ok: false, error: "not_found" }, { status: 404 });
        if (failure === "malformed-not-found") return Response.json({}, { status: 404 });
        if (failure === "invalid-response") return Response.json({});
        return Response.json(
          {
            schemaVersion: "ci-economics-source-registration/v2",
            source: economicsSource(),
            outcome: "capacity_reached",
          },
          { status: 409 },
        );
      }),
    );
    render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
    await userEvent.click(screen.getByRole("tab", { name: "Discover runs" }));
    expect(registrationCount).toBe(0);
    const from = screen.getByLabelText("Created from (UTC)");
    const through = screen.getByLabelText("Created through (UTC)");
    fireEvent.change(from, { target: { value: "2026-09-08T00:00:00" } });
    fireEvent.change(through, { target: { value: "2026-09-08T12:00:00" } });
    await userEvent.click(screen.getByRole("button", { name: "Search" }));
    await userEvent.click(
      await screen.findByRole("button", { name: "Register run 4201, attempt 2" }),
    );
    expect(await screen.findByText(label)).toBeVisible();
    expect(screen.queryByText("Registered for collection")).not.toBeInTheDocument();
    expect(screen.queryByText("Evidence is not retained")).not.toBeInTheDocument();
    expect(registrationCount).toBe(1);
    const command = requests.find(
      (request) => new URL(request.url).pathname === "/api/v2/economics/sources",
    );
    expect(command?.headers.get("x-csrf-token")).toBe(session.csrfToken);
    expect(await command?.json()).toEqual({
      installationId: 1,
      repositoryId: 1,
      workflowRunId: 4201,
      runAttempt: 2,
    });
  },
);
test.each(["scope", "authority"] as const)(
  "discards a delayed response after %s changes",
  async (change) => {
    let resolve: ((response: Response) => void) | undefined;
    const slow = new Promise<Response>((done) => {
      resolve = done;
    });
    const requests: Request[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        requests.push(request);
        if (requests.length === 1) return slow;
        const repositoryId = change === "scope" ? 2 : 1;
        return Response.json({
          ...economicsSourcePage([economicsSourceItem(economicsSource(9002, repositoryId))]),
          repositoryId,
        });
      }),
    );
    const view = render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
    await waitFor(() => expect(requests).toHaveLength(1));
    view.rerender(
      <EconomicsConsole
        scope={{ ...scope, repositoryId: change === "scope" ? 2 : 1 }}
        authorityRevision={change === "authority" ? 2 : 1}
        session={session}
      />,
    );
    expect(
      await screen.findByRole("button", { name: "Inspect run 9002, attempt 2" }),
    ).toBeVisible();
    await act(async () => {
      resolve?.(Response.json(economicsSourcePage()));
    });
    expect(
      screen.queryByRole("button", { name: "Inspect run 4201, attempt 2" }),
    ).not.toBeInTheDocument();
    expect(requests[0]?.signal.aborted).toBe(true);
  },
);
test("invalid evidence supports a bounded explicit retry", async () => {
  let count = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(++count === 1 ? {} : economicsSourcePage())),
  );
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={undefined} />);
  await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "Inspect run 4201, attempt 2" })).toBeVisible();
  expect(count).toBe(2);
});

test.each([
  ["pending", "Not collected yet"],
  ["leased", "Not collected yet"],
  ["deferred", "Not collected yet"],
  ["captured", "Evidence is not retained"],
  ["terminal_unavailable", "Evidence is not retained"],
] as const)("absent measurements of a %s run are reported as %s", async (status, label) => {
  const next = "2026-09-08T09:05:00.000000Z";
  const collection = {
    pending: { attemptCount: 0, nextAttemptAt: next, completedAt: null },
    leased: { completedAt: null },
    deferred: {
      nextAttemptAt: next,
      lastFailureReason: "provider_not_terminal" as const,
      completedAt: null,
    },
    captured: {},
    terminal_unavailable: { terminalReason: "deadline_exceeded" as const },
  }[status];
  vi.useFakeTimers({ now: Date.parse(next) - 1, toFake: ["Date"] });
  const requests = mockReads();
  const reads = fetch;
  let measured = false;
  vi.stubGlobal("fetch", async (request: Request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/measurements") && !measured) {
      requests.push(request);
      return Response.json({ ok: false, error: "not_found" }, { status: 404 });
    }
    return path.endsWith("/sources")
      ? Response.json(economicsSourcePage([{ ...economicsSourceItem(), status, ...collection }]))
      : reads(request);
  });
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
  await userEvent.click(await screen.findByRole("button", { name: "Inspect run 4201, attempt 2" }));
  const shown = async () => {
    const container = (await screen.findByText(label)).parentElement;
    if (!container) throw new Error("Collection message has no container");
    return container;
  };
  const message = await shown();
  expect(requests.filter((request) => request.url.includes("/measurements"))).toHaveLength(1);
  const uncollected = label === "Not collected yet";
  expect(message).toHaveAttribute("role", uncollected ? "status" : "alert");
  const name = uncollected ? "Check again" : "Retry";
  if (uncollected) {
    const leased =
      "Collection was in progress when the run list was read. Refresh the run list to see its result.";
    expect(message).toHaveTextContent(
      status === "leased"
        ? leased
        : "Next collection attempt is scheduled for 08 Sep 2026, 09:05:00 UTC.",
    );
    // The listed state is not reread here, so a passed attempt is no longer a promise.
    vi.setSystemTime(next);
    await userEvent.click(within(message).getByRole("button", { name }));
    await waitFor(() => expect(message).not.toBeInTheDocument());
    expect(await shown()).toHaveTextContent(
      status === "leased"
        ? leased
        : "A collection attempt was due at 08 Sep 2026, 09:05:00 UTC. Refresh the run list to see its result.",
    );
  }
  measured = true;
  await userEvent.click(within(await shown()).getByRole("button", { name }));
  expect(await screen.findAllByText("100 ms")).toHaveLength(3);
});

test("registered runs continue from the last listed attempt and reset to the first page", async () => {
  const first = Array.from({ length: 20 }, (_, index) =>
    economicsSourceItem(economicsSource(4220 - index)),
  );
  const cursors: (string | null)[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const cursor = new URL(request.url).searchParams.get("afterCursor");
      cursors.push(cursor);
      return Response.json(
        cursor === null
          ? { ...economicsSourcePage(first), nextCursor: "4201.2" }
          : economicsSourcePage([economicsSourceItem(economicsSource(4200))]),
      );
    }),
  );
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
  await screen.findByRole("button", { name: "Inspect run 4201, attempt 2" });
  await userEvent.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByRole("button", { name: "Inspect run 4200, attempt 2" });
  expect(screen.getByText("Page 2")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "First page" }));
  await screen.findByRole("button", { name: "Inspect run 4201, attempt 2" });
  expect(cursors).toEqual([null, "4201.2", null]);
});

test("discovery reads consecutive provider pages and discloses only a truncated population", async () => {
  const window = { createdFrom: "2026-09-08T00:00:00Z", createdThrough: "2026-09-08T12:00:00Z" };
  const bodies: { pageNumber: number }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const body = (await request.json()) as (typeof bodies)[number];
      bodies.push(body);
      const last = body.pageNumber > 1;
      return Response.json({
        ...economicsDiscovery(
          last
            ? [economicsSource(4300)]
            : Array.from({ length: 100 }, (_, index) => economicsSource(4400 + index)),
        ),
        ...window,
        pageNumber: body.pageNumber,
        providerTotal: last ? 102 : 101,
        termination: last ? "truncated" : "next_page",
      });
    }),
  );
  function Discovery() {
    const registration = useSourceRegistration(session);
    return <SourceDiscoveryPanel scope={scope} session={session} registration={registration} />;
  }
  render(<Discovery />);
  fireEvent.change(screen.getByLabelText("Created from (UTC)"), {
    target: { value: "2026-09-08T00:00:00" },
  });
  fireEvent.change(screen.getByLabelText("Created through (UTC)"), {
    target: { value: "2026-09-08T12:00:00" },
  });
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  const next = await screen.findByRole("button", { name: "Next provider page" });
  expect(screen.queryByText("Provider results are incomplete.")).not.toBeInTheDocument();
  await userEvent.click(next);
  expect(await screen.findByText("Provider results are incomplete.")).toBeVisible();
  expect(screen.getByText("Run 4300")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Next provider page" })).not.toBeInTheDocument();
  expect(bodies).toEqual([
    { installationId: 1, repositoryId: 1, ...window, pageNumber: 1 },
    { installationId: 1, repositoryId: 1, ...window, pageNumber: 2 },
  ]);
});

test.each([
  [["audit", "read"], false],
  [["audit", "configure", "read"], true],
] as const)("a discovery by roles %j explains registration access", async (roles, allowed) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method === "GET") return Response.json(economicsSourcePage([]));
      const { createdFrom, createdThrough } = await request.json();
      return Response.json({ ...economicsDiscovery(), createdFrom, createdThrough });
    }),
  );
  render(
    <EconomicsConsole
      scope={scope}
      authorityRevision={1}
      session={controlPlaneSessionFixture({ roles })}
    />,
  );
  await userEvent.click(screen.getByRole("tab", { name: "Discover runs" }));
  for (const [label, value] of [
    ["Created from (UTC)", "2026-09-08T00:00:00"],
    ["Created through (UTC)", "2026-09-08T12:00:00"],
  ] as const)
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  const register = await screen.findByRole("button", { name: "Register run 4201, attempt 2" });
  expect(register.hasAttribute("disabled")).toBe(!allowed);
  expect(screen.queryAllByText("Configuration access required.")).toHaveLength(allowed ? 0 : 1);
});

const discoveryWindow = {
  createdFrom: "2026-09-08T00:00:00Z",
  createdThrough: "2026-09-08T12:00:00Z",
};
async function submitRegistration(respond: () => Promise<Response>) {
  const registrations: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method === "GET") return Response.json(economicsSourcePage([]));
      if (!request.url.endsWith("/source-discovery")) {
        registrations.push(request);
        return respond();
      }
      const { pageNumber } = (await request.json()) as { pageNumber: number };
      const count = pageNumber === 1 ? 100 : 1;
      return Response.json({
        ...economicsDiscovery(
          Array.from({ length: count }, (_, index) =>
            economicsSource(4101 + (pageNumber - 1) * 200 + index),
          ),
        ),
        ...discoveryWindow,
        pageNumber,
        providerTotal: 101,
        termination: pageNumber === 1 ? "next_page" : "exhausted",
      });
    }),
  );
  const panel = (repositoryId: number) => (
    <EconomicsConsole scope={{ ...scope, repositoryId }} authorityRevision={1} session={session} />
  );
  const view = render(panel(1));
  await userEvent.click(screen.getByRole("tab", { name: "Discover runs" }));
  for (const [label, value] of [
    ["Created from (UTC)", "2026-09-08T00:00:00"],
    ["Created through (UTC)", "2026-09-08T12:00:00"],
  ] as const)
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  await userEvent.click(
    await screen.findByRole("button", { name: "Register run 4101, attempt 2" }),
  );
  await waitFor(() => expect(registrations).toHaveLength(1));
  return { registrations, changeRepository: () => view.rerender(panel(2)) };
}
const replacements = [
  ["Next provider page", "Run 4301"],
  ["Search", "Run 4102"],
] as const;

test.each(replacements)("%s keeps a pending registration and its refusal", async (action, run) => {
  const pending = Promise.withResolvers<Response>();
  const { registrations } = await submitRegistration(() => pending.promise);
  await userEvent.click(screen.getByRole("button", { name: action }));
  await screen.findByText(run);
  expect(registrations[0]?.signal.aborted).toBe(false);
  expect(screen.getByText("Registering")).toBeVisible();
  for (const button of screen.getAllByRole("button", { name: /^Register run/ }))
    expect(button).toBeDisabled();
  await act(async () => {
    pending.resolve(
      Response.json(
        {
          schemaVersion: "ci-economics-source-registration/v2",
          source: economicsSource(4101),
          outcome: "capacity_reached",
        },
        { status: 409 },
      ),
    );
  });
  const refusal = await screen.findByText("Repository collection capacity reached");
  expect(refusal.parentElement).toHaveTextContent("Run 4101, attempt 2");
  expect(registrations).toHaveLength(1);
});

test.each(replacements)(
  "%s keeps an unconfirmed registration and its retry",
  async (action, run) => {
    const { registrations } = await submitRegistration(() =>
      Promise.reject(new TypeError("Connection lost")),
    );
    await screen.findByText("Registration could not be confirmed");
    await userEvent.click(screen.getByRole("button", { name: action }));
    await screen.findByText(run);
    expect(screen.getByText("Registration could not be confirmed")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(registrations).toHaveLength(2));
    expect(await registrations[1]?.json()).toEqual(await registrations[0]?.json());
  },
);

test("another economics tab keeps a pending registration and shows its outcome on return", async () => {
  const pending = Promise.withResolvers<Response>();
  const { registrations } = await submitRegistration(() => pending.promise);
  await userEvent.click(screen.getByRole("tab", { name: "Registered runs" }));
  await screen.findByText("No retained runs.");
  expect(registrations[0]?.signal.aborted).toBe(false);
  await act(async () => {
    pending.resolve(
      Response.json(
        {
          schemaVersion: "ci-economics-source-registration/v2",
          source: economicsSource(4101),
          outcome: "registered",
        },
        { status: 201 },
      ),
    );
  });
  await userEvent.click(screen.getByRole("tab", { name: "Discover runs" }));
  const outcome = await screen.findByText("Registered for collection");
  expect(outcome.parentElement).toHaveTextContent("Run 4101, attempt 2");
  expect(registrations).toHaveLength(1);
});

test("a repository change still abandons a pending registration without a message", async () => {
  const pending = Promise.withResolvers<Response>();
  const { registrations, changeRepository } = await submitRegistration(() => pending.promise);
  changeRepository();
  expect(registrations[0]?.signal.aborted).toBe(true);
  await act(async () => pending.reject(new TypeError("Connection lost")));
  expect(screen.queryByText("Registering")).not.toBeInTheDocument();
  expect(screen.queryByText("Registration could not be confirmed")).not.toBeInTheDocument();
});

test("comparison subtracts the selected treatment from the selected baseline", async () => {
  const baseline = economicsReport();
  const original = economicsReport(economicsSource(4202));
  const measurements = original.payload.measurements.map((item) => ({
    ...item,
    value: (item.value ?? 0) / 2,
  }));
  const treatment = { ...original, payload: { ...original.payload, measurements } };
  const reports = [treatment, baseline];
  const byId = (id: string | null) => {
    const report = reports.find((item) => item.reportId === id || item.source.sourceId === id);
    if (!report) throw new Error(`fixture report ${id} missing`);
    return report;
  };
  const compared: URLSearchParams[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const parts = url.pathname.split("/");
      if (url.pathname.endsWith("/report-comparisons")) {
        compared.push(url.searchParams);
        return Response.json(
          comparison(
            byId(url.searchParams.get("baselineReportId")),
            byId(url.searchParams.get("treatmentReportId")),
          ),
        );
      }
      if (url.pathname.endsWith("/measurements"))
        return Response.json(economicsMeasurements(economicsSource(Number(parts.at(-3)))));
      if (parts.at(-1) === "reports")
        return Response.json(economicsReportPage(byId(parts.at(-2) ?? null)));
      if (parts.at(-2) === "reports") return Response.json(byId(parts.at(-1) ?? null));
      return Response.json(
        economicsSourcePage(reports.map((report) => economicsSourceItem(report.source))),
      );
    }),
  );
  render(<EconomicsConsole scope={scope} authorityRevision={1} session={session} />);
  for (const [run, role] of [
    [4201, "Use as baseline"],
    [4202, "Use as treatment"],
  ] as const) {
    await userEvent.click(
      await screen.findByRole("button", { name: `Inspect run ${run}, attempt 2` }),
    );
    await userEvent.click(await screen.findByRole("button", { name: /^Inspect report/ }));
    await userEvent.click(await screen.findByRole("button", { name: role }));
    if (role === "Use as baseline") {
      await userEvent.click(screen.getByRole("tab", { name: "Discover runs" }));
      await userEvent.click(screen.getByRole("tab", { name: "Registered runs" }));
      expect(screen.getByRole("button", { name: "Compare 1/2" })).toBeDisabled();
    } else await userEvent.click(screen.getByRole("button", { name: "Registered runs" }));
  }
  await userEvent.click(screen.getByRole("button", { name: "Compare 2/2" }));
  for (const reduction of [5, 10, 25])
    expect(await screen.findByText(`${reduction} us reduction`)).toBeVisible();
  expect(compared.map((query) => Object.fromEntries(query))).toEqual([
    { baselineReportId: baseline.reportId, treatmentReportId: treatment.reportId },
  ]);
});

test.each([
  [0, 0, false],
  [2, 2, true],
  [0, 2, false],
] as const)(
  "a comparison of exit codes %i and %i warns about two failures: %s",
  async (before, after, warned) => {
    const report = (run: number, commandExitCode: number) => {
      const value = economicsReport(economicsSource(run));
      return { ...value, payload: { ...value.payload, commandExitCode } };
    };
    const [baseline, treatment] = [report(4201, before), report(4202, after)];
    const result = comparison(baseline, treatment);
    vi.stubGlobal("fetch", async () =>
      Response.json(
        before === after ? result : { ...result, mismatches: ["command_outcome"], differences: [] },
      ),
    );
    render(<ReportComparisonPanel baseline={baseline} treatment={treatment} />);
    expect(
      await screen.findAllByText(before === after ? "0 us reduction" : "command outcome"),
    ).toHaveLength(before === after ? 3 : 1);
    for (const [role, code] of [
      ["Baseline", before],
      ["Treatment", after],
    ] as const)
      expect(screen.getByText(role, { selector: "dt" }).nextElementSibling).toHaveTextContent(
        `Exit code ${code}`,
      );
    const alerts = screen.queryAllByRole("alert").map((alert) => alert.textContent);
    expect(alerts).toEqual(
      warned ? ["Both commands failed. Differences between failed runs do not show a saving."] : [],
    );
  },
);

function comparison(baseline: RetainedReport, treatment: RetainedReport) {
  return {
    schemaVersion: "ci-economics-report-comparison/v1",
    ok: true,
    baseline,
    treatment,
    pairDigest: "a".repeat(64),
    mismatches: [],
    coverageStatus: "not_verified",
    causalStatus: "not_established",
    differences: baseline.payload.measurements.map((item, index) => {
      const before = item.value ?? 0;
      const reduction = before - (treatment.payload.measurements[index]?.value ?? 0);
      return {
        counter: item.counter,
        unit: item.unit,
        scope: item.scope,
        reduction,
        relativeReduction: { numerator: reduction, denominator: before },
      };
    }),
  };
}
