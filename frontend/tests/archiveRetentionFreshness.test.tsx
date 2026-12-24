import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ArchiveBrowser } from "../src/features/ciEconomics/ArchiveBrowser";
import { ArchiveRetention } from "../src/features/ciEconomics/ArchiveRetention";
import { archiveDetailPage, archivePage, archiveQuery, retentionPreview } from "./archiveFixture";
import { controlPlaneSessionFixture } from "./fixture";
import { historyStatus } from "./historyFixture";

const scope = { installationId: 1, repositoryId: 2, limit: 10 };
function props() {
  const status = historyStatus();
  return {
    scope,
    session: controlPlaneSessionFixture({ roles: ["read", "audit", "configure"] }),
    status: {
      ...status,
      installationId: 1,
      repositoryId: 2,
      snapshot:
        status.snapshot === null ? null : { ...status.snapshot, repositoryId: 2, generation: 3 },
    },
    onChanged: vi.fn(),
  };
}
function detail(revision = 5, expired = false) {
  const value = archiveDetailPage();
  value.dataRevision = revision;
  if (expired) {
    value.detail = { ...value.detail, state: "expired", content: "expired" };
    value.record.detail = value.detail;
    value.detailPayload = null;
    value.observedAt = "2026-10-12T10:00:00Z";
  }
  return value;
}
function jobs(revision = 5, expired = false) {
  const value = archivePage(archiveQuery("jobs"));
  value.dataRevision = revision;
  value.observedAt = detail(revision, expired).observedAt;
  value.records = [detail(revision, expired).record];
  return value;
}
function preview() {
  const value = retentionPreview();
  value.preview.effects[0] = {
    key: { workflowRunId: 101, runAttempt: 1 },
    before: detail().detail,
    after: detail(6, true).detail,
    payloadBytes: 128,
    deletePayload: true,
  };
  value.preview.deletedDetails = 1;
  value.preview.releasedBytes = 128;
  return value;
}
async function openRetention() {
  await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
  await screen.findByText(/Step 1: success/);
  await userEvent.click(await screen.findByRole("button", { name: "Manage detail retention" }));
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  await screen.findByRole("button", { name: "Confirm reviewed change" });
}
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test.each([
  [401, "unauthenticated"],
  [403, "forbidden"],
] as const)(
  "first current typed %s retention refusal is closable, not success",
  async (status, error) => {
    const bodies: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        const path = new URL(request.url).pathname;
        if (path.endsWith("/preview")) return Response.json(preview());
        if (path.endsWith("/apply")) {
          bodies.push(await request.text());
          return Response.json({ ok: false, error }, { status });
        }
        if (path.includes("/history/attempts/")) return Response.json(detail());
        return Response.json(path.endsWith("/jobs") ? jobs() : archivePage());
      }),
    );
    const input = props();
    render(<ArchiveBrowser {...input} />);
    await openRetention();
    const retention = screen.getByRole("region", { name: "Optional detail retention" });
    expect(
      Array.from(retention.querySelectorAll("time"), (cell) => [
        cell.getAttribute("datetime"),
        cell.textContent,
      ]),
    ).toEqual([
      ["2026-09-12T10:00:00Z", "12 Sep 2026, 10:00:00 UTC"],
      ["2026-10-12T10:00:00Z", "12 Oct 2026, 10:00:00 UTC"],
    ]);
    await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
    await screen.findByText("The retention request was denied. No retention change was admitted.");
    expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();
    expect(screen.queryByText(/The result is unknown/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Confirm existing operation" }),
    ).not.toBeInTheDocument();
    expect(input.onChanged).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(bodies).toHaveLength(1);
  },
);

