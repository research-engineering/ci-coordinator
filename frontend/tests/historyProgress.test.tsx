import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import {
  type HistoryStatus,
  historyStatusSchema,
} from "../src/api/ciEconomics/historyStatusSchema";
import { HistoryProgress } from "../src/features/ciEconomics/HistoryProgress";
import { historyConfiguration, historyDataset, historyStatus } from "./historyFixture";

afterEach(cleanup);

const TIMESTAMPS = {
  requestedFrom: "2026-09-01T00:00:00Z",
  requestedThrough: "2026-09-05T00:00:00Z",
  windowFrom: "2026-09-03T00:00:00Z",
  windowThrough: "2026-09-04T00:00:00Z",
  discoveryCompletedThrough: "2026-09-06T08:09:10Z",
  nextAttempt: "2026-09-14T15:16:17Z",
  leaseExpiry: "2026-09-15T16:17:18Z",
  observedAt: "2026-09-13T22:11:12Z",
} as const;

function progressStatus(): HistoryStatus {
  const base = historyStatus();
  if (base.snapshot === null || base.scan === null || base.discovery === null)
    throw new Error("history progress fixture must contain collection state");
  return {
    ...base,
    snapshot: { ...base.snapshot, configurationRevision: 902 },
    scan: {
      ...base.scan,
      revision: 37,
      createdFrom: TIMESTAMPS.requestedFrom,
      createdThrough: TIMESTAMPS.requestedThrough,
      windowFrom: TIMESTAMPS.windowFrom,
      windowThrough: TIMESTAMPS.windowThrough,
      nextAttemptAt: TIMESTAMPS.nextAttempt,
      leaseExpiresAt: TIMESTAMPS.leaseExpiry,
    },
    discovery: {
      ...base.discovery,
      recoveryFloor: "2026-09-06T01:02:03Z",
      completedThrough: TIMESTAMPS.discoveryCompletedThrough,
      progress: {
        ...base.discovery.progress,
        revision: 53,
        createdFrom: "2026-09-06T01:02:03Z",
        createdThrough: "2026-09-07T04:05:06Z",
        windowFrom: "2026-09-06T02:03:04Z",
        windowThrough: "2026-09-06T12:00:00Z",
        cycleStartedAt: "2026-09-13T19:00:00Z",
      },
    },
    observedAt: TIMESTAMPS.observedAt,
  };
}

function assertTimes(label: string, expected: readonly (readonly [string, string])[]) {
  const row = screen.getByText(label, { exact: true }).closest("div");
  expect(row).not.toBeNull();
  const value = row?.querySelector("dd");
  expect(value).not.toBeNull();
  const times = [...(value?.querySelectorAll("time") ?? [])];
  expect(times).toHaveLength(expected.length);
  expected.forEach(([value, formatted], index) => {
    const time = times[index];
    if (time === undefined) throw new Error(`missing time element for ${label}`);
    expect(time.getAttribute("datetime")).toBe(value);
    expect(time.getAttribute("title")).toBe(value);
    expect(time.textContent).toBe(formatted);
  });
}

test("binds each progress label to its own timestamp and keeps revisions independent", () => {
  const status = progressStatus();
  expect(status.scan?.revision).not.toBe(status.snapshot?.configurationRevision);
  expect(status.discovery?.progress.revision).not.toBe(status.snapshot?.configurationRevision);
  render(<HistoryProgress status={status} />);
  fireEvent.click(screen.getByText("Scan and storage details", { exact: true }));

  assertTimes("Requested range (UTC)", [
    ["2026-09-01T00:00:00Z", "01 Sep 2026, 00:00:00 UTC"],
    ["2026-09-05T00:00:00Z", "05 Sep 2026, 00:00:00 UTC"],
  ]);
  assertTimes("Current window (UTC)", [
    ["2026-09-03T00:00:00Z", "03 Sep 2026, 00:00:00 UTC"],
    ["2026-09-04T00:00:00Z", "04 Sep 2026, 00:00:00 UTC"],
  ]);
  assertTimes("Recent recovery through", [["2026-09-06T08:09:10Z", "06 Sep 2026, 08:09:10 UTC"]]);
  assertTimes("Next eligible attempt", [["2026-09-14T15:16:17Z", "14 Sep 2026, 15:16:17 UTC"]]);
  assertTimes("Work allocation expires", [["2026-09-15T16:17:18Z", "15 Sep 2026, 16:17:18 UTC"]]);
  assertTimes("Status observed", [["2026-09-13T22:11:12Z", "13 Sep 2026, 22:11:12 UTC"]]);
});

