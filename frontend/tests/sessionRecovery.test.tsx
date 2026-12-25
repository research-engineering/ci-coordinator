import { act, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode, useEffect } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { isSessionChallenge } from "../src/api/controlPlaneIdentity/client";
import { boundedFetch } from "../src/api/shared/boundedFetch";
import { captureResponseObservers, observeResponses } from "../src/api/shared/responseObservation";
import { ControlPlaneIdentityControl } from "../src/features/auth/ControlPlaneIdentityControl";
import { useControlPlaneSession } from "../src/features/auth/useControlPlaneSession";
import { WorkbenchPage } from "../src/features/workbench/WorkbenchPage";
import { controlPlaneSessionFixture } from "./fixture";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  Reflect.deleteProperty(navigator, "locks");
  sessionStorage.clear();
});

const elapse = (milliseconds: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(milliseconds);
  });

function request(path = "/api/v2/economics/sources", init?: RequestInit) {
  return new Request(new URL(path, location.origin), { credentials: "same-origin", ...init });
}

test.each([
  ["/api/v1/workbench/installations", 401, {}, true],
  ["/api/v2/economics/sources", 401, {}, true],
  ["/api/v2/economics/sources", 403, {}, false],
  ["/api/v2/economics/sources", 503, {}, false],
  ["/api/v1/auth/session", 401, {}, false],
  ["/api/v1/auth/keycloak/logout", 401, {}, false],
  ["/workbench", 401, {}, false],
  ["https://foreign.example/api/v1/data", 401, {}, false],
  ["/api/v1/data", 401, { credentials: "omit" }, false],
  ["/api/v1/data", 401, { headers: { authorization: "Bearer fixture" } }, false],
  ["/api/v1/data", 401, { signal: AbortSignal.abort() }, false],
] as const)("challenge classification: %s %s %j", (path, status, init, expected) => {
  expect(isSessionChallenge(request(path, init), status)).toBe(expected);
});

test("a removed subscription cannot receive an old response even after resubscribing the same callback", () => {
  const callback = vi.fn();
  const stop = observeResponses(callback);
  const old = captureResponseObservers(request());
  stop();
  const stopNew = observeResponses(callback);
  try {
    old(401);
    expect(callback).not.toHaveBeenCalled();
    captureResponseObservers(request())(401);
    expect(callback).toHaveBeenCalledOnce();
  } finally {
    stopNew();
  }
});

test("bounded transport notifies once without changing the body, and isolates observer failures", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ ok: false }, { status: 401 })),
  );
  const failed = observeResponses(() => {
    throw new Error("observer failed");
  });
  const callback = vi.fn();
  const stop = observeResponses(callback);
  try {
    const response = await boundedFetch(request());
    expect(await response.json()).toEqual({ ok: false });
    expect(response.status).toBe(401);
    expect(callback).toHaveBeenCalledOnce();
    const controller = new AbortController();
    const notify = captureResponseObservers(request(undefined, { signal: controller.signal }));
    controller.abort();
    notify(401);
    expect(callback).toHaveBeenCalledOnce();
  } finally {
    failed();
    stop();
  }
});

