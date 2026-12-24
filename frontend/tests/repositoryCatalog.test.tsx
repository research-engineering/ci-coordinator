import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Profiler } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { RepositoryCatalog } from "../src/features/workbench/RepositoryCatalog";
import {
  applyStylesheets,
  installationCatalogFixture,
  installationFixture,
  repositoryFixture,
  repositoryPageFixture,
} from "./fixture";

afterEach(() => {
  document.head.replaceChildren();
  vi.unstubAllGlobals();
});

function renderCatalog(handler: (request: Request) => Promise<Response>) {
  const fetch = vi.fn(handler);
  vi.stubGlobal("fetch", fetch);
  render(<RepositoryCatalog itemLimit={10} onSelect={vi.fn()} />);
  return fetch;
}

test("every active-inventory commit is pending or truthful before passive normalization", async () => {
  const inventory = Promise.withResolvers<Response>();
  const repositories = Promise.withResolvers<Response>();
  const commits: { selection: string; text: string; pending: boolean }[] = [];
  const reads: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      reads.push(request);
      return new URL(request.url).pathname.endsWith("/installations")
        ? inventory.promise
        : repositories.promise;
    }),
  );
  render(
    <Profiler
      id="catalog"
      onRender={() => {
        const selection = document.querySelector<HTMLSelectElement>("select");
        if (selection)
          commits.push({
            selection: selection.value,
            text: document.body.textContent ?? "",
            pending: screen.queryByRole("progressbar", { name: "Loading repositories" }) !== null,
          });
      }}
    >
      <RepositoryCatalog itemLimit={10} onSelect={vi.fn()} />
    </Profiler>,
  );
  await act(async () => inventory.resolve(Response.json(installationCatalogFixture())));
  await waitFor(() => expect(reads).toHaveLength(2));
  expect(commits.some((commit) => commit.selection === "")).toBe(true);
  expect(commits.every((commit) => commit.pending)).toBe(true);
  expect(
    commits.every(
      (commit) => !/No active organizations|Repositories connection failed/.test(commit.text),
    ),
  ).toBe(true);
  await act(async () => repositories.resolve(Response.json(repositoryPageFixture())));
  expect(await screen.findByText("ci-coordinator")).toBeVisible();
  expect(commits.at(-1)?.pending).toBe(false);
  expect(reads).toHaveLength(2);
});

test("a nonempty suspended catalog is genuinely inactive and sends no repository request", async () => {
  const fetch = renderCatalog(async () =>
    Response.json(
      installationCatalogFixture({
        installations: [installationFixture({ state: "suspended" })],
      }),
    ),
  );
  expect(await screen.findByText("No active organizations")).toBeVisible();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test.each(["removed", "suspended"] as const)(
  "a %s selection cannot publish its late repository response",
  async (replacement) => {
    const obsolete = Promise.withResolvers<Response>();
    const oldReads: Request[] = [];
    const newReads: Request[] = [];
    let replaced = false;
    const other = installationFixture({ installationId: 2, accountLogin: "other-org" });
    renderCatalog(async (request) => {
      const url = new URL(request.url);
      if (url.pathname.endsWith("/installations"))
        return Response.json(
          installationCatalogFixture({
            installations: !replaced
              ? [installationFixture()]
              : replacement === "removed"
                ? [other]
                : [installationFixture({ state: "suspended" }), other],
          }),
        );
      if (url.pathname.includes("/1/repositories")) {
        oldReads.push(request);
        return obsolete.promise;
      }
      newReads.push(request);
      return Response.json(
        repositoryPageFixture({
          installation: other,
          repositories: [
            repositoryFixture({
              scope: { installationId: 2, repositoryId: 2 },
              ownerLogin: "other-org",
              name: "current-repo",
              fullName: "other-org/current-repo",
            }),
          ],
        }),
      );
    });
    await waitFor(() => expect(oldReads).toHaveLength(1));
    replaced = true;
    await userEvent.click(screen.getByRole("button", { name: "Refresh repositories" }));
    expect(await screen.findByText("current-repo")).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Organization" })).toHaveValue("2");
    expect(oldReads.every((request) => request.signal.aborted)).toBe(true);
    expect(newReads).toHaveLength(1);
    expect(new URL(newReads[0]?.url ?? "").searchParams.get("page")).toBe("1");
    await act(async () => obsolete.resolve(Response.json(repositoryPageFixture())));
    expect(screen.queryByText("ci-coordinator")).not.toBeInTheDocument();
    expect(screen.getByText("current-repo")).toBeVisible();
  },
);

test("repository selection carries admitted creation metadata without changing scope", async () => {
  const onSelect = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) =>
      Response.json(
        new URL(request.url).pathname.endsWith("/installations")
          ? installationCatalogFixture()
          : repositoryPageFixture(),
      ),
    ),
  );
  render(<RepositoryCatalog itemLimit={10} onSelect={onSelect} />);
  await userEvent.click(await screen.findByRole("button", { name: /^Open / }));
  expect(onSelect).toHaveBeenCalledWith(
    { installationId: 1, repositoryId: 1, limit: 10 },
    "example-org/ci-coordinator",
    "2020-01-01T00:00:00Z",
  );
});

