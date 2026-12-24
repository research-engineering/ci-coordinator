import {
  ChartNoAxesCombined,
  FileSliders,
  FolderGit2,
  LayoutDashboard,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  ScrollText,
  ShieldCheck,
  UserRoundCheck,
  Workflow,
  X,
} from "lucide-react";
import { lazy, type MouseEvent, Suspense, useEffect, useRef, useState } from "react";
import type { WorkbenchScope } from "../../api/workbench/client";
import { ApplicationErrorBoundary } from "../../components/ApplicationErrorBoundary";
import { LoadingState } from "../../components/LoadingState";

<<<<<<< HEAD

import { formatDateTime } from "../../domain/format";

||||||| 08e4174
=======

import { useFocusContinuity } from "../../components/useFocusContinuity";

>>>>>>> lane/ui-economics

import { ControlPlaneIdentityControl } from "../auth/ControlPlaneIdentityControl";
import { beginSessionLogin, consumeSessionReturn } from "../auth/sessionNavigation";
import { useControlPlaneSession } from "../auth/useControlPlaneSession";
import { consoleHref, type RepositoryView } from "./navigation";
import { RepositoryCatalog } from "./RepositoryCatalog";
import { RepositoryWorkspace } from "./RepositoryWorkspace";
import { ScopeForm } from "./ScopeForm";
import { useConsoleNavigation } from "./useConsoleNavigation";

const DEFAULT_SCOPE: WorkbenchScope = { installationId: 1, limit: 10, repositoryId: 1 };
const ActivityPanel = lazy(() =>
  import("../activity/ActivityPanel").then((module) => ({ default: module.ActivityPanel })),
);
const VIEWS = [
  { id: "overview", label: "Overview", icon: LayoutDashboard },
  { id: "workflows", label: "Workflows", icon: Workflow },
  { id: "configuration", label: "Configuration", icon: FileSliders },
  { id: "economics", label: "CI economics", icon: ChartNoAxesCombined },
  { id: "governance", label: "Governance", icon: ShieldCheck },
  { id: "audit", label: "Audit log", icon: ScrollText },
] as const satisfies readonly {
  readonly id: RepositoryView;
  readonly label: string;
  readonly icon: typeof Menu;
}[];