test.each(["renewed", "anonymous", "unavailable", "invalid", "network"] as const)(
  "concurrent cookie challenges coalesce into one fresh check: %s",
  async (outcome) => {
    const deferred = Promise.withResolvers<Response>();
    const checks: Request[] = [];
    const commands: Request[] = [];
    let initial = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request) => {
        if (new URL(input.url).pathname === "/api/v1/auth/session") {
          checks.push(input);
          if (initial) return Response.json(controlPlaneSessionFixture());
          if (outcome === "network") throw new TypeError("offline");
          return deferred.promise.then((response) => response.clone());
        }
        commands.push(input);
        return Response.json({ ok: false, error: "unauthenticated" }, { status: 401 });
      }),
    );
    const { result } = renderHook(useControlPlaneSession, { wrapper: StrictMode });
    await waitFor(() =>
      expect(result.current.state).toMatchObject({ result: { kind: "authenticated" } }),
    );
    const baseline = checks.length;
    initial = false;
    const oldRevision = result.current.authorityRevision;
    await act(async () => {
      await Promise.all([
        boundedFetch(request(undefined, { method: "POST", body: "{}" })),
        boundedFetch(request()),
      ]);
    });
    expect(checks).toHaveLength(baseline + 1);
    expect(result.current.authorityRevision).toBe(oldRevision + 1);
    await act(async () => {
      const response =
        outcome === "renewed"
          ? Response.json(controlPlaneSessionFixture())
          : outcome === "anonymous"
            ? Response.json({ ok: false }, { status: 401 })
            : outcome === "unavailable"
              ? Response.json({ ok: false, error: "unavailable" }, { status: 503 })
              : Response.json({});
      deferred.resolve(response);
    });
    const expected = {
      renewed: "authenticated",
      anonymous: "anonymous",
      unavailable: "unavailable",
      invalid: "invalid-response",
      network: "network-failure",
    }[outcome];
    await waitFor(() => expect(result.current.state).toMatchObject({ result: { kind: expected } }));
    expect(result.current.recoveryRequired).toBe(outcome === "anonymous");
    expect(commands.map((c) => c.method)).toEqual(["POST", "GET"]);
    expect(checks.every((c) => c.cache === "no-store")).toBe(true);
    if (outcome === "renewed") {
      const revision = result.current.authorityRevision;
      await act(async () => {
        await boundedFetch(request());
      });
      expect(checks).toHaveLength(baseline + 1);
      expect(result.current.authorityRevision).toBe(revision + 1);
      expect(result.current.state.kind).toBe("challenged");
      expect(result.current.recoveryRequired).toBe(false);
      await act(async () => result.current.refresh());
      await waitFor(() =>
        expect(result.current.state).toMatchObject({ result: { kind: "authenticated" } }),
      );
      expect(checks).toHaveLength(baseline + 2);
    }
  },
);

function MountedRead() {
  useEffect(() => {
    const controller = new AbortController();
    void boundedFetch(request(undefined, { signal: controller.signal })).catch(() => undefined);
    return () => controller.abort();
  }, []);
  return <input aria-label="Private draft" defaultValue="" />;
}

function SessionShell({ readOnMount = false }: { readonly readOnMount?: boolean }) {
  const identity = useControlPlaneSession();
  return (
    <>
      <ControlPlaneIdentityControl identity={identity} returnTo="/workbench" />
      {identity.state.kind === "settled" && identity.state.result.kind === "authenticated" ? (
        <div key={identity.authorityRevision}>
          {readOnMount ? <MountedRead /> : <input aria-label="Private draft" defaultValue="" />}
        </div>
      ) : null}
    </>
  );
}

test.each([
  [["activate", "configure", "read"], "Roles: activate, configure, read"],
  [[], "No assigned roles"],
] as const)("the account area lists the session roles: %j", async (roles, label) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(controlPlaneSessionFixture({ roles: [...roles] }))),
  );
  render(<SessionShell />);
  expect(await screen.findByText(label)).toBeVisible();
});

test("the first descendant passive request has a current recovery subscription", async () => {
  let challenged = false;
  let recoveryChecks = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: Request) => {
      if (new URL(input.url).pathname === "/api/v1/auth/session") {
        if (!challenged) return Response.json(controlPlaneSessionFixture());
        recoveryChecks += 1;
      } else challenged = true;
      return Response.json({ ok: false }, { status: 401 });
    }),
  );
  render(
    <StrictMode>
      <SessionShell readOnMount />
    </StrictMode>,
  );
  expect(await screen.findByRole("link", { name: "Sign in" })).toBeVisible();
  expect(recoveryChecks).toBe(1);
  expect(screen.queryByRole("textbox", { name: "Private draft" })).not.toBeInTheDocument();
});