test.each([
  [401, "unauthenticated"],
  [403, "forbidden"],
] as const)(
  "typed %s after a lost retention reply preserves the original operation",
  async (status, error) => {
    const bodies: string[] = [];
    let modeledEffects = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        const path = new URL(request.url).pathname;
        if (path.endsWith("/preview")) return Response.json(preview());
        if (path.endsWith("/apply")) {
          const body = await request.text();
          bodies.push(body);
          if (bodies.length === 1) {
            modeledEffects += 1;
            throw new TypeError("effect modeled, reply lost");
          }
          if (bodies.length === 2) return Response.json({ ok: false, error }, { status });
          const command = JSON.parse(body) as { operationId: string };
          return Response.json({
            outcome: "replayed",
            operationId: command.operationId,
            dataRevision: 6,
            preview: preview().preview,
          });
        }
        if (path.includes("/history/attempts/")) return Response.json(detail());
        return Response.json(path.endsWith("/jobs") ? jobs() : archivePage());
      }),
    );
    const input = props();
    render(<ArchiveBrowser {...input} />);
    await openRetention();
    await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
    await screen.findByText(/The result is unknown/);
    await userEvent.click(screen.getByRole("button", { name: "Confirm existing operation" }));
    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    expect(screen.getByText(/The result is unknown/)).toBeVisible();
    expect(input.onChanged).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Confirm existing operation" }));
    await screen.findByText(/Retention change confirmed/);
    expect(bodies).toEqual([bodies[0], bodies[0], bodies[0]]);
    expect(modeledEffects).toBe(1);
    expect(input.onChanged).toHaveBeenCalledTimes(1);
  },
);

test.each([
  [403, "unavailable"],
  [503, "forbidden"],
  [503, "unavailable"],
  [404, "not_found"],
] as const)("first retention HTTP %s/%s remains uncertain", async (status, error) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith("/preview")) return Response.json(preview());
      if (path.endsWith("/apply")) return Response.json({ ok: false, error }, { status });
      if (path.includes("/history/attempts/")) return Response.json(detail());
      return Response.json(path.endsWith("/jobs") ? jobs() : archivePage());
    }),
  );
  const input = props();
  render(<ArchiveBrowser {...input} />);
  await openRetention();
  await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
  await screen.findByText(/The result is unknown/);
  expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  expect(input.onChanged).not.toHaveBeenCalled();
});

test("retention null instants keep their existing labels without invented time values", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(retentionPreview())),
  );
  const view = render(
    <ArchiveRetention
      page={archivePage()}
      defaultRevision={1}
      session={props().session}
      onChanged={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  expect(screen.getByText("Not imported")).toBeVisible();
  expect(screen.getByText("No finite expiry")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  await screen.findByRole("button", { name: "Confirm reviewed change" });
  expect(screen.getByText(/expiry none/)).toBeVisible();
  expect(view.container.querySelectorAll("time")).toHaveLength(0);
});

test.each(["forbidden", "replayed"] as const)(
  "pending retention is sent once and unmount suppresses late %s",
  async (outcome) => {
    const pending = Promise.withResolvers<Response>();
    const writes: Request[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        const path = new URL(request.url).pathname;
        if (path.endsWith("/preview")) return Response.json(preview());
        if (path.endsWith("/apply")) {
          writes.push(request);
          return pending.promise;
        }
        if (path.includes("/history/attempts/")) return Response.json(detail());
        return Response.json(path.endsWith("/jobs") ? jobs() : archivePage());
      }),
    );
    const input = props();
    const view = render(<ArchiveBrowser {...input} />);
    await openRetention();
    await userEvent.dblClick(screen.getByRole("button", { name: "Confirm reviewed change" }));
    await screen.findByText("Applying reviewed change");
    expect(writes).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    const command = (await writes[0]?.json()) as { operationId: string };
    view.unmount();
    expect(writes[0]?.signal.aborted).toBe(true);
    await act(async () =>
      pending.resolve(
        outcome === "forbidden"
          ? Response.json({ ok: false, error: "forbidden" }, { status: 403 })
          : Response.json({
              outcome,
              operationId: command.operationId,
              dataRevision: 6,
              preview: preview().preview,
            }),
      ),
    );
    expect(input.onChanged).not.toHaveBeenCalled();
    expect(
      screen.queryByText(/retention request was denied|Retention change confirmed/),
    ).not.toBeInTheDocument();
  },
);

