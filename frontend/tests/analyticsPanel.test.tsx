import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { type AnalyticsReport, analyticsQuerySchema } from "../src/api/ciEconomics/analyticsSchema";
import { archiveQuerySchema } from "../src/api/ciEconomics/archiveReadSchema";
import { AnalyticsPanel } from "../src/features/ciEconomics/AnalyticsPanel";
import { analyticsReport } from "./analyticsFixture";
import { archiveDetailPage, archivePage } from "./archiveFixture";
import { historyConfiguration, historyDataset, historyStatus } from "./historyFixture";
import { purposeSnapshot } from "./purposeSettingsFixture";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
const scope = { installationId: 1, repositoryId: 1, limit: 10 };

async function refreshAnalytics() {
  const header = screen.getByRole("heading", { name: "Usage and performance" }).parentElement;
  if (!header) throw new Error("Analytics heading has no header");
  await userEvent.click(within(header).getByRole("button", { name: "Refresh evidence" }));
}

test("analytics shows measured units, gaps, forecast refusal and exact selected filters", async () => {
  const urls: URL[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      urls.push(url);
      if (url.pathname.endsWith("/history")) return Response.json(historyStatus());
      if (url.pathname.endsWith("/analytics/settings"))
        return Response.json({
          outcome: "available",
          snapshot: purposeSnapshot(),
          unavailable: null,
        });
      const query = analyticsQuerySchema.parse({
        installationId: 1,
        repositoryId: 1,
        generation: 1,
        createdFrom: url.searchParams.get("createdFrom"),
        createdUntil: url.searchParams.get("createdUntil"),
        workflowId: url.searchParams.has("workflowId")
          ? Number(url.searchParams.get("workflowId"))
          : null,
        jobName: url.searchParams.get("jobName"),
        horizonDays: Number(url.searchParams.get("horizonDays")),
      });
      return Response.json({
        outcome: "available",
        report: analyticsReport(query),
        unavailable: null,
      });
    }),
  );
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  await screen.findByRole("heading", { name: "Retained runner usage" });
  expect(screen.getByText("Measured runner-minutes")).toBeInTheDocument();
  expect(screen.getByText(/Daily measurements are incomplete/)).toBeInTheDocument();
  expect(screen.getByText(/not realized financial savings/)).toBeInTheDocument();
  await userEvent.type(screen.getByRole("spinbutton", { name: "Workflow ID" }), "17");
  await userEvent.type(screen.getByRole("textbox", { name: "Exact job name" }), "Ruff");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Forecast horizon" }), "14");
  await userEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(urls.at(-1)?.searchParams.get("workflowId")).toBe("17"));
  expect(urls.at(-1)?.searchParams.get("jobName")).toBe("Ruff");
  expect(urls.at(-1)?.searchParams.get("horizonDays")).toBe("14");
  await screen.findByRole("heading", { name: "Retained runner usage" });
  const chart = screen.getByRole("figure", { name: "Retained runner usage" });
  await userEvent.click(within(chart).getByText("Data table", { selector: "summary" }));
  expect(within(chart).getAllByText("Not measured").length).toBeGreaterThan(0);
});

test("unconfigured history exposes an explicit configuration action, not a mutation", async () => {
  const onHistory = vi.fn();
  const fetch = vi.fn(async () => Response.json(historyStatus(null)));
  vi.stubGlobal("fetch", fetch);
  render(<AnalyticsPanel scope={scope} onHistory={onHistory} />);
  await userEvent.click(await screen.findByRole("button", { name: "Configure history" }));
  expect(onHistory).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledOnce();
});

test("a failed first status read stops claiming that history is loading", async () => {
  const first = Promise.withResolvers<Response>();
  const fetch = vi.fn(() => first.promise);
  vi.stubGlobal("fetch", fetch);
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  expect(screen.getByText("Loading history status")).toBeVisible();
  await act(async () => first.reject(new TypeError("Failed to fetch")));
  expect(await screen.findByText("Connection failed")).toBeVisible();
  expect(screen.queryByText("Loading history status")).not.toBeInTheDocument();
  fetch.mockImplementation(() => new Promise<Response>(() => {}));
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(screen.getByText("Loading history status")).toBeVisible();
});