test.each([
  [false, false],
  [true, false],
  [false, true],
  [true, true],
])(
  "first-page controls use independent continuations: org=%s repo=%s",
  async (orgNext, repoNext) => {
    const fetch = renderCatalog(async (request) => {
      const url = new URL(request.url);
      return Response.json(
        url.pathname.endsWith("/installations")
          ? installationCatalogFixture({ hasNextPage: orgNext })
          : repositoryPageFixture({ hasNextPage: repoNext, totalCount: repoNext ? 101 : 1 }),
      );
    });
    expect(await screen.findByText("ci-coordinator")).toBeVisible();
    for (const [name, visible] of [
      ["Organization", orgNext],
      ["Repository", repoNext],
    ] as const) {
      const nav = screen.queryByRole("navigation", { name: `${name} pages` });
      if (visible) {
        expect(nav).toBeVisible();
        if (!nav) throw new Error("Expected contextual pagination");
        expect(within(nav).getByRole("button", { name: /Previous/ })).toBeDisabled();
        expect(within(nav).getByRole("button", { name: /Next/ })).toBeEnabled();
        expect(nav).toHaveTextContent("Page 1");
      } else {
        expect(nav).not.toBeInTheDocument();
      }
    }
    const user = userEvent.setup();
    await user.type(screen.getByRole("searchbox"), "not-on-this-page");
    expect(screen.getByText("No matching repositories on this page.")).toBeVisible();
    expect(Boolean(screen.queryByRole("navigation", { name: "Organization pages" }))).toBe(orgNext);
    for (const kind of ["organization", "repository"] as const) {
      if (kind === "organization" ? orgNext : repoNext) {
        expect(screen.getByRole("button", { name: `Previous ${kind} page` })).toBeDisabled();
        expect(screen.getByRole("button", { name: `Next ${kind} page` })).toBeEnabled();
      }
    }
    expect(Boolean(screen.queryByRole("navigation", { name: "Repository pages" }))).toBe(repoNext);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(
      fetch.mock.calls.map(([request]) => new URL(request.url).searchParams.get("page")),
    ).toEqual(["1", "1"]);
  },
);