test("confirmed deletion invalidates both selected reads, retains a receipt and binds the next preview to revision 6", async () => {
  const nextJobs = Promise.withResolvers<Response>();
  const nextDetail = Promise.withResolvers<Response>();
  let applied = false;
  const selections: unknown[] = [];
  const reads: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith("/preview")) {
        const selection = (await request.json()) as ReturnType<
          typeof retentionPreview
        >["preview"]["selection"];
        selections.push(selection);
        const value = preview();
        value.preview.selection = selection;
        return Response.json(value);
      }
      if (path.endsWith("/apply")) {
        const command = (await request.json()) as { operationId: string };
        applied = true;
        return Response.json({
          outcome: "committed",
          operationId: command.operationId,
          dataRevision: 6,
          preview: preview().preview,
        });
      }
      reads.push(request);
      if (path.includes("/history/attempts/"))
        return applied ? nextDetail.promise : Response.json(detail());
      if (path.endsWith("/jobs")) return applied ? nextJobs.promise : Response.json(jobs());
      return Response.json(archivePage());
    }),
  );
  const input = props();
  render(<ArchiveBrowser {...input} />);
  await openRetention();
  await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
  const receipt = await screen.findByRole("status", { name: "Retention operation receipt" });
  expect(within(receipt).getByText(/Recorded data revision 6/)).toBeVisible();
  await waitFor(() => expect(reads).toHaveLength(5));
  expect(screen.queryByText(/Step 1: success/)).not.toBeInTheDocument();
  expect(screen.queryByText("Ruff")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Manage detail retention" })).not.toBeInTheDocument();
  await act(async () => {
    nextJobs.resolve(Response.json(jobs(6, true)));
    nextDetail.resolve(Response.json(detail(6, true)));
  });
  expect(await screen.findByText("Ruff")).toBeVisible();
  expect(
    await screen.findByText("Numbered steps expired; retained statistics remain available."),
  ).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Manage detail retention" }));
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  await waitFor(() => expect(selections).toHaveLength(2));
  expect(selections[0]).toMatchObject({ dataRevision: 5, configurationRevision: 4 });
  expect(selections[1]).toMatchObject({
    dataRevision: 6,
    configurationRevision: 4,
    keys: [{ workflowRunId: 101, runAttempt: 1 }],
  });
  expect(input.onChanged).toHaveBeenCalledTimes(1);
});

test.each(["review", "uncertain", "applying"] as const)(
  "manual read refresh invalidates a %s preview source without discarding an unresolved operation",
  async (phase) => {
    const inFlight = Promise.withResolvers<Response>();
    const bodies: string[] = [];
    let jobReads = 0;
    let detailReads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        const path = new URL(request.url).pathname;
        if (path.endsWith("/preview")) return Response.json(preview());
        if (path.endsWith("/apply")) {
          bodies.push(await request.text());
          if (phase === "applying") return inFlight.promise;
          throw new TypeError("unknown outcome");
        }
        if (path.includes("/history/attempts/")) {
          detailReads++;
          return Response.json(detail());
        }
        if (path.endsWith("/jobs")) {
          jobReads++;
          return Response.json(jobs());
        }
        return Response.json(archivePage());
      }),
    );
    const input = props();
    const view = render(<ArchiveBrowser {...input} />);
    await openRetention();
    if (phase !== "review") {
      await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
      await screen.findByText(
        phase === "uncertain" ? /The result is unknown/ : "Applying reviewed change",
      );
    }
    await userEvent.click(
      within(screen.getByRole("region", { name: "Retained attempt" })).getByRole("button", {
        name: "Refresh evidence",
      }),
    );
    await waitFor(() => {
      expect(jobReads).toBe(2);
      expect(detailReads).toBe(2);
    });
    if (phase === "review") {
      expect(screen.getByRole("button", { name: "Confirm reviewed change" })).toBeDisabled();
      expect(bodies).toEqual([]);
    } else {
      expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
      view.rerender(<ArchiveBrowser {...input} active={false} />);
      view.rerender(<ArchiveBrowser {...input} active />);
      if (phase === "uncertain") {
        await userEvent.click(screen.getByRole("button", { name: "Confirm existing operation" }));
        await waitFor(() => expect(bodies).toHaveLength(2));
        expect(bodies[1]).toBe(bodies[0]);
        expect(JSON.parse(bodies[1] ?? "")).toMatchObject({
          selection: { dataRevision: 5 },
          reviewedDigest: "b".repeat(64),
        });
      } else {
        expect(bodies).toHaveLength(1);
        await act(async () =>
          inFlight.resolve(Response.json({ ok: false, error: "unavailable" }, { status: 503 })),
        );
        await screen.findByText(/The result is unknown/);
      }
    }
    expect(input.onChanged).not.toHaveBeenCalled();
  },
);