test("server refusal is visible without an empty success chart", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) =>
      Response.json(
        new URL(request.url).pathname.endsWith("/history")
          ? historyStatus()
          : {
              outcome: "unavailable",
              report: null,
              unavailable: { reason: "query_budget_exceeded" },
            },
      ),
    ),
  );
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  await screen.findByText(/exceeds the query budget/);
  expect(screen.queryByRole("figure", { name: "Retained runner usage" })).not.toBeInTheDocument();
});

test("a forecast refused for sparse days names the minimum and the days that reach it", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (url.pathname.endsWith("/history")) return Response.json(historyStatus());
      if (url.pathname.endsWith("/analytics/settings"))
        return Response.json({
          outcome: "available",
          snapshot: purposeSnapshot(),
          unavailable: null,
        });
      const query = analyticsQuerySchema.parse({
        installationId: 1,
        repositoryId: 1,
        generation: 1,
        createdFrom: url.searchParams.get("createdFrom"),
        createdUntil: url.searchParams.get("createdUntil"),
      });
      const report = analyticsReport(query);
      report.forecast.reason = "insufficient_daily_samples";
      report.forecast.usableDays = report.buckets.length - 1;
      return Response.json({ outcome: "available", report, unavailable: null });
    }),
  );
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  const forecast = await screen.findByRole("region", { name: "Usage forecast" });
  expect(forecast).toHaveTextContent(
    /needs at least 3 measured jobs on every day; (\d+) of (\d+) days have them/,
  );
  expect(forecast).not.toHaveTextContent(/measurements are incomplete/);
});

test.each(["snapshot_changed", "network-failure"])(
  "header refresh retries the report after %s without changing filters",
  async (failure) => {
    const queries: URL[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        const url = new URL(request.url);
        if (url.pathname.endsWith("/history")) return Response.json(historyStatus());
        if (url.pathname.endsWith("/analytics/settings"))
          return Response.json({
            outcome: "available",
            snapshot: purposeSnapshot(),
            unavailable: null,
          });
        queries.push(url);
        if (queries.length === 2) {
          if (failure === "network-failure") throw new TypeError("Failed to fetch");
          return Response.json({
            outcome: "unavailable",
            report: null,
            unavailable: { reason: failure },
          });
        }
        const query = analyticsQuerySchema.parse({
          installationId: scope.installationId,
          repositoryId: scope.repositoryId,
          generation: 1,
          createdFrom: url.searchParams.get("createdFrom"),
          createdUntil: url.searchParams.get("createdUntil"),
          workflowId: url.searchParams.has("workflowId")
            ? Number(url.searchParams.get("workflowId"))
            : null,
          jobName: url.searchParams.get("jobName"),
          horizonDays: Number(url.searchParams.get("horizonDays")),
        });
        return Response.json({
          outcome: "available",
          report: analyticsReport(query),
          unavailable: null,
        });
      }),
    );
    render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
    await screen.findByRole("heading", { name: "Retained runner usage" });
    await userEvent.type(screen.getByRole("textbox", { name: "Exact job name" }), "Ruff");
    await userEvent.click(screen.getByRole("button", { name: /^Apply$/ }));
    await screen.findByText(
      failure === "snapshot_changed" ? /archive changed during this read/ : /Connection failed/,
    );
    expect(queries).toHaveLength(2);
    await refreshAnalytics();
    await screen.findByRole("heading", { name: "Retained runner usage" });
    expect(queries).toHaveLength(3);
    expect(queries[2]?.search).toBe(queries[1]?.search);
    expect(screen.getByRole("textbox", { name: "Exact job name" })).toHaveValue("Ruff");
  },
);

