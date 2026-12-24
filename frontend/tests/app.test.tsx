import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../src/App";
import { shortIdentity } from "../src/domain/format";
import { ciEconomicsAttemptPageFixture } from "./ciEconomicsFixture";
import { economicsSourcePage } from "./economicsConsoleFixture";
import {
  configActivationFixture,
  controlPlaneSessionFixture,
  installationCatalogFixture,
  installationFixture,
  repositoryFixture,
  repositoryPageFixture,
  workbenchFixture,
  workflowDiscoveryFixture,
} from "./fixture";
import {
  governanceBaselineApprovalFixture,
  governanceBaselineRecordFixture,
} from "./governanceBaselineFixture";
import {
  governanceComparisonFixture,
  unbaselinedGovernanceComparisonFixture,
} from "./governanceComparisonFixture";
import { historyStatus } from "./historyFixture";

afterEach(() => {
  sessionStorage.clear();
  history.replaceState(null, "", "/workbench");
  vi.unstubAllGlobals();
});

function renderApp(handler: (request: Request) => Promise<Response> = admittedResponse) {
  vi.stubGlobal("fetch", vi.fn(handler));
  return render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}

test("keeps authenticated account actions in the sidebar across navigation modes", async () => {
  renderApp((request) =>
    requestUrl(request).pathname === "/api/v1/auth/session"
      ? Promise.resolve(Response.json(controlPlaneSessionFixture()))
      : admittedResponse(request),
  );
  const account = screen.getByRole("region", { name: "Administrator account" });
  expect(await within(account).findByRole("button", { name: "Sign out" })).toBeVisible();
  expect(account.closest("aside")).not.toBeNull();
  expect(account.closest("header")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Expand sidebar" }));
  expect(within(account).getByRole("button", { name: "Sign out" })).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }));
  expect(within(account).getByRole("button", { name: "Sign out" })).toBeVisible();
});

test("paginates organizations without carrying repository authority across pages", async () => {
  const user = userEvent.setup();
  const other = installationFixture({
    installationId: 2,
    accountId: 202,
    accountLogin: "another-org",
  });
  renderApp(async (request) => {
    const url = requestUrl(request);
    if (url.pathname === "/api/v1/workbench/installations") {
      const page = Number(url.searchParams.get("page"));
      return Response.json(
        installationCatalogFixture({
          page,
          hasNextPage: page === 1,
          installations: page === 1 ? [installationFixture()] : [other],
        }),
      );
    }
    if (url.pathname === "/api/v1/workbench/installations/2/repositories") {
      return Response.json(
        repositoryPageFixture({
          installation: other,
          repositories: [
            repositoryFixture({
              scope: { installationId: 2, repositoryId: 22 },
              ownerId: 202,
              ownerLogin: "another-org",
              name: "sample-service",
              fullName: "another-org/sample-service",
              workbenchAuthorized: false,
            }),
          ],
        }),
      );
    }
    return admittedResponse(request);
  });
  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Next organization page" }));
  expect(await screen.findByText("sample-service")).toBeVisible();
  expect(screen.queryByText("ci-coordinator")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /^Open / })).toBeDisabled();
  await user.click(screen.getByText("Restricted by deployment policy"));
  expect(screen.getByText("2:22")).toBeVisible();
  expect(screen.getByRole("link", { name: "Repository access configuration" })).toHaveAttribute(
    "href",
    "https://github.com/research-engineering/ci-coordinator/blob/master/docs/how-to/discover-installed-organizations.md",
  );
  expect(screen.getByRole("button", { name: "Next organization page" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Previous organization page" }));
  expect(await screen.findByText("ci-coordinator")).toBeVisible();
});

test("discovers the organization and repository before opening exact evidence", async () => {
  const user = userEvent.setup();
  renderApp();

  expect(await screen.findByRole("option", { name: "example-org" })).toBeVisible();
  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  expect(screen.getByRole("spinbutton", { name: "Installation", hidden: true })).not.toBeVisible();
  await user.click(screen.getByRole("button", { name: /^Open / }));

  expect(await screen.findByText("Ledger revision")).toBeVisible();
  expect(screen.getByText("No plans in this snapshot.")).toBeVisible();
  expect(screen.getByText("valid")).toBeVisible();
  expect(
    within(screen.getByRole("complementary")).getByText("example-org/ci-coordinator"),
  ).toBeVisible();
});

function pageHeader() {
  const header = screen.getByRole("heading", { level: 1 }).closest("header");
  if (!header) throw new Error("page header is missing");
  return within(header);
}

test("every repository page names its repository outside the sidebar", async () => {
  renderApp();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /^Open / }));
  for (const name of ["Overview", "Configuration", "CI economics", "Governance"]) {
    await user.click(screen.getByRole("link", { name }));
    expect(pageHeader().getByText("example-org/ci-coordinator")).toBeVisible();
    expect(pageHeader().getByText("Repository 1, installation 1")).toBeVisible();
    expect(document.title).toBe(`${name} | example-org/ci-coordinator | CI Coordinator`);
  }
  await user.click(screen.getByRole("link", { name: "Repositories" }));
  expect(pageHeader().queryByText("example-org/ci-coordinator")).not.toBeInTheDocument();
  expect(document.title).toBe("Repositories | CI Coordinator");
});

test("a direct repository link is named by its exact ids", async () => {
  history.replaceState(
    null,
    "",
    "/workbench?installationId=7&repositoryId=31&limit=10&view=configuration",
  );
  renderApp(async () => Response.json({ ok: false, error: "unavailable" }, { status: 503 }));
  await screen.findByText("Session service unavailable");
  expect(pageHeader().getByText("Repository 31, installation 7")).toBeVisible();
  expect(document.title).toBe("Configuration | Repository 31 | CI Coordinator");
});

async function followLocation(href: string) {
  await act(async () => {
    history.pushState(null, "", href);
    dispatchEvent(new PopStateEvent("popstate"));
  });
}

test("another repository inherits no draft, name or creation date of the previous one", async () => {
  const requests: Request[] = [];
  renderApp(async (request) => {
    requests.push(request);
    const path = requestUrl(request).pathname;
    const repositoryId = path.includes("/repositories/1/2") ? 2 : 1;
    if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
    if (path.endsWith("/history"))
      return Response.json({ ...historyStatus(null), installationId: 1, repositoryId });
    if (repositoryId === 1) return admittedResponse(request);
    if (path.endsWith("/1/2"))
      return Response.json(workbenchFixture({ scope: { installationId: 1, repositoryId } }));
    return Response.json({ ok: false, error: "not_found" }, { status: 404 });
  });
  const creationDate = () =>
    screen.queryByRole("button", { name: "Use repository creation date (2020-01-01)" });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  expect(screen.getAllByText("example-org/ci-coordinator")).toHaveLength(2);
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  await userEvent.click(await screen.findByRole("textbox", { name: "Revision" }));
  await userEvent.paste("a".repeat(40));
  await userEvent.click(screen.getByRole("button", { name: "Scan" }));
  await userEvent.click(screen.getByRole("link", { name: "CI economics" }));
  await userEvent.click(screen.getByRole("tab", { name: "History" }));
  await waitFor(() => expect(creationDate()).toBeVisible());

  const next = "/workbench?installationId=1&repositoryId=2&limit=10";
  await followLocation(`${next}&view=economics&economicsTab=history`);
  expect(await screen.findByLabelText("Import runs created since (UTC)")).toBeVisible();
  expect(creationDate()).not.toBeInTheDocument();
  expect(pageHeader().getByText("Repository 2, installation 1")).toBeVisible();
  expect(screen.queryByText("example-org/ci-coordinator")).not.toBeInTheDocument();
  await followLocation(`${next}&view=workflows`);
  expect(await screen.findByRole("textbox", { name: "Revision" })).toHaveValue("");
  const scans = requests.filter(({ url }) => url.includes("/1/2/workflow-discovery"));
  expect(scans.length).toBeGreaterThan(0);
  expect(scans.every(({ url }) => !new URL(url).search)).toBe(true);
});