test("a repeated current challenge discards mounted drafts and permits only an explicit recheck", async () => {
  let checks = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: Request) => {
      if (new URL(input.url).pathname === "/api/v1/auth/session") {
        checks += 1;
        return Response.json(controlPlaneSessionFixture());
      }
      return Response.json({ ok: false }, { status: 401 });
    }),
  );
  const user = userEvent.setup();
  render(<SessionShell />);
  await user.type(await screen.findByRole("textbox", { name: "Private draft" }), "old draft");
  await act(async () => {
    await boundedFetch(request());
  });
  expect(await screen.findByRole("textbox", { name: "Private draft" })).toHaveValue("");
  await user.type(screen.getByRole("textbox", { name: "Private draft" }), "new draft");
  await act(async () => {
    await boundedFetch(request());
  });
  expect(screen.queryByRole("textbox", { name: "Private draft" })).not.toBeInTheDocument();
  expect(checks).toBe(2);
  await user.click(screen.getByRole("button", { name: "Check session" }));
  expect(await screen.findByRole("textbox", { name: "Private draft" })).toHaveValue("");
  expect(checks).toBe(3);
});

test.each([
  [403, "forbidden", "Sign-out request was rejected"],
  [503, "overloaded", "Sign-out service is busy"],
  [503, "unavailable", "Sign-out service unavailable"],
  [200, "malformed", "Sign-out response rejected"],
  [0, "network", "Sign-out request failed"],
] as const)(
  "mounted sign-out preserves its own failure outcome: %s %s",
  async (status, error, message) => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request) => {
        const path = new URL(input.url).pathname;
        calls.push(path);
        if (path.endsWith("/session")) return Response.json(controlPlaneSessionFixture());
        if (status === 0) throw new TypeError("offline");
        return Response.json({ ok: false, error }, { status });
      }),
    );
    render(<SessionShell />);
    await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.getByText("Remote sign-out is not confirmed.")).toBeVisible();
    expect(screen.queryByRole("link", { name: "Sign in" })).not.toBeInTheDocument();
    expect(calls).toEqual(["/api/v1/auth/session", "/api/v1/auth/keycloak/logout"]);
    await userEvent.click(screen.getByRole("button", { name: "Check current session" }));
    expect(await screen.findByRole("button", { name: "Sign out" })).toBeVisible();
  },
);

test.each([
  [404, "Sign-in is not configured on this server", 0],
  [500, "Session response rejected", 1],
] as const)("a session check answered with HTTP %s says: %s", async (status, message, retries) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ detail: "fixture" }, { status })),
  );
  render(<SessionShell />);
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryAllByRole("button", { name: "Retry session" })).toHaveLength(retries);
  expect(screen.queryByRole("link", { name: "Sign in" })).not.toBeInTheDocument();
});

test("expired cookie is rechecked and an already-expired 200 cannot create a retry loop", async () => {
  const now = Date.now();
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  const timers = vi.spyOn(globalThis, "setTimeout");
  const fetch = vi.fn(async () =>
    Response.json(controlPlaneSessionFixture({ expiresAt: new Date(now + 60_000).toISOString() })),
  );
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useControlPlaneSession);
  await waitFor(() =>
    expect(result.current.state).toMatchObject({ result: { kind: "authenticated" } }),
  );
  const expiry = timers.mock.calls.findLast(([, delay]) => delay === 60_000)?.[0];
  if (typeof expiry !== "function") throw new Error("expiry timer missing");
  clock.mockReturnValue(now + 62_000);
  await act(async () => expiry());
  expect(result.current.state).toMatchObject({ result: { kind: "invalid-response" } });
  expect(result.current.recoveryRequired).toBe(false);
  expect(fetch).toHaveBeenCalledTimes(2);
});

test("visibility resumes expiry checks and unmount rejects a late session response", async () => {
  const now = Date.now();
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  const deferred = Promise.withResolvers<Response>();
  const checks: Request[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: Request) => {
      checks.push(input);
      return checks.length === 1
        ? Response.json(
            controlPlaneSessionFixture({ expiresAt: new Date(now + 60_000).toISOString() }),
          )
        : deferred.promise;
    }),
  );
  const { result, unmount } = renderHook(useControlPlaneSession);
  await waitFor(() =>
    expect(result.current.state).toMatchObject({ result: { kind: "authenticated" } }),
  );
  clock.mockReturnValue(now + 62_000);
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(checks).toHaveLength(2);
  unmount();
  expect(checks[1]?.signal.aborted).toBe(true);
  await act(async () => deferred.resolve(Response.json(controlPlaneSessionFixture())));
  expect(result.current.state.kind).toBe("loading");
});