test("a refreshed generation rejects pending reports from the previous dataset", async () => {
  let generation = 1;
  const pending: { request: Request; response: Response; resolve: (value: Response) => void }[] =
    [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (url.pathname.endsWith("/history"))
        return Response.json(historyStatus({ ...historyDataset(), generation }));
      if (url.pathname.endsWith("/analytics/settings"))
        return Response.json({
          outcome: "available",
          snapshot: {
            ...purposeSnapshot(),
            generation: Number(url.searchParams.get("generation")),
          },
          unavailable: null,
        });
      const query = analyticsQuerySchema.parse({
        installationId: 1,
        repositoryId: 1,
        generation: Number(url.searchParams.get("generation")),
        createdFrom: url.searchParams.get("createdFrom"),
        createdUntil: url.searchParams.get("createdUntil"),
        horizonDays: Number(url.searchParams.get("horizonDays")),
      });
      const report = analyticsReport(query);
      if (query.generation === 2 && report.buckets[0]) report.buckets[0].selected.failures = 1;
      const response = Response.json({ outcome: "available", report, unavailable: null });
      if (query.generation === 2) return response;
      const deferred = Promise.withResolvers<Response>();
      pending.push({ request, response, resolve: deferred.resolve });
      return deferred.promise;
    }),
  );
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  await waitFor(() => expect(pending).toHaveLength(1));
  generation = 2;
  await refreshAnalytics();
  await screen.findByRole("heading", { name: "Retained runner usage" });
  expect(screen.getByText("Failed jobs", { selector: "dt" }).parentElement).toHaveTextContent(
    /Failed jobs\s*1/,
  );
  await act(async () => {
    for (const old of pending) {
      expect(old.request.signal.aborted).toBe(true);
      old.resolve(old.response);
    }
  });
  expect(screen.getByText("Failed jobs", { selector: "dt" }).parentElement).toHaveTextContent(
    /Failed jobs\s*1/,
  );
});

function serveReport(change: (report: AnalyticsReport) => void = () => {}) {
  const archiveReads: URL[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (url.pathname.endsWith("/history")) return Response.json(historyStatus());
      if (url.pathname.endsWith("/analytics/settings"))
        return Response.json({
          outcome: "available",
          snapshot: purposeSnapshot(),
          unavailable: null,
        });
      if (url.pathname.includes("/history/archive/")) {
        archiveReads.push(url);
        const query = archiveQuerySchema.parse({
          installationId: 1,
          repositoryId: 1,
          generation: 1,
          kind: "records",
          createdFrom: url.searchParams.get("created_from"),
          createdThrough: url.searchParams.get("created_through"),
        });
        return Response.json({ ...archivePage(query), records: [] });
      }
      const report = analyticsReport(
        analyticsQuerySchema.parse({
          installationId: 1,
          repositoryId: 1,
          generation: 1,
          createdFrom: url.searchParams.get("createdFrom"),
          createdUntil: url.searchParams.get("createdUntil"),
          workflowId: Number(url.searchParams.get("workflowId")) || null,
          jobName: url.searchParams.get("jobName"),
          purpose: url.searchParams.get("purpose"),
        }),
      );
      change(report);
      return Response.json({ outcome: "available", report, unavailable: null });
    }),
  );
  return archiveReads;
}

test("a slowdown event opens the source runs of its own UTC day", async () => {
  let day = "";
  const archiveReads = serveReport((report) => {
    day = report.buckets[1]?.day.slice(0, 10) ?? "";
    report.degradation = {
      ...report.degradation,
      status: "observed_slowdown",
      reason: "observed_duration_only",
      events: [
        {
          key: "e".repeat(64),
          day: `${day}T00:00:00Z`,
          state: "observed_slowdown",
          meanDurationMs: 90_000,
        },
      ],
    };
  });
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  const signal = await screen.findByRole("region", { name: "Job duration signal" });
  expect(within(signal).getByRole("listitem")).toHaveTextContent(
    `${day}: observed slowdown (90 s)`,
  );
  await userEvent.click(
    within(signal).getByRole("button", { name: `Inspect source runs for ${day}` }),
  );
  await screen.findByText("No retained runs match this selection.");
  expect(Object.fromEntries(archiveReads[0]?.searchParams ?? [])).toMatchObject({
    created_from: `${day}T00:00:00Z`,
    created_through: `${day}T23:59:59.999999Z`,
  });
});

test.each([
  ["Exact job name", "Ruff", true],
  ["Job category", "unknown", true],
  ["Workflow ID", "17", false],
] as const)(
  "run and attempt totals under a %s filter say what they count",
  async (label, value, unfiltered) => {
    serveReport((report) => {
      const { workflowId, jobName, purpose } = report.query;
      const bucket = report.buckets[0];
      if (bucket && (workflowId ?? jobName ?? purpose) !== null) bucket.selected.failures = 1;
    });
    render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
    expect(await screen.findByText("Runs", { selector: "dt" })).toBeVisible();
    expect(screen.getByText("Attempts", { selector: "dt" })).toBeVisible();
    const filter = screen.getByLabelText(label);
    if (filter instanceof HTMLSelectElement) await userEvent.selectOptions(filter, value);
    else await userEvent.type(filter, value);
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() =>
      expect(screen.getByText("Failed jobs", { selector: "dt" }).parentElement).toHaveTextContent(
        /Failed jobs\s*1/,
      ),
    );
    for (const total of ["Runs", "Attempts"])
      expect(
        screen.getByText(unfiltered ? `${total} before job filters` : total, { selector: "dt" }),
      ).toBeVisible();
  },
);