test.each([
  ["/workbench", "/workbench?installationId=1&repositoryId=1&limit=10&view=audit"],
  [
    "/workbench?installationId=1&repositoryId=1&limit=10&view=configuration",
    "/workbench?installationId=1&repositoryId=1&limit=10&view=configuration",
  ],
])(
  "the destination kept for sign-in applies only without an explicit one: %s",
  async (href, adopted) => {
    sessionStorage.setItem(
      "ci-coordinator.session-return.v1",
      JSON.stringify({
        version: 1,
        attemptedAt: Date.now(),
        returnTo: "/workbench?installationId=1&repositoryId=1&limit=10&view=audit",
        interrupted: true,
      }),
    );
    history.replaceState(null, "", href);
    renderApp((request) =>
      requestUrl(request).pathname === "/api/v1/auth/session"
        ? Promise.resolve(Response.json(controlPlaneSessionFixture()))
        : admittedResponse(request),
    );
    expect(await screen.findByText(/Session access was interrupted/)).toBeVisible();
    expect(`${location.pathname}${location.search}`).toBe(adopted);
  },
);

test("scans the selected repository and discloses evidence before policy source", async () => {
  const user = userEvent.setup();
  renderApp();
  await user.click(await screen.findByRole("button", { name: /^Open / }));
  await user.click(screen.getByRole("link", { name: "Workflows" }));

  expect(await screen.findByRole("heading", { name: "Workflow discovery" })).toBeVisible();
  expect(await screen.findByText("Observe-only policy admitted")).toBeVisible();
  expect(
    screen.getByText(/rules, expected signals and time windows are not evaluated yet/u),
  ).toBeVisible();
  expect(screen.getByText("job.permissions.effective")).toBeVisible();
  expect(
    screen.queryByText("Static syntax does not prove runtime behavior."),
  ).not.toBeInTheDocument();
  await user.click(screen.getByText("Authority boundaries"));
  expect(screen.getByText("proposal is not active policy")).toBeVisible();
});

