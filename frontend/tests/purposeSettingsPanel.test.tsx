import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import type { PurposeSettingsCommand } from "../src/api/ciEconomics/purposeSettingsSchema";
import { PurposeSettingsPanel } from "../src/features/ciEconomics/PurposeSettingsPanel";
import { EconomicsConsole } from "./consoleSelectionHarness";
import { economicsSourcePage } from "./economicsConsoleFixture";
import { controlPlaneSessionFixture } from "./fixture";
import { historyStatus } from "./historyFixture";
import { purposeCommand, purposeQuery, purposeSnapshot } from "./purposeSettingsFixture";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function addRow() {
  await userEvent.click(await screen.findByText("Analytics settings", { selector: "summary" }));
  await userEvent.click(await screen.findByRole("button", { name: "Add mapping" }));
  await userEvent.type(screen.getByLabelText("Workflow ID 1"), "17");
  await userEvent.type(screen.getByLabelText("Exact job name 1"), "Ruff");
  await userEvent.click(screen.getByRole("checkbox", { name: "lint" }));
}

test("row editor validates, saves explicit categories and confirms the revision", async () => {
  const saved = vi.fn();
  let snapshot = purposeSnapshot();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method === "PUT") {
        const command = (await request.json()) as PurposeSettingsCommand;
        expect(command.entries).toEqual(purposeCommand().entries);
        snapshot = purposeSnapshot(command);
        return Response.json({ operationId: command.operationId, outcome: "committed", snapshot });
      }
      return Response.json({ outcome: "available", snapshot, unavailable: null });
    }),
  );
  render(
    <PurposeSettingsPanel
      query={purposeQuery}
      session={controlPlaneSessionFixture()}
      active
      onSaved={saved}
    />,
  );
  await addRow();
  await userEvent.click(screen.getByRole("button", { name: "Save analytics settings" }));
  await screen.findByText("Saved analytics settings, revision 1.");
  expect(saved).toHaveBeenCalledOnce();
  await waitFor(() => expect(screen.getByRole("button", { name: "Add mapping" })).toBeEnabled());
  await userEvent.click(screen.getByRole("button", { name: "Remove mapping 1" }));
  expect(screen.queryByLabelText("Exact job name 1")).not.toBeInTheDocument();
});

test.each(["lost", "ambiguous"])(
  "%s result retains identical operation across same-scope navigation",
  async (failure) => {
    const commands: PurposeSettingsCommand[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        const path = new URL(request.url).pathname;
        if (request.method === "PUT") {
          const command = (await request.json()) as PurposeSettingsCommand;
          commands.push(command);
          if (commands.length === 1) {
            if (failure === "lost") throw new TypeError("lost response");
            return new Response(
              JSON.stringify({
                operationId: command.operationId,
                outcome: "committed",
                snapshot: purposeSnapshot(command),
              }).replace('"repositoryId":1', '"repositoryId":2,"repositoryId":1'),
              { headers: { "content-type": "application/json" } },
            );
          }
          return Response.json({
            operationId: command.operationId,
            outcome: "replayed",
            snapshot: purposeSnapshot(command),
          });
        }
        if (path.endsWith("/history")) return Response.json(historyStatus());
        if (path.endsWith("/analytics/settings"))
          return Response.json({
            outcome: "available",
            snapshot: purposeSnapshot(),
            unavailable: null,
          });
        if (path.endsWith("/analytics"))
          return Response.json({
            outcome: "unavailable",
            report: null,
            unavailable: { reason: "purpose_mapping_unavailable" },
          });
        return Response.json(economicsSourcePage());
      }),
    );
    const session = controlPlaneSessionFixture();
    const props = { scope: { ...purposeQuery, limit: 10 }, session, authorityRevision: 1 };
    const rendered = render(<EconomicsConsole {...props} />);
    await userEvent.click(screen.getByRole("tab", { name: "Analytics" }));
    await addRow();
    await userEvent.click(screen.getByRole("button", { name: "Save analytics settings" }));
    await screen.findByText(/Save outcome unknown/);
    expect(screen.queryByText("Saved analytics settings, revision 1.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save analytics settings" })).toBeDisabled();
    await userEvent.click(screen.getByRole("tab", { name: "Registered runs" }));
    rendered.rerender(<EconomicsConsole {...props} active={false} />);
    rendered.rerender(<EconomicsConsole {...props} active />);
    await userEvent.click(screen.getByRole("tab", { name: "Analytics" }));
    const retry = await screen.findByRole("button", { name: "Retry same operation" });
    await waitFor(() => expect(retry).toBeEnabled());
    expect(screen.getByLabelText("Exact job name 1")).toBeDisabled();
    await userEvent.click(retry);
    await screen.findByText("Saved analytics settings, revision 1.");
    expect(commands).toHaveLength(2);
    expect(commands[1]).toEqual(commands[0]);
  },
);