test.each([
  [null, "Ruff", "Select an exact workflow and job to inspect duration changes."],
  ["17", null, "Select an exact workflow and job to inspect duration changes."],
  ["17", "Ruff", "incompatible cohort"],
] as const)(
  "duration changes for workflow %s and job %s say what is missing",
  async (workflow, job, explanation) => {
    serveReport();
    render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
    const workflowInput = await screen.findByRole("spinbutton", { name: "Workflow ID" });
    if (workflow) await userEvent.type(workflowInput, workflow);
    if (job) await userEvent.type(screen.getByRole("textbox", { name: "Exact job name" }), job);
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    const signal = await screen.findByRole("region", { name: "Job duration signal" });
    expect(within(signal).getByText(explanation)).toBeVisible();
  },
);

async function openJobSignal() {
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  await userEvent.type(await screen.findByRole("spinbutton", { name: "Workflow ID" }), "17");
  await userEvent.type(screen.getByRole("textbox", { name: "Exact job name" }), "Ruff");
  await userEvent.click(screen.getByRole("button", { name: "Apply" }));
  await screen.findByText("Runs before job filters", { selector: "dt" });
  return screen.getByRole("region", { name: "Job duration signal" });
}

test.each([8, 9])(
  "a duration signal discloses its baseline, its cohort and %i transitions",
  async (count) => {
    serveReport((report) => {
      report.cohort = {
        ...report.cohort,
        knownWorkflowVersions: 3,
        unknownWorkflowAttempts: 1,
        eventCount: 2,
        observedDefinitionChanges: true,
      };
      report.degradation = {
        ...report.degradation,
        status: "recovered",
        reason: "observed_duration_only",
        baselineUntil: "2026-09-08T00:00:00Z",
        baselineMeanMs: 61_500,
        baselineSamples: 1_021,
        events: Array.from({ length: count }, (_, index) => ({
          key: index.toString(16).repeat(64),
          day: `2026-09-${10 + index}T00:00:00Z`,
          state: index % 2 === 0 ? "observed_slowdown" : "recovered",
          meanDurationMs: 90_000,
        })),
      };
    });
    const signal = await openJobSignal();
    expect(
      within(signal).getByText("Baseline mean: 61.5 s from 1,021 samples before 2026-09-08 (UTC)."),
    ).toBeVisible();
    expect(
      within(signal).getByText(
        "Compared attempts: 3 known workflow versions, 2 trigger events; workflow version unknown for 1 attempt. This mix changed within the period, so durations may not be comparable.",
      ),
    ).toBeVisible();
    const days = within(signal)
      .getAllByRole("listitem")
      .map((item) => item.textContent.slice(0, 10));
    expect(days).toHaveLength(8);
    expect(days.at(-1)).toBe(`2026-09-${9 + count}`);
    expect(within(signal).queryAllByText("Latest 8 of 9 transitions.")).toHaveLength(count - 8);
  },
);

test.each(["clear", "pending", "observed_slowdown", "recovered"] as const)(
  "a %s duration signal is explained by its own state",
  async (status) => {
    serveReport((report) => {
      report.degradation = { ...report.degradation, status, reason: "observed_duration_only" };
    });
    const signal = await openJobSignal();
    const changed = "Observed duration change only. Its cause is unclassified.";
    const unchanged = "No slowdown lasted 3 consecutive days after the baseline.";
    expect(within(signal).getByText(status.replaceAll("_", " "))).toBeVisible();
    expect(within(signal).getByText(status === "clear" ? unchanged : changed)).toBeVisible();
    expect(within(signal).queryByText(status === "clear" ? changed : unchanged)).toBeNull();
  },
);

test("a duration signal without a baseline or recorded changes claims neither", async () => {
  serveReport((report) => {
    report.cohort = { ...report.cohort, knownWorkflowVersions: 1, unknownWorkflowAttempts: 0 };
  });
  const signal = await openJobSignal();
  expect(
    within(signal).getByText("Compared attempts: 1 known workflow version, 1 trigger event."),
  ).toBeVisible();
  expect(signal).not.toHaveTextContent(/Baseline mean|transitions/);
});

