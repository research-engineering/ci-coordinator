import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ArchiveBrowser } from "../src/features/ciEconomics/ArchiveBrowser";
import { ArchiveRetention } from "../src/features/ciEconomics/ArchiveRetention";
import {
  archiveDetailPage,
  archivePage,
  archiveQuery,
  archiveRecord,
  retentionPreview,
} from "./archiveFixture";
import { controlPlaneSessionFixture } from "./fixture";
import { historyStatus } from "./historyFixture";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
const scope = { installationId: 1, repositoryId: 2, limit: 10 };
function props() {
  const status = historyStatus();
  return {
    scope,
    status: {
      ...status,
      installationId: 1,
      repositoryId: 2,
      snapshot:
        status.snapshot === null ? null : { ...status.snapshot, repositoryId: 2, generation: 3 },
    },
    session: controlPlaneSessionFixture({ roles: ["read", "audit", "configure"] }),
    onChanged: vi.fn(),
  };
}

test("records drill down to job evidence without mutation; inactive reads stop", async () => {
  const requests: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      requests.push(request);
      if (new URL(request.url).pathname.includes("/history/attempts/"))
        return Response.json(archiveDetailPage());
      return Response.json(
        archivePage(
          archiveQuery(new URL(request.url).pathname.endsWith("jobs") ? "jobs" : "records"),
        ),
      );
    }),
  );
  const input = props();
  const view = render(<ArchiveBrowser {...input} />);
  const select = await screen.findByRole("button", { name: /#101/ });
  expect(requests.some((request) => request.url.includes("/history/attempts/"))).toBe(false);
  await userEvent.click(select);
  await screen.findByText("Ruff");
  expect(await screen.findByText(/Step 1: success/)).toBeVisible();
  expect(requests.every((request) => request.method === "GET")).toBe(true);
  await userEvent.click(screen.getByRole("button", { name: "Manage detail retention" }));
  expect(screen.getByRole("region", { name: "Optional detail retention" })).toBeInTheDocument();
  const count = requests.length;
  view.rerender(<ArchiveBrowser {...input} active={false} />);
  await act(async () => {});
  expect(requests).toHaveLength(count);
});

function serveFilteredRecords() {
  const requests: URL[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (url.pathname.includes("/history/attempts/")) return Response.json(archiveDetailPage());
      if (url.pathname.endsWith("/jobs")) return Response.json(archivePage(archiveQuery("jobs")));
      requests.push(url);
      const workflow = url.searchParams.get("workflow_id");
      return Response.json(
        archivePage({
          ...archiveQuery(),
          createdFrom: url.searchParams.get("created_from"),
          createdThrough: url.searchParams.get("created_through"),
          workflowId: workflow === null ? null : Number(workflow),
        }),
      );
    }),
  );
  return requests;
}