test("a confirmed refusal is not a deletion receipt and an old revision cannot satisfy a confirmed data floor", async () => {
  let outcome: "refused" | "applied" = "refused";
  const input = props();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith("/preview")) return Response.json(preview());
      if (path.endsWith("/apply")) {
        const { operationId } = (await request.json()) as { operationId: string };
        return Response.json(
          {
            outcome: outcome === "refused" ? "revision_conflict" : "committed",
            operationId,
            dataRevision: outcome === "refused" ? null : 6,
            preview: outcome === "refused" ? null : preview().preview,
          },
          { status: outcome === "refused" ? 409 : 200 },
        );
      }
      if (path.includes("/history/attempts/")) return Response.json(detail());
      if (path.endsWith("/jobs")) return Response.json(jobs());
      return Response.json(archivePage());
    }),
  );
  render(<ArchiveBrowser {...input} />);
  await openRetention();
  await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
  await screen.findByText(/No new change was admitted/);
  expect(screen.queryByText(/Retention change confirmed/)).not.toBeInTheDocument();
  outcome = "applied";
  await userEvent.click(await screen.findByRole("button", { name: "Manage detail retention" }));
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  await userEvent.click(await screen.findByRole("button", { name: "Confirm reviewed change" }));
  await screen.findByText(/Retention change confirmed/);
  await waitFor(() =>
    expect(screen.getAllByText("Evidence could not be validated")).toHaveLength(2),
  );
  expect(screen.queryByText(/Step 1: success/)).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Manage detail retention" })).not.toBeInTheDocument();
});

test("hidden return retires an unsubmitted preview even without manual refresh", async () => {
  let revision = 5;
  const writes: unknown[] = [];
  const previews: unknown[] = [];
  let jobsRead = 0;
  let detailsRead = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith("/preview")) {
        const selection = (await request.json()) as ReturnType<
          typeof retentionPreview
        >["preview"]["selection"];
        previews.push(selection);
        const value = preview();
        value.preview.selection = selection;
        return Response.json(value);
      }
      if (path.endsWith("/apply")) {
        writes.push(await request.json());
        return Response.json({ ok: false, error: "unavailable" }, { status: 503 });
      }
      if (path.includes("/history/attempts/")) {
        detailsRead++;
        return Response.json(detail(revision));
      }
      if (path.endsWith("/jobs")) {
        jobsRead++;
        return Response.json(jobs(revision));
      }
      return Response.json(archivePage());
    }),
  );
  const input = props();
  const view = render(<ArchiveBrowser {...input} />);
  await openRetention();
  expect(screen.getByRole("button", { name: "Confirm reviewed change" })).toBeEnabled();
  expect(previews).toEqual([expect.objectContaining({ dataRevision: 5 })]);
  view.rerender(<ArchiveBrowser {...input} active={false} />);
  revision = 6;
  view.rerender(<ArchiveBrowser {...input} active />);
  await waitFor(() => {
    expect(jobsRead).toBe(2);
    expect(detailsRead).toBe(2);
  });
  await screen.findByText("Ruff");
  expect(screen.getByRole("button", { name: "Confirm reviewed change" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
  expect(writes).toEqual([]);
  expect(input.onChanged).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "Manage detail retention" }));
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  await screen.findByRole("button", { name: "Confirm reviewed change" });
  expect(previews).toEqual([
    expect.objectContaining({ dataRevision: 5 }),
    expect.objectContaining({ dataRevision: 6 }),
  ]);
  expect(screen.getByRole("button", { name: "Confirm reviewed change" })).toBeEnabled();
});