test("only visited tasks load and same-scope navigation preserves discovery input", async () => {
  const requests: Request[] = [];
  renderApp(async (request) => {
    requests.push(request);
    return admittedResponse(request);
  });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await screen.findByText("Ledger revision");
  expect(
    requests.some((request) =>
      /workflow-discovery|governance-comparison|\/economics\//.test(request.url),
    ),
  ).toBe(false);
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  await screen.findByText("Observe-only policy admitted");
  const reads = requests.length;
  await userEvent.type(screen.getByRole("textbox", { name: "Revision" }), "draft-revision");
  await userEvent.click(screen.getByRole("link", { name: "Overview" }));
  expect(screen.queryByRole("textbox", { name: "Revision" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("tab", { name: "Configuration" }));
  expect(screen.getByText("No configuration epochs in this snapshot.")).toBeVisible();
  expect(screen.queryByText("No plans in this snapshot.")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  expect(screen.getByRole("textbox", { name: "Revision" })).toHaveValue("draft-revision");
  expect(requests).toHaveLength(reads);
  expect(requests.every((request) => request.method === "GET")).toBe(true);
});

test.each([
  [
    "Workflows",
    "/api/v1/workbench/repositories/1/1/workflow-discovery",
    "Observe-only policy admitted",
  ],
  ["CI economics", "/api/v2/economics/repositories/1/1/sources", "No retained runs."],
  [
    "Governance",
    "/api/v1/workbench/repositories/1/1/governance-comparison",
    "Authentication required",
  ],
] as const)(
  "first visit to %s reaches its scoped reader and content",
  async (view, path, content) => {
    const requests: Request[] = [];
    renderApp(async (request) => {
      requests.push(request);
      return admittedResponse(request);
    });
    await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
    await screen.findByText("Ledger revision");
    expect(requests.some((request) => requestUrl(request).pathname === path)).toBe(false);
    await userEvent.click(screen.getByRole("link", { name: view }));
    expect(await screen.findByText(content)).toBeVisible();
    expect(requests.some((request) => requestUrl(request).pathname === path)).toBe(true);
    expect(requests.every((request) => request.method === "GET")).toBe(true);
  },
);

test.each(["logout", "expiry"] as const)(
  "%s discards hidden drafts and fences a pending approval after navigation",
  async (exit) => {
    const now = Date.now();
    const clock = vi.spyOn(Date, "now").mockReturnValue(now);
    const timers = vi.spyOn(globalThis, "setTimeout");
    const pending = Promise.withResolvers<Response>();
    const mutations: Request[] = [];
    let response: Response | undefined;
    let authorized = true;
    try {
      renderApp(async (request) => {
        const path = requestUrl(request).pathname;
        if (path === "/api/v1/auth/session") {
          if (!authorized)
            return Response.json({ ok: false, error: "unauthenticated" }, { status: 401 });
          return Response.json(
            controlPlaneSessionFixture({ expiresAt: new Date(now + 60_000).toISOString() }),
          );
        }
        if (path === "/api/v1/auth/keycloak/logout") {
          authorized = false;
          return Response.json({ ok: false, error: "unauthenticated" }, { status: 401 });
        }
        if (path === "/api/v1/workbench/repositories/1/1/governance-comparison" && authorized) {
          return Response.json(unbaselinedGovernanceComparisonFixture());
        }
        if (path === "/api/v1/workbench/repositories/1/1/governance-baselines") {
          mutations.push(request);
          const command = await request.clone().json();
          response = Response.json(
            governanceBaselineApprovalFixture({
              baseline: {
                ...governanceBaselineApprovalFixture().baseline,
                operationId: command.operationId,
              },
              requestOperationId: command.operationId,
            }),
            { status: 201 },
          );
          return pending.promise;
        }
        return admittedResponse(request);
      });
      await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
      await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
      await screen.findByText("Observe-only policy admitted");
      await userEvent.type(screen.getByRole("textbox", { name: "Revision" }), "hidden-draft");
      await userEvent.click(screen.getByRole("link", { name: "Governance" }));
      await userEvent.type(
        await screen.findByRole("textbox", { name: "Approval reason" }),
        "Adopt governance",
      );
      await userEvent.click(screen.getByRole("button", { name: "Approve baseline" }));
      await waitFor(() => expect(response).toBeDefined());
      for (const name of ["Collapse sidebar", "Expand sidebar"]) {
        await userEvent.click(screen.getByRole("button", { name }));
        expect(screen.getByRole("textbox", { name: "Approval reason" })).toHaveValue(
          "Adopt governance",
        );
        expect(screen.getByRole("button", { name: "Approving" })).toBeDisabled();
        expect(screen.getByDisplayValue("hidden-draft")).not.toBeVisible();
        expect(mutations).toHaveLength(1);
        expect(mutations[0]?.signal.aborted).toBe(false);
      }
      await userEvent.click(screen.getByRole("link", { name: "Overview" }));
      expect(mutations[0]?.signal.aborted).toBe(false);
      await userEvent.click(screen.getByRole("link", { name: "Governance" }));
      expect(screen.getByRole("button", { name: "Approving" })).toBeDisabled();
      expect(screen.getByRole("textbox", { name: "Approval reason" })).toHaveValue(
        "Adopt governance",
      );
      expect(mutations).toHaveLength(1);
      await userEvent.click(screen.getByRole("link", { name: "Overview" }));
      if (exit === "logout") {
        await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
      } else {
        sessionStorage.setItem(
          "ci-coordinator.session-return.v1",
          JSON.stringify({ version: 1, attemptedAt: now, returnTo: null }),
        );
        const callback = timers.mock.calls.findLast(([, delay]) => delay === 60_000)?.[0];
        if (typeof callback !== "function")
          throw new TypeError("session expiry timer was not installed");
        authorized = false;
        clock.mockReturnValue(now + 62_000);
        await act(async () => callback());
      }
      await waitFor(() => expect(mutations[0]?.signal.aborted).toBe(true));
      await act(async () => {
        if (!response) throw new TypeError("pending approval response was not prepared");
        pending.resolve(response);
      });
      expect(screen.queryByDisplayValue("hidden-draft")).not.toBeInTheDocument();
      expect(screen.queryByDisplayValue("Adopt governance")).not.toBeInTheDocument();
      expect(screen.queryByText("Expected governance state approved")).not.toBeInTheDocument();
      await userEvent.click(screen.getByRole("link", { name: "Governance" }));
      expect(await screen.findByText("Authentication required")).toBeVisible();
      expect(screen.queryByRole("button", { name: "Approve baseline" })).not.toBeInTheDocument();
      expect(screen.queryByText("Expected governance state approved")).not.toBeInTheDocument();
      expect(mutations).toHaveLength(1);
    } finally {
      timers.mockRestore();
      clock.mockRestore();
    }
  },
);

test.each([
  "installationId=0&repositoryId=1&limit=10",
  "installationId=1&repositoryId=1&repositoryId=2&limit=10",
  "installationId=1&repositoryId=1",
])("invalid URL scope does not become a repository read: %s", async (coordinates) => {
  history.replaceState(null, "", `/workbench?${coordinates}&view=workflows`);
  const requests: Request[] = [];
  renderApp(async (request) => {
    requests.push(request);
    return admittedResponse(request);
  });
  await screen.findByText("ci-coordinator");
  expect(
    requests.some((request) =>
      requestUrl(request).pathname.startsWith("/api/v1/workbench/repositories/"),
    ),
  ).toBe(false);
  expect(screen.queryByRole("link", { name: "Workflows" })).not.toBeInTheDocument();
});

test("catalog filtering survives visiting and leaving the selected repository", async () => {
  renderApp();
  await screen.findByText("ci-coordinator");
  const search = screen.getByRole("searchbox", { name: "Search loaded page" });
  await userEvent.type(search, "coordinator");
  await userEvent.click(screen.getByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Repositories" }));
  expect(screen.getByRole("searchbox", { name: "Search loaded page" })).toHaveValue("coordinator");
  expect(screen.getByRole("button", { name: /^Open / })).toBeVisible();
});

test("sidebar defaults follow the task without changing catalog or workspace state", async () => {
  renderApp();
  const open = await screen.findByRole("button", { name: /^Open / });
  expect(screen.getByRole("button", { name: "Expand sidebar" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  await userEvent.click(open);
  expect(await screen.findByText("Ledger revision")).toBeVisible();
  expect(screen.getByRole("button", { name: "Collapse sidebar" })).toHaveAttribute(
    "aria-expanded",
    "true",
  );
  await userEvent.click(screen.getByRole("link", { name: "Repositories" }));
  expect(screen.getByRole("button", { name: "Expand sidebar" })).toBeVisible();
});

test.each([true, false])(
  "explicit compact preference %s survives navigation without effects",
  async (compact) => {
    const requests: Request[] = [];
    renderApp(async (request) => {
      requests.push(request);
      return admittedResponse(request);
    });
    await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
    await screen.findByText("Ledger revision");
    const before = requests.length;
    const url = location.href;
    await userEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }));
    if (!compact) await userEvent.click(screen.getByRole("button", { name: "Expand sidebar" }));
    expect(requests).toHaveLength(before);
    expect(location.href).toBe(url);
    expect(screen.getByText("Ledger revision")).toBeVisible();
    const action = compact ? "Expand sidebar" : "Collapse sidebar";
    await userEvent.click(screen.getByRole("link", { name: "Repositories" }));
    expect(screen.getByRole("button", { name: action })).toHaveAttribute(
      "aria-expanded",
      String(!compact),
    );
    await userEvent.click(screen.getByRole("button", { name: /^Open / }));
    expect(screen.getByRole("button", { name: action })).toHaveAttribute(
      "aria-expanded",
      String(!compact),
    );
    expect(screen.getByRole("link", { name: "Overview" })).toHaveAttribute("aria-current", "page");
  },
);

test.each([false, true])(
  "shows ruleset-only governance without claiming branch protection (empty=%s)",
  async (empty) => {
    const user = userEvent.setup();
    const evidence = unbaselinedGovernanceComparisonFixture();
    const body = empty
      ? {
          ...evidence,
          observation: {
            ...evidence.observation,
            rules: [],
            stateDigest: "9bfb0fcc7a8ffb40f6cdb25aaa6fcf30e405a066579ae47efc128ea8ccddb8d1",
          },
        }
      : evidence;
    renderApp(async (request) => {
      const path = requestUrl(request).pathname;
      if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
      if (path === "/api/v1/workbench/repositories/1/1/governance-comparison") {
        return Response.json(body);
      }
      return admittedResponse(request);
    });
    await user.click(await screen.findByRole("button", { name: /^Open / }));
    await user.click(screen.getByRole("link", { name: "Governance" }));

    expect(await screen.findByRole("heading", { name: "Effective governance" })).toBeVisible();
    expect(await screen.findByText("Observation only")).toBeVisible();
    expect(screen.getByText("Best effort")).toBeVisible();
    expect(screen.getByText("Active ruleset rules").nextElementSibling).toHaveTextContent(
      empty ? /^0$/ : /^1$/,
    );
    expect(screen.getByText("Classic branch protection").nextElementSibling).toHaveTextContent(
      /^Not observed$/,
    );
    const { stateDigest } = body.observation;
    await user.click(screen.getByLabelText(`Inspect identifier ${shortIdentity(stateDigest)}`));
    expect(screen.getByText(stateDigest)).toBeVisible();
    if (empty) {
      expect(screen.getByText("No active ruleset rules reported")).toBeVisible();
      expect(screen.getByText("Branch protection remains unverified.")).toBeVisible();
      expect(screen.queryByText("required_status_checks")).not.toBeInTheDocument();
    } else {
      expect(screen.getByText("required_status_checks")).toBeVisible();
      expect(screen.getByText("Canonical provider rule")).not.toBeVisible();
      await user.click(screen.getByText("required_status_checks"));
      expect(screen.getByText("Canonical provider rule")).toBeVisible();
    }
    expect(screen.getByText("No approved baseline")).toBeVisible();
    expect(screen.getByText("unbaselined")).toBeVisible();
    expect(screen.queryByRole("button", { name: /compliance|enforce/i })).not.toBeInTheDocument();
  },
);

test("binds an approved governance receipt to the current authority revision", async () => {
  const requests: Request[] = [];
  let retainedOperationId: string | undefined;
  renderApp(async (request) => {
    requests.push(request);
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
    if (path === "/api/v1/workbench/repositories/1/1/governance-comparison") {
      if (!retainedOperationId) {
        return Response.json(unbaselinedGovernanceComparisonFixture());
      }
      return Response.json(
        governanceComparisonFixture({
          baseline: governanceBaselineRecordFixture({
            operationId: retainedOperationId,
          }),
        }),
      );
    }
    if (path === "/api/v1/workbench/repositories/1/1/governance-baselines") {
      const command = await request.clone().json();
      retainedOperationId = command.operationId;
      return Response.json(
        governanceBaselineApprovalFixture({
          baseline: {
            ...governanceBaselineApprovalFixture().baseline,
            operationId: command.operationId,
          },
          requestOperationId: command.operationId,
        }),
        { status: 201 },
      );
    }
    if (path === "/api/v1/auth/keycloak/logout") {
      return Response.json({ ok: true, redirectUrl: "/workbench" });
    }
    return admittedResponse(request);
  });

  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  await userEvent.type(
    await screen.findByRole("textbox", { name: "Approval reason" }),
    "Adopt repository governance",
  );
  await userEvent.click(screen.getByRole("button", { name: "Approve baseline" }));

  expect(await screen.findByText("Expected governance state approved")).toBeVisible();
  expect(await screen.findByText("Approved expected state")).toBeVisible();
  expect(screen.queryByText(/compliant/i)).not.toBeInTheDocument();
  const mutation = requests.find(
    (request) =>
      request.method === "POST" && requestUrl(request).pathname.endsWith("governance-baselines"),
  );
  expect(mutation?.headers.get("x-csrf-token")).toBe("c".repeat(43));
  await expect(mutation?.clone().json()).resolves.toMatchObject({
    expectedActive: null,
    expectedStateDigest: "84e824c649cc36e3ec99cb36c0b37181e7b5fe6e0ed38e4b66bc5b016c821cb7",
    reason: "Adopt repository governance",
  });

  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  expect(
    await screen.findByText("Administrator session required for baseline approval"),
  ).toBeVisible();
  expect(screen.queryByText("Expected governance state approved")).not.toBeInTheDocument();
});

test("re-reads the active baseline after an historical operation replay", async () => {
  let mutationCompleted = false;
  let postMutationReads = 0;
  const predecessor = governanceBaselineRecordFixture();
  const active = governanceBaselineRecordFixture({
    approvedAt: "2026-07-26T12:01:01Z",
    auditEventId: `audit_${"d".repeat(32)}`,
    operationId: "22222222-2222-4222-8222-222222222222",
    pointer: {
      baselineId: `governance-baseline:${"e".repeat(64)}`,
      stateDigest: predecessor.pointer.stateDigest,
      version: 2,
    },
    supersedes: predecessor.pointer,
  });
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
    if (path === "/api/v1/workbench/repositories/1/1/governance-comparison") {
      if (mutationCompleted) postMutationReads += 1;
      return Response.json(
        mutationCompleted
          ? governanceComparisonFixture({ baseline: active })
          : unbaselinedGovernanceComparisonFixture(),
      );
    }
    if (path === "/api/v1/workbench/repositories/1/1/governance-baselines") {
      const command = await request.clone().json();
      mutationCompleted = true;
      return Response.json(
        governanceBaselineApprovalFixture({
          baseline: { ...predecessor, operationId: command.operationId },
          requestOperationId: command.operationId,
          state: "duplicate",
        }),
      );
    }
    return admittedResponse(request);
  });

  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  await userEvent.type(
    await screen.findByRole("textbox", { name: "Approval reason" }),
    "Adopt repository governance",
  );
  await userEvent.click(screen.getByRole("button", { name: "Approve baseline" }));

  expect(await screen.findByText("Approval already retained")).toBeVisible();
  expect(await screen.findByText(/Version 2 approved/)).toBeVisible();
  expect(postMutationReads).toBe(1);
});

async function submitBaselineApproval(answers: readonly (() => Response)[]) {
  const operations: unknown[] = [];
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
    if (path === "/api/v1/workbench/repositories/1/1/governance-comparison")
      return Response.json(unbaselinedGovernanceComparisonFixture());
    if (path === "/api/v1/workbench/repositories/1/1/governance-baselines") {
      const { operationId } = await request.clone().json();
      operations.push(operationId);
      const answer = answers[operations.length - 1];
      return answer
        ? answer()
        : Response.json(
            governanceBaselineApprovalFixture({
              baseline: governanceBaselineRecordFixture({ operationId }),
              requestOperationId: operationId,
              state: "duplicate",
            }),
          );
    }
    return admittedResponse(request);
  });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  await userEvent.type(
    await screen.findByRole("textbox", { name: "Approval reason" }),
    "Adopt repository governance",
  );
  await userEvent.click(screen.getByRole("button", { name: "Approve baseline" }));
  return operations;
}