test.each([
  ["organization", true],
  ["repository", true],
  ["organization", false],
] as const)(
  "%s traversal preserves back paths without prefetch; empty last page=%s",
  async (kind, emptyLast) => {
    const pages: number[] = [];
    const fetch = renderCatalog(async (request) => {
      const url = new URL(request.url);
      const page = Number(url.searchParams.get("page"));
      const organization = url.pathname.endsWith("/installations");
      if (organization === (kind === "organization")) pages.push(page);
      return Response.json(
        organization
          ? installationCatalogFixture({
              page,
              hasNextPage: kind === "organization" && page < 3,
              installations: page === 3 && emptyLast ? [] : [installationFixture()],
            })
          : repositoryPageFixture({
              page,
              hasNextPage: kind === "repository" && page < 3,
              totalCount: kind === "repository" ? (page === 3 ? 200 : 201) : 1,
              ...(page === 3 ? { repositories: [] } : {}),
            }),
      );
    });
    const user = userEvent.setup();
    const name = kind === "organization" ? "Organization pages" : "Repository pages";
    const next = () => screen.getByRole("button", { name: `Next ${kind} page` });
    const previous = () => screen.getByRole("button", { name: `Previous ${kind} page` });
    expect(await screen.findByText("ci-coordinator")).toBeVisible();
    expect(pages).toEqual([1]);
    await user.click(next());
    await waitFor(() =>
      expect(screen.getByRole("navigation", { name })).toHaveTextContent("Page 2"),
    );
    expect(previous()).toBeEnabled();
    expect(next()).toBeEnabled();
    expect(pages).toEqual([1, 2]);
    await user.click(next());
    await waitFor(() =>
      expect(screen.getByRole("navigation", { name })).toHaveTextContent("Page 3"),
    );
    if (!emptyLast) {
      await user.type(screen.getByRole("searchbox"), "not-on-this-page");
      expect(screen.getByRole("searchbox")).toHaveValue("not-on-this-page");
    }
    expect(previous()).toBeEnabled();
    expect(next()).toBeDisabled();
    expect(screen.queryByRole("button", { name: /^Open / })).not.toBeInTheDocument();
    if (kind === "organization" && emptyLast) {
      expect(screen.getByRole("combobox", { name: "Organization" })).toBeDisabled();
    } else if (kind === "repository") {
      expect(screen.getByText("No repositories.")).toBeVisible();
    }
    const reads = fetch.mock.calls.length;
    await user.click(next());
    expect(fetch).toHaveBeenCalledTimes(reads);
    await user.click(previous());
    await waitFor(() =>
      expect(screen.getByRole("navigation", { name })).toHaveTextContent("Page 2"),
    );
    expect(pages).toEqual([1, 2, 3, 2]);
    await user.click(previous());
    await waitFor(() =>
      expect(screen.getByRole("navigation", { name })).toHaveTextContent("Page 1"),
    );
    expect(previous()).toBeDisabled();
    expect(pages).toEqual([1, 2, 3, 2, 1]);
  },
);

test.each([false, true])(
  "single-page empty organizations preserve incomplete=%s",
  async (partial) => {
    const fetch = renderCatalog(async () =>
      Response.json(
        installationCatalogFixture({
          installations: [],
          complete: !partial,
          failures: partial
            ? [{ installationId: 1, reason: "unavailable", retryAfterSeconds: null }]
            : [],
        }),
      ),
    );
    expect(await screen.findByRole("combobox", { name: "Organization" })).toBeDisabled();
    expect(screen.queryByRole("navigation", { name: /pages/ })).not.toBeInTheDocument();
    if (partial) {
      expect(screen.getByText("Partial catalog: 1 installation unavailable.")).toBeVisible();
      expect(screen.getByText("Authorized organizations unavailable")).toBeVisible();
    } else {
      expect(screen.queryByText(/Partial catalog/)).not.toBeInTheDocument();
    }
    expect(fetch).toHaveBeenCalledTimes(1);
  },
);