test("hidden return preserves uncertain Q and retries selection 5 after a new revision-6 read", async () => {
  let revision = 5;
  const bodies: string[] = [];
  const reviewed = preview();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith("/preview")) return Response.json(reviewed);
      if (path.endsWith("/apply")) {
        const body = await request.text();
        bodies.push(body);
        if (bodies.length === 1) throw new TypeError("lost retention receipt");
        const command = JSON.parse(body) as { operationId: string };
        return Response.json({
          outcome: "replayed",
          operationId: command.operationId,
          dataRevision: 6,
          preview: reviewed.preview,
        });
      }
      if (path.includes("/history/attempts/"))
        return Response.json(detail(revision, revision === 6));
      if (path.endsWith("/jobs")) return Response.json(jobs(revision, revision === 6));
      return Response.json(archivePage());
    }),
  );
  const input = props();
  const view = render(<ArchiveBrowser {...input} />);
  await openRetention();
  await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
  await screen.findByText(/The result is unknown/);
  view.rerender(<ArchiveBrowser {...input} active={false} />);
  revision = 6;
  view.rerender(<ArchiveBrowser {...input} active />);
  await screen.findByText("Ruff");
  await screen.findByText("Numbered steps expired; retained statistics remain available.");
  expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  expect(bodies).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Confirm existing operation" }));
  await screen.findByText(/Retention change confirmed/);
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toBe(bodies[0]);
  expect(JSON.parse(bodies[1] ?? "")).toMatchObject({
    selection: { dataRevision: 5 },
    reviewedDigest: "b".repeat(64),
  });
  expect(input.onChanged).toHaveBeenCalledTimes(1);
});

test("manual refresh cancels and fences an older detail response while jobs remain independently admitted", async () => {
  const obsolete = Promise.withResolvers<Response>();
  const requests: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.includes("/history/attempts/")) {
        requests.push(request);
        return requests.length === 1 ? obsolete.promise : Response.json(detail(6, true));
      }
      return Response.json(path.endsWith("/jobs") ? jobs(6, true) : archivePage());
    }),
  );
  render(<ArchiveBrowser {...props()} />);
  await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
  await screen.findByText("Ruff");
  await userEvent.click(screen.getByRole("button", { name: "Refresh evidence" }));
  await screen.findByText("Numbered steps expired; retained statistics remain available.");
  expect(requests[0]?.signal.aborted).toBe(true);
  await act(async () => obsolete.resolve(Response.json(detail())));
  expect(screen.queryByText(/Step 1: success/)).not.toBeInTheDocument();
});

test("refresh retires an old cursor before requesting the new first page", async () => {
  const cursors: (string | null)[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      cursors.push(url.searchParams.get("cursor"));
      return Response.json({ ...archivePage(), nextCursor: "opaque-page-two" });
    }),
  );
  render(<ArchiveBrowser {...props()} />);
  await userEvent.click(await screen.findByRole("button", { name: "Next page" }));
  await screen.findByText("Page 2");
  await userEvent.click(screen.getByRole("button", { name: "Refresh evidence" }));
  await screen.findByText("Page 1");
  expect(cursors).toEqual([null, "opaque-page-two", null]);
});