test.each([-200, 0, 20, 250, 1_900])(
  "expiry withdraws authority at once and is confirmed when the browser clock is %i ms ahead",
  async (ahead) => {
    vi.useFakeTimers();
    const serverNow = () => Date.now() - ahead;
    const expiresAt = serverNow() + 60_000;
    const answers: number[] = [];
    const oneWay = () => new Promise((resolve) => setTimeout(resolve, 10));
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        await oneWay();
        const status = serverNow() < expiresAt ? 200 : 401;
        answers.push(status);
        await oneWay();
        return status === 200
          ? Response.json(
              controlPlaneSessionFixture({ expiresAt: new Date(expiresAt).toISOString() }),
            )
          : Response.json({ ok: false, error: "unauthenticated" }, { status });
      }),
    );
    const { result } = renderHook(useControlPlaneSession);
    await elapse(20);
    expect(result.current.state).toMatchObject({ result: { kind: "authenticated" } });
    const revision = result.current.authorityRevision;
    await elapse(expiresAt - Date.now());
    expect(result.current.state.kind).toBe("loading");
    expect(result.current.authorityRevision).toBe(revision + 1);
    await elapse(2_020);
    expect(result.current.state).toMatchObject({ result: { kind: "anonymous" } });
    expect(result.current.recoveryRequired).toBe(true);
    expect(answers).toEqual([200, 401]);
  },
);

test.each(["anonymous", "complete", "failure"] as const)(
  "logout fences a stale check and suppresses recovery: %s",
  async (outcome) => {
    const checks: Request[] = [];
    const stale = Promise.withResolvers<Response>();
    const logout = Promise.withResolvers<Response>();
    let initial = true;
    vi.stubGlobal("location", { origin: location.origin, assign: vi.fn() });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request) => {
        if (new URL(input.url).pathname.endsWith("/logout")) return logout.promise;
        checks.push(input);
        return initial ? Response.json(controlPlaneSessionFixture()) : stale.promise;
      }),
    );
    const { result } = renderHook(useControlPlaneSession);
    await waitFor(() =>
      expect(result.current.state).toMatchObject({ result: { kind: "authenticated" } }),
    );
    const oldLogout = result.current.logout;
    initial = false;
    act(() => {
      result.current.refresh();
      oldLogout();
    });
    expect(checks[1]?.signal.aborted).toBe(true);
    expect(result.current.loggingOut).toBe(true);
    act(() => result.current.refresh());
    expect(checks).toHaveLength(2);
    await act(async () => {
      stale.resolve(Response.json(controlPlaneSessionFixture()));
      logout.resolve(
        outcome === "complete"
          ? Response.json({ ok: true, redirectUrl: "/workbench" })
          : outcome === "anonymous"
            ? Response.json({}, { status: 401 })
            : Response.json({}, { status: 403 }),
      );
    });
    expect(result.current.state).toMatchObject({
      result: { kind: outcome === "failure" ? "invalid-response" : "anonymous" },
    });
    expect(result.current.recoveryRequired).toBe(false);
    expect(location.assign).toHaveBeenCalledTimes(outcome === "complete" ? 1 : 0);
  },
);