test("incomplete, unavailable and conflicting attempts are disclosed beside the totals", async () => {
  serveReport((report) => {
    const bucket = report.buckets[0];
    if (!bucket) throw new Error("fixture bucket missing");
    Object.assign(bucket, {
      coverage: "partial",
      attempts: 4,
      partialAttempts: 1,
      unavailableAttempts: 1,
      conflictAttempts: 1,
    });
    report.attempts += 3;
  });
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  expect(
    await screen.findByText(/3 attempts have incomplete or conflicting job evidence/),
  ).toBeVisible();
});

test("complete attempts carry no incomplete-evidence notice", async () => {
  serveReport();
  render(<AnalyticsPanel scope={scope} onHistory={vi.fn()} />);
  await screen.findByRole("region", { name: "Job duration signal" });
  expect(screen.queryByText(/incomplete or conflicting job evidence/)).not.toBeInTheDocument();
});

function serveSourceRuns() {
  const sources = { enabled: true, statusFailure: false, statusReads: 0, reads: [] as string[] };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const number = (name: string) => Number(url.searchParams.get(name));
      if (url.pathname.endsWith("/history")) {
        sources.statusReads += 1;
        if (sources.statusFailure) throw new TypeError("Failed to fetch");
        const dataset = historyDataset({ ...historyConfiguration(), enabled: sources.enabled });
        return Response.json(historyStatus(dataset));
      }
      if (url.pathname.endsWith("/analytics/settings"))
        return Response.json({
          outcome: "available",
          snapshot: purposeSnapshot(),
          unavailable: null,
        });
      if (url.pathname.endsWith("/analytics")) {
        const report = analyticsReport(
          analyticsQuerySchema.parse({
            installationId: 1,
            repositoryId: 1,
            generation: 1,
            createdFrom: url.searchParams.get("createdFrom"),
            createdUntil: url.searchParams.get("createdUntil"),
          }),
        );
        return Response.json({ outcome: "available", report, unavailable: null });
      }
      sources.reads.push(url.pathname.split("/").at(-1) ?? "");
      if (url.pathname.endsWith("/detail")) {
        const detail = archiveDetailPage({
          ...archiveDetailPage().query,
          ...exactScope,
          generation: 1,
        });
        Object.assign(detail.record.header.attempt, exactScope);
        if (detail.detailPayload) Object.assign(detail.detailPayload.attempt, exactScope);
        return Response.json(detail);
      }
      const jobs = url.pathname.endsWith("/jobs");
      const page = archivePage(
        archiveQuerySchema.parse({
          ...exactScope,
          generation: 1,
          kind: jobs ? "jobs" : "records",
          createdFrom: url.searchParams.get("created_from"),
          createdThrough: url.searchParams.get("created_through"),
          workflowRunId: jobs ? number("workflow_run_id") : null,
          runAttempt: jobs ? number("run_attempt") : null,
        }),
      );
      for (const record of page.records) Object.assign(record.header.attempt, exactScope);
      return Response.json(page);
    }),
  );
  return sources;
}
const exactScope = { installationId: 1, repositoryId: 1 };