test("manual refresh does not weaken analytics' frozen configuration/data revision fence", async () => {
  let revision = 5;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.includes("/history/attempts/")) return Response.json(detail(revision));
      return Response.json(path.endsWith("/jobs") ? jobs(revision) : archivePage());
    }),
  );
  render(
    <ArchiveBrowser
      {...props()}
      inspection={{ query: archiveQuery(), configurationRevision: 4, dataRevision: 5 }}
    />,
  );
  await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
  await screen.findByText(/Step 1: success/);
  expect(screen.queryByRole("button", { name: "Manage detail retention" })).not.toBeInTheDocument();
  revision = 6;
  await userEvent.click(screen.getByRole("button", { name: "Refresh evidence" }));
  await waitFor(() =>
    expect(screen.getAllByText("The archive changed after this analysis")).toHaveLength(2),
  );
  expect(screen.queryByText(/Step 1: success/)).not.toBeInTheDocument();
});

function serveTwoRuns(apply: (body: string) => Response) {
  const previews: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (url.pathname.endsWith("/preview")) {
        const selection = (await request.json()) as ReturnType<
          typeof retentionPreview
        >["preview"]["selection"];
        previews.push(selection);
        const value = preview();
        value.preview.selection = selection;
        return Response.json(value);
      }
      if (url.pathname.endsWith("/apply")) return apply(await request.text());
      if (url.pathname.includes("/history/attempts/")) {
        const run = Number(url.pathname.split("/").at(-3));
        const value = detail();
        value.query.workflowRunId = run;
        const attempt = { ...value.record.header.attempt, workflowRunId: run };
        value.record.header.attempt = attempt;
        if (value.detailPayload) value.detailPayload.attempt = attempt;
        return Response.json(value);
      }
      if (url.pathname.endsWith("/jobs")) {
        const run = Number(url.searchParams.get("workflow_run_id"));
        const value = jobs();
        value.query.workflowRunId = run;
        for (const { header } of value.records)
          header.attempt = { ...header.attempt, workflowRunId: run };
        return Response.json(value);
      }
      const value = archivePage();
      const other = structuredClone(value.records);
      for (const { header } of other) header.attempt = { ...header.attempt, workflowRunId: 103 };
      value.records.push(...other);
      return Response.json(value);
    }),
  );
  return previews;
}
async function openRun(run: number) {
  await userEvent.click(screen.getByRole("button", { name: "All retained runs" }));
  await userEvent.click(await screen.findByRole("button", { name: new RegExp(`#${run}`) }));
  await screen.findByRole("heading", { name: `Run #${run}, attempt 1` });
  return screen.findByRole("button", { name: "Manage detail retention" });
}

test("an unsubmitted retention panel names its run and stays inactive under another run", async () => {
  const applied: string[] = [];
  const previews = serveTwoRuns((body) => {
    applied.push(body);
    return new Response(null, { status: 503 });
  });
  render(<ArchiveBrowser {...props()} />);
  await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
  await userEvent.click(await screen.findByRole("button", { name: "Manage detail retention" }));
  expect(
    screen.getByRole("heading", { name: "Optional detail retention: run #101, attempt 1" }),
  ).toHaveFocus();
  const actions = ["Preview current policy", "Preview detail deletion"];
  for (const name of actions) expect(screen.getByRole("button", { name })).toBeEnabled();

  expect(await openRun(103)).toBeDisabled();
  expect(
    screen.getByText("Detail retention is already open for run #101, attempt 1."),
  ).toBeVisible();
  expect(screen.getByText(/This panel changes only run #101, attempt 1/)).toBeVisible();
  expect(screen.queryByText(/Archive evidence changed/)).not.toBeInTheDocument();
  for (const name of actions) {
    expect(screen.getByRole("button", { name })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name }));
  }
  expect(previews).toEqual([]);

  await openRun(101);
  expect(screen.queryByText(/This panel changes only/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  expect(await screen.findByRole("button", { name: "Confirm reviewed change" })).toBeEnabled();
  expect(previews).toEqual([
    expect.objectContaining({ keys: [{ workflowRunId: 101, runAttempt: 1 }] }),
  ]);

  await openRun(103);
  expect(screen.getByRole("button", { name: "Confirm reviewed change" })).toBeDisabled();
  await openRun(101);
  expect(screen.getByRole("button", { name: "Confirm reviewed change" })).toBeEnabled();
  expect(applied).toEqual([]);

  await openRun(103);
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "Manage detail retention" }));
  expect(
    screen.getByRole("heading", { name: "Optional detail retention: run #103, attempt 1" }),
  ).toHaveFocus();
  expect(screen.getByRole("button", { name: "Preview detail deletion" })).toBeEnabled();
});