/** One panel whose saves get the given replies in order; reads return `server.snapshot`. */
async function editSettings(
  ...replies: ((command: PurposeSettingsCommand) => Response | Promise<Response>)[]
) {
  const server = {
    snapshot: purposeSnapshot(),
    commands: [] as PurposeSettingsCommand[],
    saved: vi.fn(),
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method !== "PUT")
        return Response.json({
          outcome: "available",
          snapshot: server.snapshot,
          unavailable: null,
        });
      const command = (await request.json()) as PurposeSettingsCommand;
      server.commands.push(command);
      const reply = replies.shift();
      if (!reply) throw new Error("unexpected save");
      return reply(command);
    }),
  );
  render(
    <PurposeSettingsPanel
      query={purposeQuery}
      session={controlPlaneSessionFixture()}
      active
      onSaved={server.saved}
    />,
  );
  await addRow();
  return server;
}
const reply = (outcome: "committed" | "replayed") => (command: PurposeSettingsCommand) =>
  Response.json({
    operationId: command.operationId,
    outcome,
    snapshot: purposeSnapshot(command),
  });
const saveSettings = () =>
  userEvent.click(screen.getByRole("button", { name: "Save analytics settings" }));

test.each([
  ["unauthenticated", 401],
  ["forbidden", 403],
] as const)(
  "a typed %s refusal rejects a first save but not a save with an unknown outcome",
  async (error, status) => {
    const refuse = () => Response.json({ ok: false, error }, { status });
    await editSettings(refuse);
    await saveSettings();
    expect(await screen.findByText("Configuration access rejected.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry same operation" })).toBeNull();
    cleanup();

    const lost = () => Promise.reject(new TypeError("lost response"));
    const { commands } = await editSettings(lost, refuse, reply("replayed"));
    await saveSettings();
    await userEvent.click(await screen.findByRole("button", { name: "Retry same operation" }));
    await waitFor(() => expect(commands).toHaveLength(2));
    const retry = await screen.findByRole("button", { name: "Retry same operation" });
    expect(screen.getByText(/^Save outcome unknown/)).toBeVisible();
    expect(screen.queryByText("Configuration access rejected.")).toBeNull();
    expect(screen.getByLabelText("Exact job name 1")).toBeDisabled();
    await userEvent.click(retry);
    await screen.findByText("Saved analytics settings, revision 1.");
    expect(commands).toEqual([commands[0], commands[0], commands[0]]);
  },
);

test.each([
  ["before", -1, "Saved analytics settings, revision 1."],
  ["at", 0, "Save outcome unknown. Retry the same operation before editing."],
] as const)(
  "a save answered %s the session expiry reports only an outcome its session may confirm",
  async (_, offsetMs, message) => {
    vi.useFakeTimers({ toFake: ["Date"], now: Date.parse("2026-09-12T10:00:00Z") });
    const pending = Promise.withResolvers<void>();
    const { commands, saved } = await editSettings(async (command) => {
      await pending.promise;
      return reply("committed")(command);
    });
    await saveSettings();
    await waitFor(() => expect(commands).toHaveLength(1));
    vi.setSystemTime(Date.parse("2026-09-12T11:00:00Z") + offsetMs);
    await act(async () => pending.resolve());
    expect(await screen.findByText(message)).toBeVisible();
    expect(saved).toHaveBeenCalledTimes(offsetMs < 0 ? 1 : 0);
    if (offsetMs === 0)
      expect(screen.getByRole("button", { name: "Retry same operation" })).toBeDisabled();
  },
);

test("newer saved settings keep the draft and block saving until an explicit reload", async () => {
  const server = await editSettings(reply("committed"));
  expect(screen.getByRole("button", { name: "Save analytics settings" })).toBeEnabled();
  server.snapshot = purposeSnapshot({
    ...purposeCommand(),
    expectedRevision: 1,
    entries: [{ workflowId: 18, jobName: "Mypy", purposes: ["typecheck"] }],
  });
  await userEvent.click(screen.getByRole("button", { name: "Refresh evidence" }));
  expect(
    await screen.findByText("Newer settings are available. Your draft is unchanged."),
  ).toBeVisible();
  const job = () => screen.getByLabelText("Exact job name 1");
  await waitFor(() => expect(job()).toBeEnabled());
  expect(job()).toHaveValue("Ruff");
  expect(screen.getByRole("button", { name: "Save analytics settings" })).toBeDisabled();
  await userEvent.type(job(), "{Enter}");
  expect(server.commands).toHaveLength(0);

  await userEvent.click(screen.getByRole("button", { name: "Reload saved settings" }));
  expect(screen.queryByText(/^Newer settings are available/)).toBeNull();
  expect(job()).toHaveValue("Mypy");
  await userEvent.click(screen.getByRole("checkbox", { name: "lint" }));
  await saveSettings();
  await waitFor(() => expect(server.commands).toHaveLength(1));
  expect(server.commands[0]?.expectedRevision).toBe(2);
  await screen.findByText("Saved analytics settings, revision 3.");
});