export function WorkbenchPage() {
  const navigation = useConsoleNavigation();
  const { scope, view, tab } = navigation.route;
  const returnTo = consoleHref(navigation.route);
  const identity = useControlPlaneSession(() => beginSessionLogin(returnTo, true));
  const [selection, setSelection] = useState<{
    readonly scope: WorkbenchScope;
    readonly name: string | undefined;
    readonly createdAt: string | undefined;
    readonly authorityRevision: number;
  }>();
  const [menuOpen, setMenuOpen] = useState(false);
  const [compactPreference, setCompactPreference] = useState<boolean>();
  const compact = compactPreference ?? view === "repositories";
  const sidebarAction = compact ? "Expand sidebar" : "Collapse sidebar";
  const heading = useRef<HTMLHeadingElement>(null);
  const menu = useRef<HTMLButtonElement>(null);
  const content = useRef<HTMLElement>(null);
  useFocusContinuity(content);
  const previousView = useRef(view);
  const selected = VIEWS.find((candidate) => candidate.id === view);
  const title = view === "activity" ? "Activity" : (selected?.label ?? "Repositories");
  const repositoryName =
    selection?.authorityRevision === identity.authorityRevision &&
    selection?.scope.installationId === scope?.installationId &&
    selection?.scope.repositoryId === scope?.repositoryId
      ? selection?.name
      : undefined;
  const repositoryLabel = scope && (repositoryName ?? `Repository ${scope.repositoryId}`);
  const documentTitle = [title, selected && repositoryLabel, "CI Coordinator"]
    .filter(Boolean)
    .join(" | ");
  const repositoryCreatedAt =
    selection?.authorityRevision === identity.authorityRevision &&
    selection?.scope.installationId === scope?.installationId &&
    selection?.scope.repositoryId === scope?.repositoryId
      ? selection?.createdAt
      : undefined;
  const session =
    identity.state.kind === "settled" && identity.state.result.kind === "authenticated"
      ? identity.state.result.session
      : undefined;

  const { setInterrupted } = identity;
  useEffect(() => {
    if (!session) return;
    const hint = consumeSessionReturn();
    if (hint?.interrupted) setInterrupted(true);
    if (hint && location.pathname === "/workbench" && !location.search && !location.hash) {
      history.replaceState(null, "", hint.returnTo);
      dispatchEvent(new PopStateEvent("popstate"));
    }
  }, [session, setInterrupted]);

  useEffect(() => {
    document.title = documentTitle;
  }, [documentTitle]);

  useEffect(() => {
    if (previousView.current !== view) {
      heading.current?.focus();
      setMenuOpen(false);
      previousView.current = view;
    }
  }, [view]);

  function selectScope(nextScope: WorkbenchScope, name?: string, createdAt?: string) {
    setSelection({
      scope: nextScope,
      name,
      createdAt,
      authorityRevision: identity.authorityRevision,
    });
    navigation.navigate({ scope: nextScope, tab: "plans", view: "overview" });
  }

  function followLink(event: MouseEvent<HTMLAnchorElement>) {
    navigation.followLink(event);
    if (event.defaultPrevented) {
      setMenuOpen(false);
      heading.current?.focus();
    }
  }

  return (
    <div className={`app-shell${compact ? " sidebar-compact" : ""}`}>
      <aside className="sidebar">
        <div className="brand-mark" aria-hidden="true">
          CI
        </div>
        <div className="brand-copy">
          <strong>CI Coordinator</strong>
          <span>Operator console</span>
        </div>
        <button
          ref={menu}
          type="button"
          className="navigation-toggle icon-button"
          aria-label="Toggle navigation"
          aria-expanded={menuOpen}
          aria-controls="console-navigation"
          onClick={() => setMenuOpen(!menuOpen)}
        >
          {menuOpen ? <X aria-hidden="true" /> : <Menu aria-hidden="true" />}
        </button>
        <button
          type="button"
          className="sidebar-collapse icon-button"
          aria-label={sidebarAction}
          title={sidebarAction}
          aria-expanded={!compact}
          aria-controls="console-navigation"
          onClick={() => setCompactPreference(!compact)}
        >
          {compact ? <PanelLeftOpen aria-hidden="true" /> : <PanelLeftClose aria-hidden="true" />}
        </button>
        <nav
          id="console-navigation"
          aria-label="Primary navigation"
          className={menuOpen ? "navigation-open" : undefined}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              setMenuOpen(false);
              menu.current?.focus();
            }
          }}
        >
          <a
            href={consoleHref({ ...navigation.route, view: "repositories" }, location.search)}
            onClick={followLink}
            aria-current={view === "repositories" ? "page" : undefined}
            title="Repositories"
          >
            <FolderGit2 className="nav-icon" aria-hidden="true" />
            <span className="navigation-label">Repositories</span>
          </a>
          <a
            href={consoleHref({ ...navigation.route, view: "activity" }, location.search)}
            onClick={followLink}
            aria-current={view === "activity" ? "page" : undefined}
            title="Activity"
          >
            <UserRoundCheck className="nav-icon" aria-hidden="true" />
            <span className="navigation-label">Activity</span>
          </a>
          {scope ? (
            <div className="repository-navigation">
              <p className="navigation-group-label">Selected repository</p>
              <p className="navigation-scope">
                {repositoryLabel}
                <span>Installation {scope.installationId}</span>
              </p>
              {VIEWS.map(({ id, label, icon: Icon }) => (
                <a
                  key={id}
                  href={consoleHref({ ...navigation.route, view: id }, location.search)}
                  onClick={followLink}
                  aria-current={view === id ? "page" : undefined}
                  title={label}
                >
                  <Icon className="nav-icon" aria-hidden="true" />
                  <span className="navigation-label">{label}</span>
                </a>
              ))}
            </div>
          ) : null}
        </nav>
        <section className="sidebar-account" aria-label="Administrator account">
          <ControlPlaneIdentityControl identity={identity} returnTo={returnTo} />
        </section>
      </aside>
      <main ref={content}>
        <header className="page-header">
          <div>
            <p className="eyebrow">
              {view === "repositories" || view === "activity"
                ? "CI Coordinator"
                : "Repository workspace"}
            </p>
            <h1 ref={heading} tabIndex={-1}>
              {title}
            </h1>
            {selected && scope ? (
              <p className="page-scope">
                {repositoryName ? <strong>{repositoryName}</strong> : null}
                <span>
                  Repository {scope.repositoryId}, installation {scope.installationId}
                </span>
              </p>
            ) : null}
          </div>
        </header>
        {session && identity.expiring ? (
          <p role="status" className="session-notice">
            This session ends at {formatDateTime(session.expiresAt)}. Unsent input will be cleared;
            send or copy it before then.
          </p>
        ) : null}
        {session && identity.interrupted ? (
          <div role="status" className="session-notice">
            <span>
              Session access was interrupted and is available again. Unsent input and unconfirmed
              commands from before the interruption were not kept. Check the current state before
              you repeat an action.
            </span>
            <button
              type="button"
              className="button button--secondary"
              onClick={() => setInterrupted(false)}
            >
              Dismiss
            </button>
          </div>
        ) : null}
        {identity.state.kind === "settled" && !identity.loggingOut ? (
          <>
            <div hidden={view !== "repositories"}>
              <RepositoryCatalog
                itemLimit={scope?.limit ?? DEFAULT_SCOPE.limit}
                key={`catalog:${identity.authorityRevision}`}
                onSelect={selectScope}
              />
              <details className="manual-scope">
                <summary>Advanced degraded access</summary>
                <ScopeForm
                  key={`scope:${identity.authorityRevision}:${scope?.installationId}:${scope?.repositoryId}:${scope?.limit}`}
                  initialScope={scope ?? DEFAULT_SCOPE}
                  onSubmit={selectScope}
                />
              </details>
            </div>
            {view === "activity" ? (
              <ApplicationErrorBoundary panelName="Activity">
                <Suspense fallback={<LoadingState label="Loading activity" />}>
                  <ActivityPanel
                    key={`activity:${identity.authorityRevision}:${scope?.installationId}:${scope?.repositoryId}`}
                    scope={scope}
                    source={navigation.route.activitySource ?? "security"}
                    onSource={(activitySource) =>
                      navigation.navigate({ ...navigation.route, activitySource })
                    }
                  />
                </Suspense>
              </ApplicationErrorBoundary>
            ) : null}
            {scope ? (
              <RepositoryWorkspace
                key={`workspace:${identity.authorityRevision}:${scope.installationId}:${scope.repositoryId}`}
                authorityRevision={identity.authorityRevision}
                scope={scope}
                repositoryCreatedAt={repositoryCreatedAt}
                session={session}
                view={view}
                tab={tab}
                economicsTab={navigation.route.economicsTab ?? "registered"}
                onEconomicsTab={(economicsTab) =>
                  navigation.navigate({ ...navigation.route, view: "economics", economicsTab })
                }
                onTab={(nextTab) => navigation.navigate({ scope, view: "overview", tab: nextTab })}
                onWorkflows={followLink}
              />
            ) : null}
          </>
        ) : null}
      </main>
    </div>
  );
}