test("the archive filter requests one workflow through the end of the last selected UTC day", async () => {
  const requests = serveFilteredRecords();
  render(<ArchiveBrowser {...props()} />);
  await screen.findByRole("button", { name: /#101/ });
  expect(Object.fromEntries(requests[0]?.searchParams ?? [])).toEqual({
    generation: "3",
    limit: "50",
  });
  for (const name of ["From (UTC)", "Through (UTC)"])
    fireEvent.change(screen.getByLabelText(name), { target: { value: "2026-09-10" } });
  await userEvent.type(screen.getByRole("spinbutton", { name: "Workflow ID" }), "17");
  await userEvent.click(screen.getByRole("button", { name: "Filter" }));
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(Object.fromEntries(requests[1]?.searchParams ?? [])).toEqual({
    generation: "3",
    limit: "50",
    created_from: "2026-09-10T00:00:00Z",
    created_through: "2026-09-10T23:59:59.999999Z",
    workflow_id: "17",
  });
  expect(await screen.findByRole("button", { name: /#101/ })).toBeVisible();
});

test.each(["run", "section"])(
  "the archive filter form shows the applied filter after returning from another %s",
  async (destination) => {
    const requests = serveFilteredRecords();
    const input = props();
    const view = render(<ArchiveBrowser {...input} />);
    await screen.findByRole("button", { name: /#101/ });
    async function leaveAndReturn() {
      if (destination === "run") {
        await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
        await userEvent.click(screen.getByRole("button", { name: "All retained runs" }));
      } else {
        view.rerender(<ArchiveBrowser {...input} active={false} />);
        view.rerender(<ArchiveBrowser {...input} active />);
      }
      await screen.findByRole("button", { name: /#101/ });
    }
    function expectFilter(from: string, through: string, workflow: number | null) {
      expect(screen.getByLabelText("From (UTC)")).toHaveValue(from);
      expect(screen.getByLabelText("Through (UTC)")).toHaveValue(through);
      expect(screen.getByLabelText("Workflow ID")).toHaveValue(workflow);
      expect(requests.at(-1)?.searchParams.get("workflow_id")).toBe(workflow?.toString() ?? null);
    }
    await leaveAndReturn();
    expectFilter("", "", null);

    fireEvent.change(screen.getByLabelText("From (UTC)"), { target: { value: "2026-09-09" } });
    fireEvent.change(screen.getByLabelText("Through (UTC)"), { target: { value: "2026-09-10" } });
    await userEvent.type(screen.getByLabelText("Workflow ID"), "17");
    await userEvent.click(screen.getByRole("button", { name: "Filter" }));
    await leaveAndReturn();
    expectFilter("2026-09-09", "2026-09-10", 17);

    fireEvent.change(screen.getByLabelText("From (UTC)"), { target: { value: "2026-09-11" } });
    await userEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Choose a valid date interval");
    await leaveAndReturn();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expectFilter("2026-09-09", "2026-09-10", 17);
  },
);

test.each([
  [
    "retained",
    "Numbered steps are retained but unavailable in a recognized format.",
    "Retention: retained through 12 Oct 2026, 10:00:00 UTC",
  ],
  ["not_imported", "Numbered steps were not imported for this attempt.", "Retention: not imported"],
  [
    "expired",
    "Numbered steps expired; retained statistics remain available.",
    "Retention: expired on 12 Oct 2026, 10:00:00 UTC",
  ],
] as const)("selected attempt shows honest nullable %s detail", async (state, message, label) => {
  const page = archiveDetailPage();
  page.detailPayload = null;
  page.detail =
    state === "not_imported"
      ? archiveRecord().detail
      : { ...page.detail, state, content: state === "expired" ? "expired" : "unavailable_format" };
  page.record.detail = page.detail;
  if (state === "expired") page.observedAt = "2026-10-12T10:00:00Z";
  await openDetail(page);
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.getByText(label)).toBeVisible();
});

async function openDetail(
  page: ReturnType<typeof archiveDetailPage>,
  jobs = archivePage(archiveQuery("jobs")),
) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.includes("/history/attempts/")) return Response.json(page);
      return Response.json(path.endsWith("/jobs") ? jobs : archivePage());
    }),
  );
  render(<ArchiveBrowser {...props()} />);
  await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
}

test.each([
  ["days", " before the planned expiry on 12 Oct 2026, 10:00:00 UTC"],
  ["forever", ""],
  ["disabled", ""],
] as const)(
  "details deleted early under %s retention are not called expired",
  async (mode, plan) => {
    const page = archiveDetailPage();
    page.detailPayload = null;
    page.detail = { ...page.detail, state: "expired", content: "expired" };
    if (mode !== "days") Object.assign(page.detail, { appliedPolicy: { mode }, expiresAt: null });
    page.record.detail = page.detail;
    page.observedAt = "2026-10-12T09:59:59.999999Z";
    await openDetail(page);
    expect(
      await screen.findByText("Numbered steps were deleted; retained statistics remain available."),
    ).toBeVisible();
    expect(screen.getByText(/^Retention:/)).toHaveTextContent(
      new RegExp(`^Retention: deleted by a retention change${plan}$`),
    );
  },
);

test.each([
  ["complete", 1, false, "complete; 1 of 1 job retained."],
  ["partial", 10, false, "partial; 1 of 10 jobs retained."],
  ["partial", null, false, "partial; 1 job retained, total at GitHub unknown."],
  ["conflict", 10, true, "conflicting; 1 of 10 jobs retained."],
  ["complete", 1, true, "conflicting; 1 of 1 job retained."],
] as const)(
  "an opened run with %s jobs of %s and conflict=%s states its job evidence",
  async (population, providerJobTotal, hasConflict, label) => {
    const jobs = archivePage(archiveQuery("jobs"));
    for (const record of jobs.records) {
      record.hasConflict = hasConflict;
      Object.assign(record.header, { population, providerJobTotal });
    }
    await openDetail(archiveDetailPage(), jobs);
    const run = screen.getByRole("region", { name: "Retained attempt" });
    expect(await within(run).findByText(/^Job evidence:/)).toHaveTextContent(
      `Job evidence: ${label}`,
    );
    expect(within(run).getByText("Ruff")).toBeVisible();
  },
);

test("late detail response is fenced after a scope replacement", async () => {
  const pending = Promise.withResolvers<Response>();
  let detailRequest: Request | undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.includes("/history/attempts/")) {
        detailRequest = request;
        return pending.promise;
      }
      return Response.json(
        path.endsWith("/jobs") ? archivePage(archiveQuery("jobs")) : archivePage(),
      );
    }),
  );
  const input = props();
  const view = render(<ArchiveBrowser {...input} />);
  await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
  await screen.findByText("Ruff");
  await waitFor(() => expect(detailRequest).toBeDefined());
  view.rerender(<ArchiveBrowser {...input} scope={{ ...scope, repositoryId: 9 }} />);
  expect(detailRequest?.signal.aborted).toBe(true);
  await act(async () => pending.resolve(Response.json(archiveDetailPage())));
  expect(screen.queryByText(/Step 1:/)).not.toBeInTheDocument();
});

