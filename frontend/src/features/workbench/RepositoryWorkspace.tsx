import { RefreshCw } from "lucide-react";
import { type MouseEvent, type ReactNode, useEffect, useState } from "react";
import type { ControlPlaneSession } from "../../api/controlPlaneIdentity/schema";
import type { ExpectedActiveEpoch } from "../../api/repositoryAttestation/client";
import type { WorkbenchScope } from "../../api/workbench/client";
import type { WorkbenchSnapshot } from "../../api/workbench/schema";
import { LoadingState } from "../../components/LoadingState";
import { StatePanel } from "../../components/StatePanel";
import type { EconomicsTab } from "../../domain/consoleSelection";
import { EconomicsConsole } from "../ciEconomics/EconomicsConsole";
import { ConfigurationPage } from "../configuration/ConfigurationPage";
import { EvidenceTabs } from "./EvidenceTabs";
import { GovernanceObservationPanel } from "./GovernanceObservationPanel";
import { type ConsoleView, EVIDENCE_TABS, type EvidenceTab } from "./navigation";
import { useWorkbenchSnapshot } from "./useWorkbenchSnapshot";
import { WorkbenchEvidence } from "./WorkbenchEvidence";
import { WorkbenchSummary } from "./WorkbenchSummary";
import { WorkflowDiscoveryPanel } from "./WorkflowDiscoveryPanel";

/** Only these views show data of the shared snapshot; the others own their refresh. */
const SNAPSHOT_REFRESH: Partial<Record<ConsoleView, string>> = {
  audit: "Refresh repository snapshot",
  configuration: "Refresh repository snapshot",
  overview: "Refresh repository snapshot",
  workflows: "Refresh active configuration",
};

export function RepositoryWorkspace({
  authorityRevision,
  scope,
  repositoryCreatedAt,
  session,
  view,
  tab,
  onTab,
  onWorkflows,
  economicsTab,
  onEconomicsTab,
}: {
  readonly authorityRevision: number;
  readonly scope: WorkbenchScope;
  readonly repositoryCreatedAt?: string | undefined;
  readonly session: ControlPlaneSession | undefined;
  readonly view: ConsoleView;
  readonly tab: EvidenceTab;
  readonly onTab: (tab: EvidenceTab) => void;
  readonly onWorkflows?: (event: MouseEvent<HTMLAnchorElement>) => void;
  readonly economicsTab: EconomicsTab;
  readonly onEconomicsTab: (tab: EconomicsTab) => void;
}) {
  const query = useWorkbenchSnapshot(scope, authorityRevision);
  const result = query.state.kind === "settled" ? query.state.result : undefined;
  const snapshot = result?.kind === "ready" ? result.snapshot : undefined;
  const refreshLabel = SNAPSHOT_REFRESH[view];

  return (
    <>
      {refreshLabel ? (
        <button
          type="button"
          className="icon-button"
          title={refreshLabel}
          aria-label={refreshLabel}
          disabled={query.state.kind === "loading"}
          onClick={query.refresh}
        >
          <RefreshCw aria-hidden="true" />
        </button>
      ) : null}
      {view === "overview" || view === "audit" ? (
        query.state.kind === "loading" ? (
          <LoadingState label="Loading snapshot" />
        ) : snapshot ? (
          <>
            <WorkbenchSummary snapshot={snapshot} />
            {view === "overview" ? (
              <>
                <EvidenceTabs selected={tab} onSelect={onTab} />
                {EVIDENCE_TABS.map((panel) => (
                  <div
                    key={panel}
                    id={`repository-evidence-panel-${panel}`}
                    role="tabpanel"
                    aria-labelledby={`evidence-tab-${panel}`}
                    // biome-ignore lint/a11y/noNoninteractiveTabindex: WAI-ARIA tabs require a focusable panel before non-focusable content.
                    tabIndex={0}
                    hidden={tab !== panel}
                  >
                    {tab === panel ? (
                      <WorkbenchEvidence snapshot={snapshot} section={panel} />
                    ) : null}
                  </div>
                ))}
              </>
            ) : (
              <WorkbenchEvidence snapshot={snapshot} section="auditEvents" />
            )}
          </>
        ) : result && result.kind !== "ready" ? (
          <StatePanel kind={result.kind} onRetry={query.refresh} />
        ) : null
      ) : null}
      <RetainedTask active={view === "configuration"}>
        <ConfigurationPage
          authorityRevision={authorityRevision}
          scope={scope}
          session={session}
          active={view === "configuration"}
          onWorkflows={onWorkflows}
          onConfirmed={query.invalidate}
          sharedReadRevision={query.readRevision}
          confirmedMinimum={query.minimumActive}
          minimumConflict={query.minimumConflict}
        />
      </RetainedTask>
      <RetainedTask active={view === "economics"}>
        <EconomicsConsole
          selectedTab={economicsTab}
          onSelectTab={onEconomicsTab}
          authorityRevision={authorityRevision}
          scope={scope}
          repositoryCreatedAt={repositoryCreatedAt}
          session={session}
          active={view === "economics"}
        />
      </RetainedTask>
      <RetainedTask active={view === "governance"}>
        <GovernanceObservationPanel
          authorityRevision={authorityRevision}
          canApprove={session?.roles.includes("configure") ?? false}
          csrfToken={session?.csrfToken}
          scope={scope}
        />
      </RetainedTask>
      <RetainedTask active={view === "workflows"}>
        <WorkflowDiscoveryPanel
          authorityRevision={authorityRevision}
          expectedActive={snapshot ? activeEpoch(snapshot) : undefined}
          scope={scope}
          session={session}
          onConfirmed={query.invalidate}
          onRefreshSnapshot={query.refresh}
          snapshotLoading={query.state.kind === "loading"}
          snapshotReadRevision={query.readRevision}
        />
      </RetainedTask>
    </>
  );
}

function RetainedTask({
  active,
  children,
}: {
  readonly active: boolean;
  readonly children: ReactNode;
}) {
  const [visited, setVisited] = useState(active);
  useEffect(() => {
    if (active) setVisited(true);
  }, [active]);
  return active || visited ? <div hidden={!active}>{children}</div> : null;
}

function activeEpoch(snapshot: WorkbenchSnapshot): ExpectedActiveEpoch | null | undefined {
  const epoch = snapshot.configEpochs.find((candidate) => candidate.active);
  if (!epoch) return null;
  return epoch.activeRevision === null
    ? undefined
    : { epochId: epoch.epochId, revision: epoch.activeRevision };
}