test.each([
  [["read"], false],
  [["activate", "read"], false],
  [["configure", "read"], true],
] as const)("baseline approval is offered to roles %j: %s", async (roles, offered) => {
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session")
      return Response.json(controlPlaneSessionFixture({ roles: [...roles] }));
    if (path === "/api/v1/workbench/repositories/1/1/governance-comparison")
      return Response.json(unbaselinedGovernanceComparisonFixture());
    return admittedResponse(request);
  });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  expect(await screen.findByText("No approved baseline")).toBeVisible();
  expect(screen.queryAllByText("Configure role required for baseline approval")).toHaveLength(
    offered ? 0 : 1,
  );
  expect(screen.queryAllByRole("textbox", { name: "Approval reason" })).toHaveLength(
    offered ? 1 : 0,
  );
});

const baselineRefusal = (error: string, status: number) => () =>
  Response.json({ ok: false, error }, { status });

test.each([
  [
    "a lost response",
    "No baseline response received",
    () => {
      throw new TypeError("connection reset");
    },
  ],
  ["an unreadable response", "Baseline response rejected", () => Response.json({ ok: true })],
  ["an unavailable service", "Baseline service unavailable", baselineRefusal("unavailable", 503)],
] as const)(
  "baseline approval stays unconfirmed after %s until the same operation answers",
  async (_name, cause, answer) => {
    const operations = await submitBaselineApproval([answer, baselineRefusal("forbidden", 403)]);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `${cause}. The approval outcome is unconfirmed; retry repeats the same operation.`,
    );
    await userEvent.click(screen.getByRole("button", { name: "Retry baseline approval" }));
    await waitFor(() => expect(operations).toHaveLength(2));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The approval outcome is unconfirmed",
    );
    await userEvent.click(screen.getByRole("button", { name: "Retry baseline approval" }));
    expect(await screen.findByText("Approval already retained")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(operations).toHaveLength(3);
    expect(new Set(operations).size).toBe(1);
  },
);