async function openSourceRuns(sources: ReturnType<typeof serveSourceRuns>, drilldown = false) {
  vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"], shouldAdvanceTime: true });
  vi.setSystemTime("2026-09-13T12:00:00Z");
  const panel = (active: boolean, revision = 0) => (
    <AnalyticsPanel
      scope={{ ...scope, limit: 10 + revision }}
      onHistory={() => {}}
      active={active}
    />
  );
  const view = render(panel(true));
  await userEvent.click(await screen.findByRole("button", { name: "Inspect source runs" }));
  const run = await screen.findByRole("button", { name: /#101/ });
  if (drilldown) {
    await userEvent.click(run);
    await screen.findByText(/Step 1: success/);
    await screen.findByText("Ruff");
  }
  const target = screen.getByRole("region", {
    name: drilldown ? "Retained job table" : "Retained run table",
  });
  target.focus();
  async function poll() {
    const reads = sources.statusReads;
    await act(() => vi.advanceTimersByTimeAsync(15_000));
    await waitFor(() => expect(sources.statusReads).toBe(reads + 1));
    await act(() => vi.advanceTimersByTimeAsync(10));
  }
  return { view, panel, target, poll };
}

test.each([
  ["list", false, ["records"], ["records"]],
  ["open run", true, ["records", "jobs", "detail"], ["jobs", "detail"]],
] as const)(
  "status polls neither reread nor replace the inspected %s",
  async (_, drilldown, opened, refreshed) => {
    const sources = serveSourceRuns();
    const { target, poll } = await openSourceRuns(sources, drilldown);
    for (let count = 0; count < 4; count += 1) await poll();
    expect(sources.reads).toEqual(opened);
    expect(target).toBeInTheDocument();
    expect(target).toHaveFocus();

    await userEvent.click(
      within(screen.getByRole("region", { name: "Analytics source runs" })).getByRole("button", {
        name: "Refresh evidence",
      }),
    );
    await waitFor(() => expect(sources.reads).toEqual([...opened, ...refreshed]));
    await refreshAnalytics();
    await waitFor(() => expect(sources.reads).toEqual([...opened, ...refreshed, ...refreshed]));
    await poll();
    expect(sources.reads).toHaveLength(opened.length + 2 * refreshed.length);
  },
);

test("a failed status poll keeps the inspected source runs on screen", async () => {
  const sources = serveSourceRuns();
  const { target, poll } = await openSourceRuns(sources);
  sources.statusFailure = true;
  await poll();
  expect(await screen.findByText("Connection failed")).toBeVisible();
  expect(target).toBeInTheDocument();
  expect(sources.reads).toEqual(["records"]);
});

test("a parent render without collection does not reread the inspected source runs", async () => {
  const sources = serveSourceRuns();
  sources.enabled = false;
  const { view, panel, target } = await openSourceRuns(sources);
  view.rerender(panel(true, 1));
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(sources.reads).toEqual(["records"]);
  expect(target).toHaveFocus();
});

test("hidden analytics starts no source-run read until the operator returns", async () => {
  const sources = serveSourceRuns();
  const { view, panel } = await openSourceRuns(sources);
  view.rerender(panel(false));
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(sources.reads).toEqual(["records"]);
  view.rerender(panel(true));
  await screen.findByRole("button", { name: /#101/ });
  expect(sources.reads).toEqual(["records", "records"]);
});

test.each([
  ["the report", "/analytics", "Inspect source runs"],
  ["source runs", "/records", /#101/],
] as const)("leaving analytics aborts an unfinished read of %s", async (_, path, content) => {
  serveSourceRuns();
  const serve = fetch;
  const held = Promise.withResolvers<void>();
  const requests: Request[] = [];
  vi.stubGlobal("fetch", async (request: Request) => {
    if (!new URL(request.url).pathname.endsWith(path)) return serve(request);
    requests.push(request);
    if (requests.length === 1) await held.promise;
    return serve(request);
  });
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime("2026-09-13T12:00:00Z");
  const panel = (active: boolean) => (
    <AnalyticsPanel scope={scope} onHistory={() => {}} active={active} />
  );
  const view = render(panel(true));
  if (path === "/records")
    await userEvent.click(await screen.findByRole("button", { name: "Inspect source runs" }));
  await waitFor(() => expect(requests).toHaveLength(1));
  view.rerender(panel(false));
  await act(async () => held.resolve());
  expect(requests).toHaveLength(1);
  expect(requests[0]?.signal.aborted).toBe(true);
  view.rerender(panel(true));
  expect(await screen.findByRole("button", { name: content })).toBeVisible();
  expect(requests).toHaveLength(2);
});

test("returning to a loaded report does not read it again", async () => {
  serveSourceRuns();
  const serve = fetch;
  let reports = 0;
  vi.stubGlobal("fetch", (request: Request) => {
    if (new URL(request.url).pathname.endsWith("/analytics")) reports += 1;
    return serve(request);
  });
  const panel = (active: boolean) => (
    <AnalyticsPanel scope={scope} onHistory={() => {}} active={active} />
  );
  const view = render(panel(true));
  await screen.findByRole("button", { name: "Inspect source runs" });
  view.rerender(panel(false));
  view.rerender(panel(true));
  await act(async () => {});
  expect(screen.getByRole("button", { name: "Inspect source runs" })).toBeVisible();
  expect(reports).toBe(1);
});
