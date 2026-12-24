import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { ConfigurationPage } from "../src/features/configuration/ConfigurationPage";
import { EvidenceTabs } from "../src/features/workbench/EvidenceTabs";
import type { EvidenceTab } from "../src/features/workbench/navigation";
import { useConsoleNavigation } from "../src/features/workbench/useConsoleNavigation";
import { ActivityPanel, EconomicsConsole } from "./consoleSelectionHarness";
import { controlPlaneSessionFixture } from "./fixture";

afterEach(() => {
  history.replaceState(null, "", "/workbench");
  vi.unstubAllGlobals();
});

test("subview memory is scope-bound while history adopts the active URL", () => {
  const prefix = "/workbench?installationId=1&repositoryId=2&limit=10";
  history.replaceState(null, "", `${prefix}&view=economics&economicsTab=history`);
  const { result } = renderHook(useConsoleNavigation);
  expect(result.current.route.economicsTab).toBe("history");
  act(() => result.current.navigate({ ...result.current.route, view: "overview" }));
  expect(location.search).not.toContain("economicsTab");
  expect(result.current.route.economicsTab).toBe("history");
  act(() => result.current.navigate({ ...result.current.route, view: "economics" }));
  expect(location.search).toContain("economicsTab=history");
  act(() => {
    history.replaceState(null, "", `${prefix}&view=economics`);
    dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(result.current.route.economicsTab).toBeUndefined();
  act(() => result.current.navigate({ ...result.current.route, economicsTab: "history" }));
  act(() =>
    result.current.navigate({
      ...result.current.route,
      view: "activity",
      activitySource: "business",
    }),
  );
  expect(location.search).toContain("activitySource=business");
  expect(result.current.route.economicsTab).toBe("history");
  act(() =>
    result.current.navigate({
      ...result.current.route,
      scope: { installationId: 1, repositoryId: 3, limit: 10 },
      view: "overview",
    }),
  );
  expect(result.current.route.activitySource).toBeUndefined();
  expect(result.current.route.economicsTab).toBeUndefined();
});

test("same-scope navigation preserves object identity and does not duplicate history", () => {
  history.replaceState(
    null,
    "",
    "/workbench?installationId=1&repositoryId=2&limit=10&view=overview",
  );
  const { result, unmount } = renderHook(useConsoleNavigation);
  const scope = result.current.route.scope;
  const priorLength = history.length;
  act(() => result.current.navigate({ scope, view: "workflows", tab: "plans" }));
  expect(result.current.route.view).toBe("workflows");
  expect(result.current.route.scope).toBe(scope);
  expect(history.length).toBe(priorLength + 1);
  act(() => result.current.navigate({ scope, view: "workflows", tab: "plans" }));
  expect(history.length).toBe(priorLength + 1);
  act(() => {
    history.replaceState(
      null,
      "",
      "/workbench?installationId=1&repositoryId=2&limit=10&view=audit",
    );
    dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(result.current.route.scope).toBe(scope);
  expect(result.current.route.view).toBe("audit");
  act(() => {
    history.replaceState(null, "", "/workbench?installationId=1&repositoryId=3&limit=10");
    dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(result.current.route.scope).not.toBe(scope);
  expect(result.current.route.scope?.repositoryId).toBe(3);
  unmount();
  dispatchEvent(new PopStateEvent("popstate"));
});

test.each([
  ["plain", {}, false, "/workbench?installationId=1&repositoryId=2&limit=10&view=workflows", true],
  ["meta", { metaKey: true }, false, "/workbench", false],
  ["control", { ctrlKey: true }, false, "/workbench", false],
  ["shift", { shiftKey: true }, false, "/workbench", false],
  ["alt", { altKey: true }, false, "/workbench", false],
  ["middle", { button: 1 }, false, "/workbench", false],
  ["cancelled", {}, true, "/workbench", false],
  ["foreign", {}, false, "https://foreign.example/workbench", false],
  ["other path", {}, false, "/api/v1/auth/keycloak/start", false],
] as const)(
  "preserves native %s link semantics",
  (_name, modifiers, cancelled, href, intercepted) => {
    let observed = false;
    function Harness() {
      const navigation = useConsoleNavigation();
      return (
        <>
          <a
            href={href}
            onClick={(event) => {
              if (cancelled) event.preventDefault();
              navigation.followLink(event);
              observed = !cancelled && event.defaultPrevented;
              event.preventDefault();
            }}
          >
            Destination
          </a>
          <output>{navigation.route.view}</output>
        </>
      );
    }
    render(<Harness />);
    fireEvent.click(screen.getByRole("link"), modifiers);
    expect(observed).toBe(intercepted);
    expect(screen.getByRole("status")).toHaveTextContent(
      intercepted ? "workflows" : "repositories",
    );
  },
);

function RepositoryEvidenceTabs() {
  const [tab, setTab] = useState<EvidenceTab>("plans");
  return <EvidenceTabs selected={tab} onSelect={setTab} />;
}

const tabScope = { installationId: 1, repositoryId: 2, limit: 10 };
const tabAuthority = {
  scope: tabScope,
  session: controlPlaneSessionFixture({ roles: ["configure", "read"] }),
  authorityRevision: 1,
};

test.each([
  ["repository evidence", <RepositoryEvidenceTabs key="evidence" />],
  [
    "configuration",
    <ConfigurationPage key="configuration" {...tabAuthority} active onWorkflows={undefined} />,
  ],
  ["activity", <ActivityPanel key="activity" scope={tabScope} />],
  ["economics", <EconomicsConsole key="economics" {...tabAuthority} />],
])("%s tabs move on plain keys and leave browser shortcuts alone", (_name, view) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise<Response>(() => undefined)),
  );
  render(view);
  const tabs = screen.getAllByRole("tab");
  const first = tabs[0] as HTMLElement;
  act(() => first.focus());
  for (const modifier of ["altKey", "ctrlKey", "metaKey"])
    for (const key of ["ArrowLeft", "ArrowRight", "Home", "End"])
      expect(fireEvent.keyDown(first, { key, [modifier]: true }), `${modifier} ${key}`).toBe(true);
  expect(first).toHaveFocus();
  expect(first).toHaveAttribute("aria-selected", "true");
  expect(fireEvent.keyDown(first, { key: "ArrowLeft" })).toBe(false);
  expect(tabs.at(-1)).toHaveFocus();
  expect(tabs.at(-1)).toHaveAttribute("aria-selected", "true");
});