test.each([
  ["stale", 409, "Observed governance changed; refresh evidence", false],
  ["baseline_conflict", 409, "Approved baseline changed; refresh baseline", false],
  ["forbidden", 403, "Configure role and access to this repository are required", false],
  ["overloaded", 503, "Baseline service is busy; retry shortly", true],
] as const)(
  "an initial %s refusal of a baseline approval is definite",
  async (error, status, message, retry) => {
    await submitBaselineApproval([baselineRefusal(error, status)]);
    expect((await screen.findByRole("alert")).textContent).toBe(message);
    expect(screen.queryAllByRole("button", { name: "Retry baseline approval" })).toHaveLength(
      retry ? 1 : 0,
    );
  },
);

test.each([
  { evidence: "a replaced baseline", version: 2 },
  { evidence: "the same baseline", version: 1 },
])("a refresh that reads $evidence aborts and discards a pending approval", async ({ version }) => {
  const pendingMutation = Promise.withResolvers<Response>();
  const predecessor = governanceBaselineRecordFixture();
  const replacement = governanceBaselineRecordFixture({
    approvedAt: "2026-07-26T12:01:01Z",
    auditEventId: `audit_${"d".repeat(32)}`,
    operationId: "22222222-2222-4222-8222-222222222222",
    pointer: {
      baselineId: `governance-baseline:${"e".repeat(64)}`,
      stateDigest: predecessor.pointer.stateDigest,
      version: 2,
    },
    supersedes: predecessor.pointer,
  });
  let refreshRequested = false;
  let comparisonReads = 0;
  let mutationRequest: Request | undefined;
  let lateResponse: Response | undefined;
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
    if (path === "/api/v1/workbench/repositories/1/1/governance-comparison") {
      comparisonReads += 1;
      return Response.json(
        governanceComparisonFixture({
          baseline: refreshRequested && version === 2 ? replacement : predecessor,
        }),
      );
    }
    if (path === "/api/v1/workbench/repositories/1/1/governance-baselines") {
      mutationRequest = request;
      const command = await request.clone().json();
      lateResponse = Response.json(
        governanceBaselineApprovalFixture({
          baseline: { ...replacement, operationId: command.operationId },
          requestOperationId: command.operationId,
        }),
        { status: 201 },
      );
      return pendingMutation.promise;
    }
    return admittedResponse(request);
  });

  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  await userEvent.type(
    await screen.findByRole("textbox", { name: "Approval reason" }),
    "Replace repository governance",
  );
  await userEvent.click(screen.getByRole("button", { name: "Replace baseline" }));
  await waitFor(() => expect(mutationRequest).toBeDefined());

  refreshRequested = true;
  const readsBeforeRefresh = comparisonReads;
  await userEvent.click(screen.getByRole("button", { name: "Refresh effective governance" }));
  await waitFor(() => expect(comparisonReads).toBeGreaterThan(readsBeforeRefresh));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Refresh effective governance" })).toBeEnabled(),
  );
  expect(await screen.findByText(new RegExp(`Version ${version} approved`))).toBeVisible();
  await waitFor(() => expect(mutationRequest?.signal.aborted).toBe(true));
  const readsBeforeLateMutation = comparisonReads;

  await act(async () => {
    if (!lateResponse) throw new TypeError("late mutation response was not prepared");
    pendingMutation.resolve(lateResponse);
  });

  expect(screen.queryByText("Expected governance state approved")).not.toBeInTheDocument();
  expect(screen.getByText(new RegExp(`Version ${version} approved`))).toBeVisible();
  expect(comparisonReads).toBe(readsBeforeLateMutation);
});

test("requires repository authority before activating the observed proposal", async () => {
  const requests: Request[] = [];
  let activated = false;
  renderApp(async (request) => {
    requests.push(request);
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
    if (path === "/api/v1/workbench/repositories/1/1") {
      return Response.json(
        workbenchFixture({
          configEpochs: activated
            ? [
                {
                  active: true,
                  activeRevision: 1,
                  epochId: "4".repeat(64),
                  sourceFormat: "json",
                  sourceHash: "a".repeat(64),
                  documentHash: "b".repeat(64),
                  epochHash: "c".repeat(64),
                  documentSchemaId: "ci-repository-policy/v1",
                  documentProfileId: "ci-policy-document/v1",
                  semanticProfileId: "ci-repository-policy-semantics/v1",
                  compiledSchemaId: "ci-compiled-repository-policy/v1",
                },
              ]
            : [],
        }),
      );
    }
    if (path === "/api/v1/repository-attestations/github/start") {
      return Response.json({ error: "already_reviewed", ok: false }, { status: 409 });
    }
    if (path === "/api/v1/config/activations") {
      activated = true;
      return Response.json(configActivationFixture());
    }
    return admittedResponse(request);
  });

  expect(await screen.findByText("Bart Simpson")).toBeVisible();
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  await userEvent.click(await screen.findByRole("button", { name: "Verify authority" }));
  await userEvent.click(await screen.findByRole("button", { name: "Activate proposal" }));

  expect(await screen.findByText("Configuration activated")).toBeVisible();
  expect(screen.getByText("Activation recorded at revision 1")).toBeVisible();
  expect(await screen.findByText(/Current observed revision 1/)).toBeVisible();
  const attestation = requests.find(
    (request) =>
      request.method === "POST" &&
      requestUrl(request).pathname === "/api/v1/repository-attestations/github/start",
  );
  expect(attestation).toBeDefined();
  expect(attestation?.credentials).toBe("same-origin");
  expect(attestation?.headers.get("x-csrf-token")).toBe("c".repeat(43));
  await expect(attestation?.clone().json()).resolves.toMatchObject({
    expectedActive: null,
    expectedManifestId: "proposal:c0169591134297170c6402e83fc6b67f",
  });
  const activation = requests.find(
    (request) =>
      request.method === "POST" && requestUrl(request).pathname === "/api/v1/config/activations",
  );
  await expect(activation?.clone().json()).resolves.toMatchObject({
    expectedRevision: null,
    proposalManifestId: "proposal:c0169591134297170c6402e83fc6b67f",
    targetEpochId: "4".repeat(64),
  });
});

test.each([
  { missing: "configure", command: "Verify authority" },
  { missing: "activate", command: "Activate proposal" },
] as const)("a session without $missing is not offered: $command", async ({ missing, command }) => {
  const roles = (["activate", "configure", "read"] as const).filter((role) => role !== missing);
  const commands: string[] = [];
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (request.method !== "GET") commands.push(path);
    if (path === "/api/v1/auth/session")
      return Response.json(controlPlaneSessionFixture({ roles }));
    if (path === "/api/v1/repository-attestations/github/start")
      return Response.json({ error: "already_reviewed", ok: false }, { status: 409 });
    return admittedResponse(request);
  });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  if (missing === "activate")
    await userEvent.click(await screen.findByRole("button", { name: "Verify authority" }));
  expect(await screen.findByText(`${missing} role required`)).toBeVisible();
  expect(screen.queryByRole("button", { name: command })).not.toBeInTheDocument();
  expect(commands).toEqual(
    missing === "activate" ? ["/api/v1/repository-attestations/github/start"] : [],
  );
});