test("an unresolved retention command stays retryable under another run", async () => {
  const bodies: string[] = [];
  serveTwoRuns((body) => {
    bodies.push(body);
    if (bodies.length === 1) throw new TypeError("lost retention receipt");
    return Response.json({
      outcome: "replayed",
      operationId: (JSON.parse(body) as { operationId: string }).operationId,
      dataRevision: 6,
      preview: preview().preview,
    });
  });
  render(<ArchiveBrowser {...props()} />);
  await openRetention();
  await userEvent.click(screen.getByRole("button", { name: "Confirm reviewed change" }));
  await screen.findByText(/The result is unknown/);
  expect(await openRun(103)).toBeDisabled();
  expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Confirm existing operation" }));
  await screen.findByText(/Recorded operation for run #101, attempt 1/);
  expect(bodies).toEqual([bodies[0], bodies[0]]);
});

async function reviewRetention(
  action: "Preview detail deletion" | "Preview current policy",
  reviewed = preview(),
  page = jobs(),
) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      reviewed.preview.selection = (await request.json()) as typeof reviewed.preview.selection;
      return Response.json(reviewed);
    }),
  );
  render(
    <ArchiveRetention
      page={page}
      defaultRevision={1}
      session={props().session}
      onChanged={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  await userEvent.click(screen.getByRole("button", { name: action }));
  return screen.findByRole("region", { name: "Retention change review" });
}

test.each([
  [["read", "audit"], false],
  [["read", "audit", "configure"], true],
] as const)("a retention panel for roles %j explains unavailable previews", (roles, allowed) => {
  render(
    <ArchiveRetention
      page={jobs()}
      defaultRevision={1}
      session={controlPlaneSessionFixture({ roles })}
      onChanged={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  for (const name of ["Preview current policy", "Preview detail deletion"])
    expect(screen.getByRole("button", { name }).hasAttribute("disabled")).toBe(!allowed);
  expect(screen.queryAllByText("Configuration access required.")).toHaveLength(allowed ? 0 : 1);
});

test("a deletion review reports retained content and its immediate removal", async () => {
  const review = await reviewRetention("Preview detail deletion");
  const panel = screen.getByRole("region", { name: "Optional detail retention" });
  expect(within(panel).getByText("Detail content").nextElementSibling).toHaveTextContent(
    /^retained$/,
  );
  expect(panel).not.toHaveTextContent("unavailable format");
  expect(review).toHaveTextContent("1 detail payload will be deleted; 128 bytes released.");
  expect(within(review).getByRole("listitem")).toHaveTextContent(
    "Run #101 / 1: retained to deleted; step details will be deleted now.",
  );
  expect(review.querySelectorAll("time")).toHaveLength(0);
});

test.each([
  ["2026-10-12T09:59:59.999999Z", "deleted by a retention change", "Planned expiry", "deleted"],
  ["2026-10-12T10:00:00Z", "expired", "Expiry", "expired"],
] as const)(
  "details removed by %s are reported as %s before and in a review",
  async (observedAt, content, expiry, reviewedState) => {
    const page = { ...jobs(5, true), observedAt };
    const reviewed = preview();
    const removed = detail(5, true).detail;
    reviewed.preview.effects = [
      {
        key: { workflowRunId: 101, runAttempt: 1 },
        before: removed,
        after: removed,
        payloadBytes: 0,
        deletePayload: false,
      },
    ];
    reviewed.preview.deletedDetails = 0;
    reviewed.preview.releasedBytes = 0;
    const review = await reviewRetention("Preview current policy", reviewed, page);
    const panel = screen.getByRole("region", { name: "Optional detail retention" });
    expect(
      Array.from(panel.querySelectorAll("dt"), (term) => [
        term.textContent,
        term.nextElementSibling?.textContent,
      ]),
    ).toEqual([
      ["Detail content", content],
      ["First detail import", "12 Sep 2026, 10:00:00 UTC"],
      [expiry, "12 Oct 2026, 10:00:00 UTC"],
    ]);
    expect(within(review).getByRole("listitem")).toHaveTextContent(
      `Run #101 / 1: ${reviewedState} to ${reviewedState}; ${expiry.toLowerCase()} 12 Oct 2026, 10:00:00 UTC.`,
    );
  },
);

const EXPIRED = { state: "expired", content: "expired" } as const;
test.each([
  ["its current expiry", "2026-10-12T09:59:00Z", EXPIRED, EXPIRED, "expired to expired"],
  [
    "a shorter duration",
    "2026-10-11T09:59:00Z",
    {},
    {
      ...EXPIRED,
      expiresAt: "2026-10-11T10:00:00Z",
      appliedPolicy: { mode: "days", days: 29, anchor: "first_successful_detail_import" },
    },
    "retained to expired",
  ],
  [
    "disabled retention",
    "2026-10-12T09:59:00Z",
    {},
    { ...EXPIRED, expiresAt: null, appliedPolicy: { mode: "disabled" } },
    "retained to deleted",
  ],
] as const)(
  "a review a minute newer than its page names a removal by %s",
  async (_, observedAt, before, after, states) => {
    const reviewed = preview();
    const { detail: retained } = detail();
    reviewed.preview.effects = [
      {
        key: { workflowRunId: 101, runAttempt: 1 },
        before: { ...retained, ...before },
        after: { ...retained, ...after },
        payloadBytes: 128,
        deletePayload: true,
      },
    ];
    const page = { ...jobs(), observedAt };
    const review = await reviewRetention("Preview current policy", reviewed, page);
    const panel = screen.getByRole("region", { name: "Optional detail retention" });
    expect(within(panel).getByText("Detail content").nextElementSibling).toHaveTextContent(
      /^retained$/,
    );
    expect(within(review).getByRole("listitem")).toHaveTextContent(
      `Run #101 / 1: ${states}; step details will be deleted now.`,
    );
  },
);

test("a policy review that keeps the content shows its new expiry, not a deletion", async () => {
  const reviewed = preview();
  const before = detail().detail;
  reviewed.preview.effects = [
    {
      key: { workflowRunId: 101, runAttempt: 1 },
      before,
      after: {
        ...before,
        expiresAt: "2026-11-11T10:00:00Z",
        appliedPolicy: { mode: "days", days: 60, anchor: "first_successful_detail_import" },
      },
      payloadBytes: 2048,
      deletePayload: false,
    },
  ];
  reviewed.preview.deletedDetails = 0;
  reviewed.preview.releasedBytes = 0;
  const review = await reviewRetention("Preview current policy", reviewed);
  expect(review).toHaveTextContent("0 detail payloads will be deleted; 0 bytes released.");
  expect(within(review).getByRole("listitem")).toHaveTextContent(
    "Run #101 / 1: retained to retained; expiry 11 Nov 2026, 10:00:00 UTC.",
  );
});

test("a deletion review without retained content announces no deletion", async () => {
  const review = await reviewRetention("Preview detail deletion", retentionPreview());
  expect(within(review).getByRole("listitem")).toHaveTextContent(
    "Run #101 / 1: not imported to not imported; expiry none.",
  );
  expect(review).not.toHaveTextContent("will be deleted now");
});