/** One browser: windows share the session cookie and the Web Locks queue. */
function sharedBrowser() {
  let queue: Promise<unknown> = Promise.resolve();
  let discardDocument: () => void = () => undefined;
  const browser = {
    expiresAt: Date.now() + 60_000,
    checks: 0,
    signIns: 0,
    /** Undefined keeps the login navigation from ever committing, as after a cancelled load. */
    navigationMs: 300 as number | undefined,
    discardDocument: () => discardDocument(),
  };
  Object.defineProperty(navigator, "locks", {
    configurable: true,
    value: {
      request: (_name: string, options: LockOptions, run: () => Promise<void>) => {
        const turn = queue.then(() => {
          options.signal?.throwIfAborted();
          return Promise.race([
            run(),
            new Promise<void>((resolve) => {
              discardDocument = resolve;
            }),
          ]);
        });
        queue = turn.catch(() => undefined);
        return turn;
      },
    },
  });
  const assign = vi.fn(() => {
    browser.signIns += 1;
    // Real windows have separate session storage; one jsdom document shares it.
    sessionStorage.clear();
    if (browser.navigationMs === undefined) return;
    setTimeout(() => {
      browser.expiresAt = Date.now() + 600_000;
      browser.discardDocument();
    }, browser.navigationMs);
  });
  vi.stubGlobal("location", Object.assign(new URL(location.href), { assign }));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: Request) => {
      if (new URL(input.url).pathname !== "/api/v1/auth/session")
        return Response.json({ ok: false, error: "unavailable" }, { status: 503 });
      browser.checks += 1;
      return Date.now() < browser.expiresAt
        ? Response.json(
            controlPlaneSessionFixture({ expiresAt: new Date(browser.expiresAt).toISOString() }),
          )
        : Response.json({ ok: false, error: "unauthenticated" }, { status: 401 });
    }),
  );
  return browser;
}

async function openWindow() {
  const view = render(<WorkbenchPage />);
  await elapse(0);
  const shell = within(view.container);
  expect(shell.getByRole("button", { name: "Sign out" })).toBeVisible();
  return { ...view, signedIn: () => shell.queryByRole("button", { name: "Sign out" }) !== null };
}

async function challengeSession() {
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({ ok: false }, { status: 401 }));
  await act(async () => void (await boundedFetch(request())));
  await elapse(0);
}

const ENDING = /This session ends at .+ UTC\. Unsent input will be cleared/;
const RENEWED = /Unsent input and unconfirmed commands .+ were not kept/;
const RETURN_HINT = "ci-coordinator.session-return.v1";

test("the page warns a minute before the session ends and reports the discarded input after renewal", async () => {
  vi.useFakeTimers({ now: Date.parse("2026-09-08T08:00:00Z") });
  const browser = sharedBrowser();
  browser.expiresAt = Date.now() + 90_000;
  await openWindow();
  await elapse(29_999);
  expect(screen.queryByText(ENDING)).not.toBeInTheDocument();
  await elapse(1);
  expect(screen.getByText(ENDING)).toHaveTextContent("ends at 08 Sep 2026, 08:01:30 UTC");
  expect(screen.queryByText(RENEWED)).not.toBeInTheDocument();
  await elapse(60_000);
  expect(screen.queryByText(ENDING)).not.toBeInTheDocument();
  expect(screen.queryByText(RENEWED)).not.toBeInTheDocument();
  browser.expiresAt = Date.now() + 600_000;
  await elapse(2_000);
  expect(browser.signIns).toBe(0);
  expect(screen.getByText(RENEWED)).toBeVisible();
  expect(screen.queryByText(ENDING)).not.toBeInTheDocument();
  await act(async () => screen.getByRole("button", { name: "Dismiss" }).click());
  expect(screen.queryByText(RENEWED)).not.toBeInTheDocument();
});

test.each([
  { visit: "first", reports: 0 },
  { visit: "signed-out", reports: 0 },
  { visit: "interrupted", reports: 1 },
])(
  "the page after a manual sign-in reports discarded input only for an interrupted visit: $visit",
  async ({ visit, reports }) => {
    vi.useFakeTimers();
    const browser = sharedBrowser();
    const assign = vi.spyOn(location, "assign").mockReturnValue(undefined);
    if (visit === "first") browser.expiresAt = Date.now();
    // A recent attempt blocks the automatic login, so only the link remains.
    sessionStorage.setItem(
      RETURN_HINT,
      JSON.stringify({ version: 1, attemptedAt: Date.now(), returnTo: null }),
    );
    const before = render(<WorkbenchPage />);
    await elapse(0);
    if (visit === "signed-out") {
      await challengeSession();
      expect(screen.getByText(RENEWED)).toBeVisible();
      vi.mocked(fetch).mockResolvedValueOnce(Response.json({ ok: false }, { status: 401 }));
      await act(async () => screen.getByRole("button", { name: "Sign out" }).click());
    }
    await elapse(65_000);
    expect(assign).not.toHaveBeenCalled();
    await act(async () => screen.getByRole("link", { name: "Sign in" }).click());
    expect(assign).toHaveBeenCalledOnce();
    before.unmount();
    browser.expiresAt = Date.now() + 600_000;
    await openWindow();
    expect(screen.queryAllByText(RENEWED)).toHaveLength(reports);
  },
);