test("partial first-page organizations without options retain continuation", async () => {
  renderCatalog(async () =>
    Response.json(
      installationCatalogFixture({
        installations: [],
        complete: false,
        hasNextPage: true,
        failures: [{ installationId: 1, reason: "rate_limited", retryAfterSeconds: 45 }],
      }),
    ),
  );
  expect(await screen.findByRole("combobox", { name: "Organization" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Next organization page" })).toBeEnabled();
  expect(
    screen.getByText("Installation 1: GitHub rate limited the request; retry after 45 seconds"),
  ).toBeVisible();
  expect(screen.queryByRole("navigation", { name: "Repository pages" })).not.toBeInTheDocument();
});

test("the repository name stays in view while its table scrolls to the action", async () => {
  applyStylesheets("workbench");
  renderCatalog(async (request) =>
    Response.json(
      new URL(request.url).pathname.endsWith("/installations")
        ? installationCatalogFixture()
        : repositoryPageFixture(),
    ),
  );
  const cells = (await screen.findByRole("button", { name: /^Open / })).closest("tr")?.cells ?? [];
  expect(cells[0]).toHaveTextContent("ci-coordinator");
  expect([...cells].map((cell) => getComputedStyle(cell).position)).toEqual([
    "sticky",
    ...Array(5).fill("static"),
  ]);
});

test("every catalog action names its repository, also where it is unavailable", async () => {
  renderCatalog(async (request) =>
    Response.json(
      new URL(request.url).pathname.endsWith("/installations")
        ? installationCatalogFixture()
        : repositoryPageFixture({
            totalCount: 2,
            repositories: [{}, { workbenchAuthorized: false }].map((access, index) =>
              repositoryFixture({
                fullName: `example-org/service-${index + 1}`,
                name: `service-${index + 1}`,
                scope: { installationId: 1, repositoryId: index + 1 },
                ...access,
              }),
            ),
          }),
    ),
  );
  expect(await screen.findByRole("button", { name: "Open example-org/service-1" })).toBeEnabled();
  const restricted = screen.getByRole("button", { name: "Open example-org/service-2" });
  expect(restricted).toBeDisabled();
  expect(restricted).toHaveAccessibleDescription("Repository restricted by deployment policy");
});

test("the loaded count does not depend on the search", async () => {
  renderCatalog(async (request) =>
    Response.json(
      new URL(request.url).pathname.endsWith("/installations")
        ? installationCatalogFixture()
        : repositoryPageFixture({
            hasNextPage: true,
            repositories: ["alpha-api", "alpha-web", "beta"].map((name, index) =>
              repositoryFixture({
                fullName: `example-org/${name}`,
                name,
                scope: { installationId: 1, repositoryId: index + 1 },
              }),
            ),
            totalCount: 260,
          }),
    ),
  );
  const count = (await screen.findByText(/loaded of/)).closest(".catalog-count");
  expect(count).toHaveTextContent(/^3 loaded of 260$/);
  const search = screen.getByRole("searchbox");
  await userEvent.type(search, "alpha");
  expect(count).toHaveTextContent(/^3 loaded of 260; 2 matching the search$/);
  await userEvent.type(search, "-none");
  expect(screen.getByText("No matching repositories on this page.")).toBeVisible();
  expect(count).toHaveTextContent(/^3 loaded of 260; 0 matching the search$/);
  await userEvent.clear(search);
  expect(count).toHaveTextContent(/^3 loaded of 260$/);
});

test("refresh retains an active selection, repository page and search; selection replacement resets them", async () => {
  const other = installationFixture({ installationId: 2, accountLogin: "other-org" });
  let includeOther = true;
  const repositoryReads: string[] = [];
  renderCatalog(async (request) => {
    const url = new URL(request.url);
    if (url.pathname.endsWith("/installations")) {
      return Response.json(
        installationCatalogFixture({
          installations: includeOther ? [installationFixture(), other] : [installationFixture()],
        }),
      );
    }
    repositoryReads.push(`${url.pathname}?${url.searchParams}`);
    const page = Number(url.searchParams.get("page"));
    const isOther = url.pathname.includes("/2/repositories");
    return Response.json(
      repositoryPageFixture({
        installation: isOther ? other : installationFixture(),
        page,
        hasNextPage: isOther && page === 1,
        repositories: isOther
          ? [
              repositoryFixture({
                scope: { installationId: 2, repositoryId: page },
                ownerLogin: other.accountLogin,
                name: "other-repo",
                fullName: `${other.accountLogin}/other-repo`,
              }),
            ]
          : [],
        totalCount: isOther ? 101 : 0,
      }),
    );
  });
  const user = userEvent.setup();
  const select = await screen.findByRole("combobox", { name: "Organization" });
  await user.selectOptions(select, "2");
  expect(await screen.findByText("other-repo")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Next repository page" }));
  await waitFor(() =>
    expect(screen.getByRole("navigation", { name: "Repository pages" })).toHaveTextContent(
      "Page 2",
    ),
  );
  await user.type(screen.getByRole("searchbox"), "kept");
  await user.click(screen.getByRole("button", { name: "Refresh repositories" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Organization" })).toHaveValue("2"),
  );
  expect(await screen.findByText("No matching repositories on this page.")).toBeVisible();
  expect(screen.getByRole("searchbox")).toHaveValue("kept");
  expect(screen.getByRole("navigation", { name: "Repository pages" })).toHaveTextContent("Page 2");
  expect(repositoryReads.at(-1)).toBe(
    "/api/v1/workbench/installations/2/repositories?page=2&perPage=100",
  );
  includeOther = false;
  await user.click(screen.getByRole("button", { name: "Refresh repositories" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Organization" })).toHaveValue("1"),
  );
  expect(await screen.findByText("No repositories.")).toBeVisible();
  expect(screen.getByRole("searchbox")).toHaveValue("");
  expect(repositoryReads.at(-1)).toBe(
    "/api/v1/workbench/installations/1/repositories?page=1&perPage=100",
  );
  expect(repositoryReads).not.toContain(
    "/api/v1/workbench/installations/1/repositories?page=2&perPage=100",
  );
});

test.each(["organization", "repository"] as const)(
  "%s loading and failure hide only unavailable controls, and explicit retry keeps the requested page",
  async (kind) => {
    const pending = Promise.withResolvers<Response>();
    let recover = false;
    const pages: number[] = [];
    renderCatalog(async (request) => {
      const url = new URL(request.url);
      const page = Number(url.searchParams.get("page"));
      const organization = url.pathname.endsWith("/installations");
      if (organization === (kind === "organization")) {
        pages.push(page);
        if (page === 2 && !recover) return pending.promise;
      }
      return Response.json(
        organization
          ? installationCatalogFixture({ page, hasNextPage: page === 1 })
          : repositoryPageFixture({ page, hasNextPage: page === 1, totalCount: 101 }),
      );
    });
    const user = userEvent.setup();
    const name = kind === "organization" ? "Organization pages" : "Repository pages";
    expect(await screen.findByText("ci-coordinator")).toBeVisible();
    await user.click(screen.getByRole("button", { name: `Next ${kind} page` }));
    expect(
      screen.getByRole("progressbar", {
        name: `Loading ${kind === "organization" ? "organizations" : "repositories"}`,
      }),
    ).toBeVisible();
    expect(screen.queryByRole("navigation", { name })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Open / })).not.toBeInTheDocument();
    await act(async () =>
      pending.resolve(
        Response.json(
          {
            error: "rate_limited",
            ok: false,
            retryAfterSeconds: 30,
          },
          { status: 429 },
        ),
      ),
    );
    expect(
      await screen.findByText("GitHub rate limit reached. Retry after 30 seconds."),
    ).toBeVisible();
    expect(screen.queryByRole("navigation", { name })).not.toBeInTheDocument();
    expect(pages).toEqual([1, 2]);
    recover = true;
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.getByRole("navigation", { name })).toHaveTextContent("Page 2"),
    );
    expect(screen.getByRole("button", { name: `Previous ${kind} page` })).toBeEnabled();
    expect(screen.getByRole("button", { name: `Next ${kind} page` })).toBeDisabled();
    expect(pages).toEqual([1, 2, 2]);
  },
);

test("a saturated catalog is reported as busy and recovers on retry", async () => {
  let saturated = true;
  renderCatalog(async (request) => {
    if (saturated)
      return Response.json(
        { error: "overloaded", ok: false, retryAfterSeconds: null },
        { status: 503 },
      );
    return Response.json(
      new URL(request.url).pathname.endsWith("/installations")
        ? installationCatalogFixture()
        : repositoryPageFixture(),
    );
  });
  expect(await screen.findByText("Repositories service is busy; retry shortly.")).toBeVisible();
  saturated = false;
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("ci-coordinator")).toBeVisible();
});