test("unknown retention writes keep one operation and do not silently replay", async () => {
  const reviewed = retentionPreview();
  const commands: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (new URL(request.url).pathname.endsWith("preview")) return Response.json(reviewed);
      const command = (await request.json()) as { operationId: string };
      commands.push(command);
      if (commands.length === 1) throw new TypeError("lost reply");
      return Response.json({
        outcome: "replayed",
        operationId: command.operationId,
        dataRevision: 6,
        preview: reviewed.preview,
      });
    }),
  );
  const input = {
    page: archivePage(archiveQuery("jobs")),
    defaultRevision: 1,
    session: props().session,
    onChanged: vi.fn(),
    onClose: vi.fn(),
  };
  render(<ArchiveRetention {...input} />);
  await userEvent.click(screen.getByRole("button", { name: "Preview detail deletion" }));
  await userEvent.click(await screen.findByRole("button", { name: "Confirm reviewed change" }));
  await screen.findByText(/The result is unknown/);
  expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  expect(commands).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Confirm existing operation" }));
  await screen.findByText(/Retention change confirmed/);
  expect(commands).toHaveLength(2);
  expect(commands[0]).toEqual(commands[1]);
  expect(input.onChanged).toHaveBeenCalledTimes(1);
});

test("scope replacement cancels an obsolete archive request", async () => {
  const pending = Promise.withResolvers<Response>();
  const requests: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      requests.push(request);
      return pending.promise;
    }),
  );
  const input = props();
  const view = render(<ArchiveBrowser {...input} />);
  await waitFor(() => expect(requests).toHaveLength(1));
  view.rerender(<ArchiveBrowser {...input} scope={{ ...scope, repositoryId: 9 }} />);
  expect(requests[0]?.signal.aborted).toBe(true);
  await act(async () => pending.resolve(Response.json(archivePage())));
  expect(screen.queryByText(".github/workflows/fullcheck.yml")).not.toBeInTheDocument();
});
