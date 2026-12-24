import { webcrypto } from "node:crypto";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { HistoryCommand } from "../src/api/ciEconomics/historySchema";
import { HistoryPanel } from "../src/features/ciEconomics/HistoryPanel";
import { archiveDetailPage, archivePage, archiveQuery } from "./archiveFixture";
import { controlPlaneSessionFixture } from "./fixture";
import {
  historyConfiguration,
  historyDataset,
  historyMutation,
  historyStatus,
} from "./historyFixture";
import { observationWorkflows } from "./observationFixture";

beforeEach(() => {
  vi.stubGlobal("crypto", webcrypto);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
});
afterEach(() => vi.unstubAllGlobals());

const scope = { installationId: 1, repositoryId: 2, limit: 10 };
const session = controlPlaneSessionFixture({ roles: ["read", "audit", "configure"] });

function serveHistory(
  save: (command: HistoryCommand) => Promise<Response>,
  configuration = historyConfiguration(),
) {
  const dataset = { ...historyDataset(configuration), repositoryId: 2, generation: 3 };
  const server = { snapshot: dataset, statusReads: 0, catalogReads: [] as Request[] };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method === "POST") return save(await request.json());
      const path = new URL(request.url).pathname;
      if (path.endsWith("/history")) {
        server.statusReads += 1;
        return Response.json(historyStatus(server.snapshot));
      }
      if (path.endsWith("/workflows")) {
        server.catalogReads.push(request);
        return Response.json({ ...observationWorkflows(), repositoryId: 2 });
      }
      if (path.endsWith("/detail")) return Response.json(archiveDetailPage());
      return Response.json(archivePage(archiveQuery(path.endsWith("/jobs") ? "jobs" : "records")));
    }),
  );
  return server;
}
const view = (name: string) => screen.findByRole("radio", { name });

test.each([
  ["committed", null, "Configuration saved as revision 2."],
  ["revision_conflict", /were not saved/, "Configuration or operation identity changed."],
  ["forbidden", /were not saved/, "Configuration access was rejected."],
  ["lost", /is unknown whether/, "Save outcome unknown."],
] as const)(
  "a %s save response leaves the operator at the run opened meanwhile",
  async (outcome, notice, message) => {
    const response = Promise.withResolvers<void>();
    const server = serveHistory(async (command) => {
      await response.promise;
      if (outcome === "lost") throw new TypeError("offline");
      if (outcome === "forbidden")
        return Response.json({ ok: false, error: "forbidden" }, { status: 403 });
      const result = historyMutation(command);
      if (outcome !== "committed")
        return Response.json({ ...result, outcome, snapshot: null }, { status: 409 });
      server.snapshot = {
        ...server.snapshot,
        state: "paused",
        configurationRevision: 2,
        configuration: command.configuration,
      };
      return Response.json({ ...result, snapshot: server.snapshot });
    });
    render(<HistoryPanel scope={scope} session={session} />);
    await userEvent.click(await view("Collection settings"));
    await userEvent.click(screen.getByRole("checkbox", { name: "Collection enabled" }));
    await userEvent.click(screen.getByRole("button", { name: "Save history" }));
    await userEvent.click(await view("Retained runs"));
    await userEvent.click(await screen.findByRole("button", { name: /#101/ }));
    const run = await screen.findByRole("region", { name: "Retained attempt" });
    await within(run).findByText("Ruff");

    await act(async () => response.resolve());
    if (notice) expect(await screen.findByText(notice)).toBeVisible();
    else await waitFor(() => expect(server.statusReads).toBe(2));
    expect(await view("Retained runs")).toBeChecked();
    expect(run).toBeVisible();
    expect(screen.queryAllByText(/Open Collection settings/)).toHaveLength(notice ? 1 : 0);

    await userEvent.click(await view("Collection settings"));
    expect(screen.getByText(new RegExp(`^${message}`))).toBeVisible();
    expect(screen.queryByText(/Open Collection settings/)).not.toBeInTheDocument();
  },
);

test("the provider workflow list is read only for the collection settings", async () => {
  const { catalogReads } = serveHistory(() => Promise.reject(new Error("unexpected write")), {
    ...historyConfiguration(),
    workflowIds: [101],
  });
  render(<HistoryPanel scope={scope} session={session} />);
  await screen.findByRole("button", { name: /#101/ });
  await userEvent.click(await view("Collection gaps"));
  await screen.findByRole("region", { name: "Collection gaps" });
  expect(catalogReads).toHaveLength(0);

  await userEvent.click(await view("Collection settings"));
  expect(await screen.findByRole("checkbox", { name: /Full Check/ })).toBeChecked();
  expect(catalogReads).toHaveLength(1);

  await userEvent.click(await view("Retained runs"));
  await userEvent.click(await view("Collection settings"));
  expect(screen.getByRole("checkbox", { name: /Full Check/ })).toBeVisible();
  expect(catalogReads).toHaveLength(1);
});