test("does not render absent lease or discovery fields as present", () => {
  const withoutLease = progressStatus();
  if (withoutLease.scan === null) throw new Error("history progress scan is required");
  render(
    <HistoryProgress
      status={{ ...withoutLease, scan: { ...withoutLease.scan, leaseExpiresAt: null } }}
    />,
  );
  fireEvent.click(screen.getByText("Scan and storage details", { exact: true }));
  expect(screen.queryByText("Work allocation expires", { exact: true })).not.toBeInTheDocument();

  cleanup();
  const withoutDiscovery = progressStatus();
  render(<HistoryProgress status={{ ...withoutDiscovery, discovery: null }} />);
  fireEvent.click(screen.getByText("Scan and storage details", { exact: true }));
  expect(screen.queryByText("Recent recovery through", { exact: true })).not.toBeInTheDocument();
  expect(
    screen.queryByText("Recent discovery pages checked", { exact: true }),
  ).not.toBeInTheDocument();
});

type Usage = NonNullable<HistoryStatus["snapshot"]>["usage"];
type Scan = NonNullable<HistoryStatus["scan"]>;

function limitedStatus(usage: Partial<Usage>, scan: Partial<Scan>, enabled = true): HistoryStatus {
  const base = historyStatus(historyDataset({ ...historyConfiguration(), enabled }));
  if (base.snapshot === null || base.scan === null)
    throw new Error("history progress fixture must contain collection state");
  return historyStatusSchema.parse({
    ...base,
    snapshot: { ...base.snapshot, usage: { ...base.snapshot.usage, ...usage } },
    scan: { ...base.scan, ...scan },
  });
}

test.each<readonly [string, Partial<Usage>, Partial<Scan>, RegExp]>([
  [
    "a full attempt count after the finished import",
    { attempts: 10_000 },
    { traversalComplete: true, lastOutcome: "attempt_recorded" },
    /maximum number of attempts, so new runs are not recorded/,
  ],
  [
    "a refused run that exceeds the remaining jobs",
    { attempts: 2_500, jobs: 99_970 },
    { traversalComplete: true, lastOutcome: "capacity_reached" },
    /last new run did not fit into the remaining jobs, gaps or data space, so it is not recorded/,
  ],
  [
    "a full attempt count during the import",
    { attempts: 10_000 },
    { traversalComplete: false, lastOutcome: "capacity_reached" },
    /maximum number of attempts, so new runs are not recorded/,
  ],
])("reports %s", (_, usage, scan, message) => {
  render(<HistoryProgress status={limitedStatus(usage, scan)} />);
  const notice = screen.getByRole("status");
  expect(notice).toHaveTextContent("Archive limit reached.");
  expect(notice).toHaveTextContent(message);
  expect(notice).toHaveTextContent("Raise the limit under Collection settings.");
});

test("does not blame a configured limit when the full recheck queue can hold the import", () => {
  render(
    <HistoryProgress
      status={limitedStatus(
        { attempts: 0, jobs: 0, gaps: 0, canonicalBytes: 0 },
        { traversalComplete: false, lastOutcome: "capacity_reached" },
      )}
    />,
  );
  const notice = screen.getByRole("status");
  expect(notice).toHaveTextContent("Import waiting.");
  expect(notice).not.toHaveTextContent("Archive limit reached.");
  expect(notice).toHaveTextContent(/or the recheck queue is full/);
  expect(notice).toHaveTextContent(
    "If one of these totals is close to its limit, raise that limit under Collection settings.",
  );
  expect(notice).toHaveTextContent("Otherwise the import continues when queued rechecks finish.");
});

test("keeps a full archive visible but does not announce that a paused import continues", () => {
  const { rerender } = render(
    <HistoryProgress
      status={limitedStatus(
        {},
        { traversalComplete: false, lastOutcome: "capacity_reached" },
        false,
      )}
    />,
  );
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByText("Collection: paused")).toBeInTheDocument();
  expect(screen.getByText("Last outcome: capacity reached")).toBeInTheDocument();

  rerender(<HistoryProgress status={limitedStatus({ attempts: 10_000 }, {}, false)} />);
  expect(screen.getByRole("status")).toHaveTextContent("Archive limit reached.");
});

test("shows each limit next to its usage and no notice below the limits", () => {
  render(
    <HistoryProgress
      status={limitedStatus(
        { attempts: 9_999, jobs: 100_000, gaps: 1_000 },
        { traversalComplete: true, lastOutcome: "attempt_recorded" },
      )}
    />,
  );
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  const values = Object.fromEntries(
    ["Retained attempts", "Retained jobs", "Recorded coverage gaps", "Provider pages checked"].map(
      (label) => [label, screen.getByText(label).closest("div")?.querySelector("dd")?.textContent],
    ),
  );
  expect(values).toEqual({
    "Retained attempts": "9,999 of 10,000",
    "Retained jobs": "100,000 of 100,000",
    "Recorded coverage gaps": "1,000 of 1,000",
    "Provider pages checked": "3",
  });
});