test("does not treat a forged repository callback query as retained authority", async () => {
  const operationId = "forged-review-operation";
  globalThis.history.replaceState(
    {},
    "",
    "/workbench?installationId=1&repositoryId=1&repositoryAttestation=reviewed&proposalManifestId=proposal:c0169591134297170c6402e83fc6b67f&reviewOperationId=" +
      operationId +
      "&reviewBaseEpochId=&reviewBaseRevision=",
  );
  try {
    renderApp(async (request) => {
      const path = requestUrl(request).pathname;
      if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
      if (path === "/api/v1/workbench/repositories/1/1") {
        return Response.json(workbenchFixture());
      }
      return admittedResponse(request);
    });

    await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
    await userEvent.click(screen.getByRole("link", { name: "Workflows" }));

    expect(
      await screen.findByText(
        "GitHub returned control. Confirm the retained review before activation.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Confirm review" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Activate proposal" })).not.toBeInTheDocument();
    expect(screen.getByText("awaiting review")).toBeVisible();
  } finally {
    globalThis.history.replaceState({}, "", "/");
  }
});

test("replays the exact callback operation before exposing retained authority", async () => {
  const operationId = "review-operation-from-callback";
  const attestationCommands: unknown[] = [];
  globalThis.history.replaceState(
    {},
    "",
    "/workbench?installationId=1&repositoryId=1&repositoryAttestation=reviewed&proposalManifestId=proposal:c0169591134297170c6402e83fc6b67f&reviewOperationId=" +
      operationId +
      "&reviewBaseEpochId=&reviewBaseRevision=",
  );
  try {
    renderApp(async (request) => {
      const path = requestUrl(request).pathname;
      if (path === "/api/v1/auth/session") return Response.json(controlPlaneSessionFixture());
      if (path === "/api/v1/workbench/repositories/1/1") {
        return Response.json(workbenchFixture());
      }
      if (path === "/api/v1/repository-attestations/github/start") {
        attestationCommands.push(await request.clone().json());
        return Response.json({ error: "already_reviewed", ok: false }, { status: 409 });
      }
      return admittedResponse(request);
    });

    await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
    await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
    await userEvent.click(await screen.findByRole("button", { name: "Confirm review" }));

    expect(await screen.findByText("reviewed")).toBeVisible();
    expect(screen.getByRole("button", { name: "Activate proposal" })).toBeVisible();
    expect(attestationCommands).toHaveLength(1);
    expect(attestationCommands[0]).toMatchObject({ operationId });
  } finally {
    globalThis.history.replaceState({}, "", "/");
  }
});

test("invalidates personalized repository evidence after logout", async () => {
  let signedOut = false;
  let installationCalls = 0;
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") {
      return signedOut
        ? Response.json({ error: "unauthenticated", ok: false }, { status: 401 })
        : Response.json(controlPlaneSessionFixture());
    }
    if (path === "/api/v1/auth/keycloak/logout") {
      signedOut = true;
      return Response.json({ ok: true, redirectUrl: "/workbench" });
    }
    if (path === "/api/v1/workbench/installations") {
      installationCalls += 1;
      return signedOut
        ? Response.json(
            { error: "unauthenticated", ok: false, retryAfterSeconds: null },
            { status: 401 },
          )
        : Response.json(installationCatalogFixture());
    }
    if (path === "/api/v1/workbench/installations/1/repositories") {
      return Response.json(repositoryPageFixture());
    }
    throw new Error(`unexpected request: ${request.url}`);
  });

  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));

  expect(await screen.findByText(/Repositories authentication required/)).toBeVisible();
  expect(screen.queryByText("ci-coordinator")).not.toBeInTheDocument();
  expect(installationCalls).toBeGreaterThanOrEqual(2);
});

test("a selected repository label does not survive the authority that disclosed it", async () => {
  let signedOut = false;
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/keycloak/logout") {
      signedOut = true;
      return Response.json({ ok: true, redirectUrl: "/workbench" });
    }
    if (path === "/api/v1/auth/session" && !signedOut)
      return Response.json(controlPlaneSessionFixture());
    return admittedResponse(request);
  });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  const navigation = screen.getByRole("navigation", { name: "Primary navigation" });
  expect(within(navigation).getByText("example-org/ci-coordinator")).toBeVisible();

  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  expect(await within(navigation).findByText("Repository 1")).toBeVisible();
  expect(within(navigation).queryByText("example-org/ci-coordinator")).not.toBeInTheDocument();
});

test("selected repository metadata does not follow navigation to another repository", async () => {
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    const read = path.match(/^\/api\/v2\/economics\/repositories\/1\/([12])\/history$/);
    if (read) return Response.json({ ...historyStatus(null), repositoryId: Number(read[1]) });
    if (path === "/api/v1/workbench/repositories/1/2")
      return Response.json(workbenchFixture({ scope: { installationId: 1, repositoryId: 2 } }));
    return admittedResponse(request);
  });
  const openHistory = (repositoryId: number) =>
    act(async () => {
      history.pushState(
        null,
        "",
        `/workbench?installationId=1&repositoryId=${repositoryId}&limit=10` +
          "&view=economics&economicsTab=history",
      );
      dispatchEvent(new PopStateEvent("popstate"));
    });
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  const navigation = screen.getByRole("navigation", { name: "Primary navigation" });

  await openHistory(1);
  const shortcut = { name: "Use repository creation date (2020-01-01)" };
  expect(await screen.findByRole("button", shortcut)).toBeVisible();
  expect(within(navigation).getByText("example-org/ci-coordinator")).toBeVisible();

  await openHistory(2);
  expect(await screen.findByLabelText("Import runs created since (UTC)")).toBeVisible();
  expect(screen.queryByRole("button", shortcut)).not.toBeInTheDocument();
  expect(within(navigation).getByText("Repository 2")).toBeVisible();
});

test("invalidates personalized repository evidence at session expiry", async () => {
  const now = Date.now();
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  const timers = vi.spyOn(globalThis, "setTimeout");
  let expired = false;
  let installationCalls = 0;
  sessionStorage.setItem(
    "ci-coordinator.session-return.v1",
    JSON.stringify({ version: 1, attemptedAt: now, returnTo: null }),
  );
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") {
      if (expired) return Response.json({ ok: false, error: "unauthenticated" }, { status: 401 });
      return Response.json(
        controlPlaneSessionFixture({ expiresAt: new Date(now + 60_000).toISOString() }),
      );
    }
    if (path === "/api/v1/workbench/installations") {
      installationCalls += 1;
      return expired
        ? Response.json(
            { error: "unauthenticated", ok: false, retryAfterSeconds: null },
            { status: 401 },
          )
        : Response.json(installationCatalogFixture());
    }
    if (path === "/api/v1/workbench/installations/1/repositories") {
      return Response.json(repositoryPageFixture());
    }
    throw new Error(`unexpected request: ${request.url}`);
  });

  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  expect(await screen.findByRole("button", { name: "Sign out" })).toBeVisible();
  // The session ends when the test says so: a real deadline can pass before a slow page is ready.
  const expire = timers.mock.calls.findLast(([, delay]) => delay === 60_000)?.[0];
  if (typeof expire !== "function") throw new TypeError("session expiry timer was not installed");
  expired = true;
  clock.mockReturnValue(now + 62_000);
  await act(async () => expire());
  expect(
    await screen.findByText(/Repositories authentication required/, undefined, {
      timeout: 4_000,
    }),
  ).toBeVisible();
  expect(screen.queryByText("ci-coordinator")).not.toBeInTheDocument();
  expect(installationCalls).toBeGreaterThanOrEqual(2);
});