test("read-only administrator cannot save and duplicate mapping remains invalid", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({ outcome: "available", snapshot: purposeSnapshot(), unavailable: null }),
    ),
  );
  const view = render(
    <PurposeSettingsPanel
      query={purposeQuery}
      session={controlPlaneSessionFixture({ roles: ["audit"] })}
      active
      onSaved={vi.fn()}
    />,
  );
  await userEvent.click(screen.getByText("Analytics settings", { selector: "summary" }));
  expect(await screen.findByRole("button", { name: "Save analytics settings" })).toBeDisabled();
  view.unmount();
  render(
    <PurposeSettingsPanel
      query={purposeQuery}
      session={controlPlaneSessionFixture()}
      active
      onSaved={vi.fn()}
    />,
  );
  await addRow();
  await userEvent.click(screen.getByRole("button", { name: "Add mapping" }));
  await userEvent.type(screen.getByLabelText("Workflow ID 2"), "17");
  await userEvent.type(screen.getByLabelText("Exact job name 2"), "Ruff");
  await userEvent.click(
    within(screen.getByRole("group", { name: "Categories 2" })).getByRole("checkbox", {
      name: "test",
    }),
  );
  expect(screen.getByRole("button", { name: "Save analytics settings" })).toBeDisabled();
  expect(screen.getByRole("alert")).toHaveTextContent("Duplicate workflow/job pairs");
});

test("a mapping admits only a plain positive workflow ID", async () => {
  await editSettings();
  const workflow = screen.getByLabelText("Workflow ID 1");
  const save = screen.getByRole("button", { name: "Save analytics settings" });
  for (const [admitted, values] of [
    [true, ["17", "9007199254740991"]],
    [false, ["", " ", "0", "1e3", "0x11", "+17", "-17", "17.0", "017", " 17", "9007199254740992"]],
  ] as const)
    for (const value of values) {
      fireEvent.change(workflow, { target: { value } });
      expect(save.hasAttribute("disabled"), JSON.stringify(value)).toBe(!admitted);
      expect(screen.queryAllByText(/needs a positive workflow ID/)).toHaveLength(admitted ? 0 : 1);
    }
});

test("scope and session changes discard the old unknown command", async () => {
  const commands: PurposeSettingsCommand[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method === "PUT") {
        commands.push((await request.json()) as PurposeSettingsCommand);
        throw new TypeError("lost response");
      }
      const repositoryId = new URL(request.url).pathname.includes("/1/2/") ? 2 : 1;
      return Response.json({
        outcome: "available",
        snapshot: { ...purposeSnapshot(), repositoryId },
        unavailable: null,
      });
    }),
  );
  const session = controlPlaneSessionFixture({ roles: ["audit", "configure"] });
  const view = render(
    <PurposeSettingsPanel query={purposeQuery} session={session} active onSaved={vi.fn()} />,
  );
  await addRow();
  await userEvent.click(screen.getByRole("button", { name: "Save analytics settings" }));
  await screen.findByText(/Save outcome unknown/);
  view.rerender(
    <PurposeSettingsPanel
      query={{ ...purposeQuery, repositoryId: 2 }}
      session={session}
      active
      onSaved={vi.fn()}
    />,
  );
  await userEvent.click(screen.getByText("Analytics settings", { selector: "summary" }));
  expect(await screen.findByRole("button", { name: "Add mapping" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Retry same operation" })).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Exact job name 1")).not.toBeInTheDocument();
  view.rerender(
    <PurposeSettingsPanel
      query={purposeQuery}
      session={{
        ...session,
        user: { ...session.user, actorId: `keycloak-human:v1:${"b".repeat(64)}` },
      }}
      active
      onSaved={vi.fn()}
    />,
  );
  await userEvent.click(screen.getByText("Analytics settings", { selector: "summary" }));
  expect(await screen.findByRole("button", { name: "Add mapping" })).toBeEnabled();
  expect(commands).toHaveLength(1);
});