test("a recheck that admits the same session reports the discarded input but no new session", async () => {
  vi.useFakeTimers();
  const browser = sharedBrowser();
  await openWindow();
  browser.checks = 0;
  await challengeSession();
  expect(browser.checks).toBe(1);
  expect(browser.signIns).toBe(0);
  expect(screen.getByText(RENEWED)).toBeVisible();
  expect(screen.queryByText(/new session/i)).not.toBeInTheDocument();
});

test("two visible windows renew one shared session with one sign-in", async () => {
  vi.useFakeTimers();
  const browser = sharedBrowser();
  await openWindow();
  const second = await openWindow();
  browser.checks = 0;
  await elapse(65_000);
  expect(browser.signIns).toBe(1);
  expect(second.signedIn()).toBe(true);
  expect(browser.checks).toBe(2);
});

test("a window signs in itself when the window that held the turn is closed", async () => {
  vi.useFakeTimers();
  const browser = sharedBrowser();
  browser.navigationMs = undefined;
  const first = await openWindow();
  const second = await openWindow();
  await elapse(65_000);
  expect(browser.signIns).toBe(1);
  expect(second.signedIn()).toBe(false);
  browser.navigationMs = 300;
  first.unmount();
  browser.discardDocument();
  await elapse(1_000);
  expect(browser.signIns).toBe(2);
});

test("a stalled login navigation gives up its turn within a bounded time", async () => {
  vi.useFakeTimers();
  const browser = sharedBrowser();
  browser.navigationMs = undefined;
  await openWindow();
  await openWindow();
  await elapse(65_000);
  expect(browser.signIns).toBe(1);
  await elapse(15_000);
  expect(browser.signIns).toBe(2);
});

test.each(["refused", "overdue"] as const)(
  "recovery proceeds alone when the shared turn is %s",
  async (outcome) => {
    vi.useFakeTimers();
    const browser = sharedBrowser();
    const deadline = new AbortController();
    vi.spyOn(navigator.locks, "request").mockImplementation(
      async (_name: string, options: unknown) => {
        if (outcome === "refused") throw new DOMException("refused", "SecurityError");
        const { signal } = options as { signal: AbortSignal };
        return new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason));
        });
      },
    );
    await openWindow();
    vi.spyOn(AbortSignal, "timeout").mockReturnValue(deadline.signal);
    await elapse(65_000);
    if (outcome === "overdue") {
      expect(browser.signIns).toBe(0);
      vi.mocked(AbortSignal.timeout).mockRestore();
      await act(async () => deadline.abort(new DOMException("overdue", "TimeoutError")));
    }
    await elapse(0);
    expect(browser.signIns).toBe(1);
  },
);

test.each([
  { renewedElsewhere: true, signIns: 0 },
  { renewedElsewhere: false, signIns: 1 },
])(
  "a page shown after a hidden expiry decides from a fresh answer: %j",
  async ({ renewedElsewhere, signIns }) => {
    vi.useFakeTimers();
    const browser = sharedBrowser();
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const show = async (state: DocumentVisibilityState) => {
      visibility.mockReturnValue(state);
      await act(async () => document.dispatchEvent(new Event("visibilitychange")));
      await elapse(0);
    };
    browser.navigationMs = undefined;
    const page = await openWindow();
    await show("hidden");
    await elapse(65_000);
    expect(page.signedIn()).toBe(false);
    expect(browser.signIns).toBe(0);
    if (renewedElsewhere) browser.expiresAt = Date.now() + 600_000;
    browser.checks = 0;
    await show("visible");
    expect(browser.checks).toBe(1);
    expect(browser.signIns).toBe(signIns);
    expect(page.signedIn()).toBe(renewedElsewhere);
    await show("hidden");
    await show("visible");
    expect(browser.signIns).toBe(signIns);
  },
);