test("admits only an exact lowercase revision before rescanning", async () => {
  const user = userEvent.setup();
  const fetchMock = vi.fn(admittedResponse);
  renderApp(fetchMock);
  await user.click(await screen.findByRole("button", { name: /^Open / }));
  await user.click(screen.getByRole("link", { name: "Workflows" }));
  await screen.findByText("Observe-only policy admitted");
  const revision = screen.getByRole("textbox", { name: "Revision" });

  await user.type(revision, "main");
  await user.click(screen.getByRole("button", { name: "Scan" }));
  expect(screen.getByText("Enter an exact 40-character lowercase commit SHA.")).toBeVisible();
  expect(
    fetchMock.mock.calls.some(
      ([request]) => requestUrl(request).searchParams.get("revision") === "main",
    ),
  ).toBe(false);

  await user.clear(revision);
  await user.type(revision, "a".repeat(40));
  await user.click(screen.getByRole("button", { name: "Scan" }));
  await waitFor(() => {
    expect(
      fetchMock.mock.calls.some(
        ([request]) => requestUrl(request).searchParams.get("revision") === "a".repeat(40),
      ),
    ).toBe(true);
  });
});

test.each([
  [401, "Authentication required"],
  [403, "Repository access denied"],
  [503, "Service unavailable"],
] as const)("renders workbench HTTP %s as a typed failure", async (status, title) => {
  history.replaceState(null, "", "/workbench?installationId=1&repositoryId=1&limit=10");
  renderApp(async (request) =>
    requestUrl(request).pathname === "/api/v1/workbench/repositories/1/1"
      ? Response.json({ ok: false }, { status })
      : admittedResponse(request),
  );
  expect(await screen.findByRole("heading", { name: title })).toBeVisible();
});

test("reports a saturated snapshot read as busy rather than as an outage", async () => {
  history.replaceState(null, "", "/workbench?installationId=1&repositoryId=1&limit=10");
  renderApp(async (request) =>
    requestUrl(request).pathname === "/api/v1/workbench/repositories/1/1"
      ? Response.json({ error: "overloaded", ok: false }, { status: 503 })
      : admittedResponse(request),
  );
  expect(await screen.findByRole("heading", { name: "Service is busy" })).toBeVisible();
});

test.each([
  ["overloaded", "Governance service is busy"],
  ["unavailable", "Governance observation unavailable"],
] as const)("explains the %s governance read without rejecting it", async (error, title) => {
  renderApp(async (request) =>
    requestUrl(request).pathname === "/api/v1/workbench/repositories/1/1/governance-comparison"
      ? Response.json({ error, ok: false, retryAfterSeconds: null }, { status: 503 })
      : admittedResponse(request),
  );
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  expect(await screen.findByText(title)).toBeVisible();
  expect(screen.queryByText("Governance response rejected")).not.toBeInTheDocument();
});

test.each([
  ["valid", "positive"],
  ["in_progress", "info"],
  ["invalid", "negative"],
  ["unavailable", "warning"],
] as const)("preserves %s replay semantics", async (status, tone) => {
  history.replaceState(null, "", "/workbench?installationId=1&repositoryId=1&limit=10");
  renderApp(async (request) =>
    requestUrl(request).pathname === "/api/v1/workbench/repositories/1/1"
      ? Response.json(
          workbenchFixture({
            replay: {
              reason: null,
              snapshotRevision: 42,
              status,
              verifiedRevision: status === "valid" ? 42 : null,
            },
          }),
        )
      : admittedResponse(request),
  );

  const badge = await screen.findByText(status.replace("_", " "));
  expect(badge).toHaveClass(`status-badge--${tone}`);
});

test("validates advanced scope before issuing a request", async () => {
  const user = userEvent.setup();
  let resolveSession!: (response: Response) => void;
  const session = new Promise<Response>((resolve) => {
    resolveSession = resolve;
  });
  renderApp((request) =>
    requestUrl(request).pathname === "/api/v1/auth/session"
      ? session.then((response) => response.clone())
      : admittedResponse(request),
  );
  expect(screen.queryByText("Advanced degraded access")).not.toBeInTheDocument();
  await act(async () => resolveSession(Response.json(controlPlaneSessionFixture())));
  expect(await screen.findByRole("button", { name: "Sign out" })).toBeVisible();
  await user.click(await screen.findByText("Advanced degraded access"));
  const installation = screen.getByRole("spinbutton", { name: "Installation" });
  await user.clear(installation);
  await user.type(installation, "0");
  await user.click(screen.getByRole("button", { name: "Load snapshot" }));

  expect(screen.getByRole("alert")).toHaveTextContent("Installation: enter a whole number");
});

test("does not invent a repository failure when every installation is ineligible", async () => {
  const fetchMock = vi.fn(async (request: Request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/auth/session") {
      return Response.json({ error: "unauthenticated", ok: false }, { status: 401 });
    }
    if (path !== "/api/v1/workbench/installations") {
      throw new Error(`unexpected request: ${request.url}`);
    }
    return Response.json(
      installationCatalogFixture({
        installations: [
          {
            ...installationFixture(),
            state: "suspended",
          },
        ],
      }),
    );
  });
  renderApp(fetchMock);

  expect(await screen.findByText("No active organizations")).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Organization" })).toBeVisible();
  expect(
    fetchMock.mock.calls.filter(
      ([request]) => requestUrl(request).pathname === "/api/v1/workbench/installations",
    ),
  ).toHaveLength(2);
  expect(screen.queryByText("Repositories connection failed")).not.toBeInTheDocument();
});

test("distinguishes an unavailable authorized catalog from an empty grant", async () => {
  renderApp(async () =>
    Response.json(
      installationCatalogFixture({
        complete: false,
        failures: [{ installationId: 1, reason: "unavailable", retryAfterSeconds: null }],
        installations: [],
      }),
    ),
  );

  expect(await screen.findByText("Authorized organizations unavailable")).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Organization" })).toBeDisabled();
  expect(screen.queryByText("No authorized organizations")).not.toBeInTheDocument();
});

test("refreshes both organization and repository observations", async () => {
  let installationCalls = 0;
  let repositoryCalls = 0;
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/workbench/installations") {
      installationCalls += 1;
      return Response.json(installationCatalogFixture());
    }
    if (path === "/api/v1/workbench/installations/1/repositories") {
      repositoryCalls += 1;
      return Response.json(
        repositoryCalls === 1
          ? repositoryPageFixture()
          : repositoryPageFixture({
              repositories: [
                repositoryFixture({
                  fullName: "example-org/sample-service",
                  name: "sample-service",
                }),
              ],
            }),
      );
    }
    throw new Error(`unexpected request: ${request.url}`);
  });

  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Refresh repositories" }));

  expect(await screen.findByText("sample-service")).toBeVisible();
  await waitFor(() => {
    expect(installationCalls).toBeGreaterThanOrEqual(2);
    expect(repositoryCalls).toBeGreaterThanOrEqual(2);
  });
});

test("clears stale repository evidence when the selected installation becomes suspended", async () => {
  let installationState: "active" | "suspended" = "active";
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/workbench/installations") {
      return Response.json(
        installationCatalogFixture({
          installations: [installationFixture({ state: installationState })],
        }),
      );
    }
    if (path === "/api/v1/workbench/installations/1/repositories") {
      return Response.json(repositoryPageFixture());
    }
    throw new Error(`unexpected request: ${request.url}`);
  });

  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  installationState = "suspended";
  await userEvent.click(screen.getByRole("button", { name: "Refresh repositories" }));

  expect(await screen.findByText("No active organizations")).toBeVisible();
  expect(screen.queryByText("ci-coordinator")).not.toBeInTheDocument();
});

test("shows exact partial-installation and repository rate-limit evidence", async () => {
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/workbench/installations") {
      return Response.json(
        installationCatalogFixture({
          complete: false,
          failures: [{ installationId: 2, reason: "rate_limited", retryAfterSeconds: 45 }],
        }),
      );
    }
    if (path === "/api/v1/workbench/installations/1/repositories") {
      return Response.json(
        { error: "rate_limited", ok: false, retryAfterSeconds: 30 },
        { status: 429 },
      );
    }
    throw new Error(`unexpected request: ${request.url}`);
  });

  expect(
    await screen.findByText(
      "Installation 2: GitHub rate limited the request; retry after 45 seconds",
    ),
  ).toBeVisible();
  expect(
    await screen.findByText("GitHub rate limit reached. Retry after 30 seconds."),
  ).toBeVisible();
});

test("keeps every admitted URL limit visible in the advanced control", async () => {
  const user = userEvent.setup();
  history.replaceState(null, "", "/workbench?installationId=1&repositoryId=1&limit=5");
  renderApp();
  expect(await screen.findByText("Ledger revision")).toBeVisible();
  await user.click(screen.getByRole("link", { name: "Repositories" }));
  await user.click(screen.getByText("Advanced degraded access"));

  expect(screen.getByRole("spinbutton", { name: "Items per section" })).toHaveValue(5);
  await user.click(screen.getByRole("link", { name: "Overview" }));
  expect(screen.getByText("Ledger revision")).toBeVisible();
});

test("a late response for an abandoned scope cannot replace current evidence", async () => {
  const first = Promise.withResolvers<Response>();
  const second = Promise.withResolvers<Response>();
  history.replaceState(null, "", "/workbench?installationId=1&repositoryId=1&limit=10");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = requestUrl(request).pathname;
      if (path === "/api/v1/workbench/repositories/1/1") return (await first.promise).clone();
      if (path === "/api/v1/workbench/repositories/1/2") return (await second.promise).clone();
      return admittedResponse(request);
    }),
  );
  const user = userEvent.setup();
  render(
    <StrictMode>
      <App />
    </StrictMode>,
  );

  await user.click(screen.getByRole("link", { name: "Repositories" }));
  await user.click(screen.getByText("Advanced degraded access"));
  const repository = screen.getByRole("spinbutton", { name: "Repository" });
  await user.clear(repository);
  await user.type(repository, "2");
  await user.click(screen.getByRole("button", { name: "Load snapshot" }));

  expect(screen.getByRole("heading", { name: "Loading snapshot" })).toBeVisible();
  expect(screen.queryByText("Ledger revision")).not.toBeInTheDocument();

  await act(async () => {
    second.resolve(
      Response.json(
        workbenchFixture({
          ledgerRevision: 99,
          scope: { installationId: 1, repositoryId: 2 },
        }),
      ),
    );
  });
  expect(await screen.findByText("99")).toBeVisible();

  await act(async () => {
    first.resolve(Response.json(workbenchFixture({ ledgerRevision: 1 })));
  });
  expect(screen.getByText("99")).toBeVisible();
  expect(screen.queryByText(/^1$/)).not.toBeInTheDocument();
});

test("aborts and discards governance evidence from an abandoned repository scope", async () => {
  const first = Promise.withResolvers<Response>();
  const firstSignals: AbortSignal[] = [];
  history.replaceState(null, "", "/workbench?installationId=1&repositoryId=1&limit=10");
  renderApp(async (request) => {
    const path = requestUrl(request).pathname;
    if (path === "/api/v1/workbench/repositories/1/1/governance-comparison") {
      firstSignals.push(request.signal);
      return first.promise;
    }
    if (path === "/api/v1/workbench/repositories/1/2/governance-comparison") {
      return Response.json(
        { error: "not_found", ok: false, retryAfterSeconds: null },
        { status: 404 },
      );
    }
    if (path === "/api/v1/workbench/repositories/1/2") {
      return Response.json(
        workbenchFixture({
          ledgerRevision: 99,
          scope: { installationId: 1, repositoryId: 2 },
        }),
      );
    }
    if (path === "/api/v1/workbench/repositories/1/2/workflow-discovery") {
      return Response.json({ error: "not_found", ok: false }, { status: 404 });
    }
    return admittedResponse(request);
  });

  await userEvent.click(screen.getByRole("link", { name: "Governance" }));
  await waitFor(() => expect(firstSignals.length).toBeGreaterThan(0));
  await userEvent.click(screen.getByRole("link", { name: "Repositories" }));
  await userEvent.click(screen.getByText("Advanced degraded access"));
  const repository = screen.getByRole("spinbutton", { name: "Repository" });
  await userEvent.clear(repository);
  await userEvent.type(repository, "2");
  await userEvent.click(screen.getByRole("button", { name: "Load snapshot" }));
  await userEvent.click(screen.getByRole("link", { name: "Governance" }));

  expect(await screen.findByText("Repository not found")).toBeVisible();
  expect(firstSignals.length).toBeGreaterThan(0);
  expect(firstSignals.every((signal) => signal.aborted)).toBe(true);

  await act(async () => {
    first.resolve(Response.json(governanceComparisonFixture()));
  });
  expect(screen.getByText("Repository not found")).toBeVisible();
  expect(screen.queryByText("required_status_checks")).not.toBeInTheDocument();
});

async function admittedResponse(request: Request): Promise<Response> {
  const path = requestUrl(request).pathname;
  if (path === "/api/v1/auth/session") {
    return Response.json({ error: "unauthenticated", ok: false }, { status: 401 });
  }
  if (path === "/api/v1/workbench/installations") {
    return Response.json(installationCatalogFixture());
  }
  if (path === "/api/v1/workbench/installations/1/repositories") {
    return Response.json(repositoryPageFixture());
  }
  if (path === "/api/v1/workbench/repositories/1/1") {
    return Response.json(workbenchFixture());
  }
  if (path === "/api/v1/economics/repositories/1/1/attempts") {
    return Response.json(ciEconomicsAttemptPageFixture({ items: [] }));
  }
  if (path === "/api/v2/economics/repositories/1/1/sources") {
    return Response.json(economicsSourcePage([]));
  }
  if (path === "/api/v1/workbench/repositories/1/1/workflow-discovery") {
    return Response.json(workflowDiscoveryFixture());
  }
  if (path === "/api/v1/workbench/repositories/1/1/governance-comparison") {
    return Response.json(
      { error: "unauthenticated", ok: false, retryAfterSeconds: null },
      { status: 401 },
    );
  }
  if (path === "/api/v1/workbench/repositories/1/1/governance-baselines") {
    return Response.json({ error: "unauthenticated", ok: false }, { status: 401 });
  }
  throw new Error(`unexpected request: ${request.url}`);
}

function requestUrl(request: Request): URL {
  return new URL(request.url);
}
