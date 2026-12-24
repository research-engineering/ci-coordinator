import { ArrowLeft, List, Search } from "lucide-react";
import { useCallback, useState } from "react";
import { selectedRepairIntervals } from "../../api/ciEconomics/archiveGapRepairSchema";
import { fetchArchiveDetail, fetchArchivePage } from "../../api/ciEconomics/archiveReadClient";
import {
  type ArchiveQuery,
  type ArchiveRead,
  archiveDetailQuerySchema,
  archiveQuerySchema,
} from "../../api/ciEconomics/archiveReadSchema";
import type {
  ArchiveAttemptDetail,
  ArchiveRecord,
} from "../../api/ciEconomics/archiveRecordSchema";
import type { RetentionResult } from "../../api/ciEconomics/archiveRetentionSchema";
import type { HistoryStatus } from "../../api/ciEconomics/historyStatusSchema";
import { observationInstant } from "../../api/ciEconomics/observationSchema";
import { type CiEconomicsAttemptIdentity, sameAttemptIdentity } from "../../api/ciEconomics/schema";
import { sameScope } from "../../api/ciEconomics/sourceSchema";
import type { ControlPlaneSession } from "../../api/controlPlaneIdentity/schema";
import type { WorkbenchScope } from "../../api/workbench/client";
import { IdentityDisclosure } from "../../components/IdentityDisclosure";
import { ScrollableRegion } from "../../components/ScrollableRegion";
import { formatCount, formatDateTime, formatInteger } from "../../domain/format";
import { ArchiveGapRepair, type GapRepairSelection } from "./ArchiveGapRepair";
import { ArchiveGaps } from "./ArchiveGaps";
import { ArchiveRetention } from "./ArchiveRetention";
import { EconomicsPagination, EconomicsRead, EconomicsRefresh } from "./EconomicsControls";
import { useEconomicsRead } from "./useEconomicsRead";

export interface ArchiveInspection {
  readonly query: ArchiveQuery;
  readonly configurationRevision: number;
  readonly dataRevision: number;
}

export function ArchiveBrowser({
  scope,
  status,
  session,
  kind = "records",
  onChanged,
  active = true,
  refreshEpoch = 0,
  inspection,
}: {
  readonly scope: WorkbenchScope;
  readonly status: HistoryStatus;
  readonly session: ControlPlaneSession | undefined;
  readonly kind?: "records" | "gaps";
  readonly onChanged: () => void;
  readonly active?: boolean;
  readonly refreshEpoch?: number;
  readonly inspection?: ArchiveInspection | undefined;
}) {
  const generation = status.snapshot?.generation;
  if (generation === undefined)
    return <p role="status">Configure historical collection to browse retained runs.</p>;
  if (
    inspection &&
    (inspection.query.generation !== generation ||
      !sameScope(inspection.query, scope) ||
      inspection.query.kind !== "records")
  )
    return (
      <p role="alert">The archive scope changed. Return to analytics and refresh the selection.</p>
    );
  return (
    <ArchiveSelection
      key={`${scope.installationId}:${scope.repositoryId}:${generation}:${kind}:${session?.user.actorId ?? "anonymous"}:${inspection ? JSON.stringify(inspection) : ""}`}
      query={
        inspection?.query ??
        archiveQuerySchema.parse({
          installationId: scope.installationId,
          repositoryId: scope.repositoryId,
          generation,
          kind,
        })
      }
      status={status}
      session={session}
      onChanged={onChanged}
      active={active}
      refreshEpoch={refreshEpoch}
      inspection={inspection}
    />
  );
}

function ArchiveSelection({
  query: initial,
  status,
  session,
  onChanged,
  active,
  refreshEpoch,
  inspection,
}: {
  readonly query: ArchiveQuery;
  readonly status: HistoryStatus;
  readonly session: ControlPlaneSession | undefined;
  readonly onChanged: () => void;
  readonly active: boolean;
  readonly refreshEpoch: number;
  readonly inspection: ArchiveInspection | undefined;
}) {
  const [query, setQuery] = useState(initial);
  const [invalid, setInvalid] = useState(false);
  const [selected, setSelected] = useState<ArchiveRecord | null>(null);
  const [retentionPage, setRetentionPage] = useState<{
    readonly page: ArchiveRead;
    readonly revision: number;
  } | null>(null);
  const [retentionReceipt, setRetentionReceipt] = useState<{
    readonly result: RetentionResult;
    readonly workflowRunId: number;
    readonly runAttempt: number;
  }>();
  const [minimumDataRevision, setMinimumDataRevision] = useState<number>();
  const [gapRepair, setGapRepair] = useState<GapRepairSelection | null>(null);
  const [evidence, setEvidence] = useState({ active, revision: 0 });
  const refreshEvidence = useCallback(
    () => setEvidence((value) => ({ ...value, revision: value.revision + 1 })),
    [],
  );
  // Inactivity removes read subtrees, but must not retire the captured command.
  if (evidence.active !== active) {
    setEvidence({ active, revision: evidence.revision + 1 });
    setInvalid(false);
  }
  const evidenceRevision = evidence.revision + refreshEpoch;
  const retentionAttempt = retentionPage?.page.records[0]?.header.attempt;
  function retentionResolved(result: RetentionResult) {
    if (!retentionAttempt) return;
    setRetentionReceipt({
      result,
      workflowRunId: retentionAttempt.workflowRunId,
      runAttempt: retentionAttempt.runAttempt,
    });
    if (result.dataRevision !== null) {
      const confirmed = result.dataRevision;
      setMinimumDataRevision((previous) => Math.max(previous ?? 0, confirmed));
    }
    setRetentionPage(null);
    refreshEvidence();
    onChanged();
  }
  return (
    <>
      {active && selected !== null ? (
        <>
          <button
            type="button"
            className="button button--secondary"
            onClick={() => setSelected(null)}
          >
            <ArrowLeft aria-hidden="true" className="button-icon" />
            All retained runs
          </button>
          <ArchiveAttempt
            query={query}
            record={selected}
            onRetention={(page) => setRetentionPage({ page, revision: evidenceRevision })}
            retentionAttempt={retentionAttempt}
            inspection={inspection}
            refreshEpoch={evidenceRevision}
            minimumDataRevision={minimumDataRevision}
            onRefresh={refreshEvidence}
          />
        </>
      ) : active ? (
        <>
          {initial.kind === "records" && inspection === undefined ? (
            <form
              className="analytics-filters"
              aria-label="Archive filters"
              onSubmit={(event) => {
                event.preventDefault();
                const fields = new FormData(event.currentTarget);
                const workflow = String(fields.get("workflow") ?? "");
                const from = String(fields.get("from") ?? "");
                const through = String(fields.get("through") ?? "");
                const result = archiveQuerySchema.safeParse({
                  ...initial,
                  workflowId: workflow ? Number(workflow) : null,
                  createdFrom: from ? `${from}T00:00:00Z` : null,
                  createdThrough: through ? `${through}T23:59:59.999999Z` : null,
                });
                setInvalid(!result.success);
                if (result.success) setQuery(result.data);
              }}
            >
              <label>
                From (UTC)
                <input
                  type="date"
                  name="from"
                  defaultValue={query.createdFrom?.slice(0, 10) ?? ""}
                />
              </label>
              <label>
                Through (UTC)
                <input
                  type="date"
                  name="through"
                  defaultValue={query.createdThrough?.slice(0, 10) ?? ""}
                />
              </label>
              <label>
                Workflow ID
                <input
                  type="number"
                  name="workflow"
                  min="1"
                  step="1"
                  placeholder="All workflows"
                  defaultValue={query.workflowId ?? ""}
                />
              </label>
              <button type="submit" className="button button--primary">
                <Search aria-hidden="true" className="button-icon" />
                Filter
              </button>
            </form>
          ) : null}
          {invalid ? <p role="alert">Choose a valid date interval and workflow ID.</p> : null}
          <ArchivePage
            key={JSON.stringify(query)}
            query={query}
            inspection={inspection}
            refreshEpoch={evidenceRevision}
            minimumDataRevision={minimumDataRevision}
            onRefresh={refreshEvidence}
          >
            {(page) =>
              query.kind === "gaps" ? (
                <ArchiveGaps
                  key={`${page.configurationRevision}:${page.dataRevision}:${page.gaps[0]?.gapId ?? "empty"}`}
                  page={page}
                  blocked={
                    session?.roles.includes("configure") !== true
                      ? "Configuration access required."
                      : gapRepair !== null
                        ? "Finish and close the open retry before selecting other gaps."
                        : undefined
                  }
                  onRetry={(ids) => {
                    if (gapRepair !== null) return;
                    const intervals = selectedRepairIntervals(page, ids);
                    if (intervals === null) return;
                    setGapRepair({
                      request: {
                        installationId: page.query.installationId,
                        repositoryId: page.query.repositoryId,
                        generation: page.query.generation,
                        expectedRevision: page.configurationRevision,
                        gapIds: [...ids].sort(),
                        operationId: crypto.randomUUID(),
                      },
                      intervals,
                    });
                  }}
                />
              ) : (
                <ScrollableRegion className="archive-table-scroll" label="Retained run table">
                  <table className="archive-table">
                    <caption>Retained runs, oldest first</caption>
                    <thead>
                      <tr>
                        <th>Run</th>
                        <th>Workflow</th>
                        <th>Created</th>
                        <th>Result</th>
                        <th>Jobs</th>
                        <th>Evidence</th>
                      </tr>
                    </thead>
                    <tbody>
                      {page.records.map((record) => (
                        <tr
                          key={`${record.header.attempt.workflowRunId}:${record.header.attempt.runAttempt}`}
                        >
                          <td>
                            <button
                              type="button"
                              className="button button--secondary"
                              onClick={() => {
                                setInvalid(false);
                                setSelected(record);
                              }}
                            >
                              <List aria-hidden="true" className="button-icon" />#
                              {record.header.attempt.workflowRunId} /{" "}
                              {record.header.attempt.runAttempt}
                            </button>
                          </td>
                          <td>
                            <span>
                              {record.header.workflowPath ??
                                `Workflow #${record.header.workflowId}`}
                            </span>
                            <small>{record.header.event}</small>
                          </td>
                          <td>
                            <time dateTime={record.header.runCreatedAt}>
                              {formatDateTime(record.header.runCreatedAt)}
                            </time>
                          </td>
                          <td>{record.header.conclusion ?? "Unknown"}</td>
                          <td>{record.jobCount}</td>
                          <td>
                            {record.hasConflict ? "Conflicting evidence" : record.header.population}
                          </td>
                        </tr>
                      ))}
                      {page.records.length === 0 ? (
                        <tr>
                          <td colSpan={6}>No retained runs match this selection.</td>
                        </tr>
                      ) : null}
                    </tbody>
                  </table>
                </ScrollableRegion>
              )
            }
          </ArchivePage>
        </>
      ) : null}
      {retentionReceipt ? (
        <section aria-label="Retention operation receipt" role="status">
          <p>
            {retentionReceipt.result.preview === null
              ? "The reviewed archive changed. No new change was admitted; refresh and review again."
              : "Retention change confirmed. Permanent statistics are preserved."}
          </p>
          <p>
            Recorded operation for run #{retentionReceipt.workflowRunId}, attempt{" "}
            {retentionReceipt.runAttempt}.
            {retentionReceipt.result.dataRevision !== null
              ? ` Recorded data revision ${retentionReceipt.result.dataRevision}.`
              : ""}
          </p>
          <IdentityDisclosure value={retentionReceipt.result.operationId} />
        </section>
      ) : null}
      {retentionPage !== null ? (
        <ArchiveRetention
          page={retentionPage.page}
          defaultRevision={status.defaults.revision}
          session={session}
          onChanged={retentionResolved}
          onClose={() => setRetentionPage(null)}
          stale={
            retentionPage.revision !== evidenceRevision
              ? "evidence"
              : selected !== null &&
                  retentionAttempt !== undefined &&
                  !sameAttemptIdentity(selected.header.attempt, retentionAttempt)
                ? "attempt"
                : undefined
          }
        />
      ) : null}
      {gapRepair !== null ? (
        <ArchiveGapRepair
          selection={gapRepair}
          session={session}
          onChanged={() => {
            refreshEvidence();
            onChanged();
          }}
          onClose={() => setGapRepair(null)}
        />
      ) : null}
    </>
  );
}

const PAGE_LABELS = {
  records: "Retained runs",
  jobs: "Retained jobs",
  gaps: "Collection gaps",
  detail: "Retained details",
} satisfies Record<ArchiveQuery["kind"], string>;

function ArchivePage({
  query,
  children,
  inspection,
  refreshEpoch = 0,
  minimumDataRevision,
  onRefresh,
}: {
  readonly query: ArchiveQuery;
  readonly children: (page: ArchiveRead) => React.ReactNode;
  readonly inspection?: ArchiveInspection | undefined;
  readonly refreshEpoch?: number;
  readonly minimumDataRevision?: number | undefined;
  readonly onRefresh?: (() => void) | undefined;
}) {
  const [position, setPosition] = useState<{
    readonly epoch: number;
    readonly cursor: string | null;
    readonly page: number;
  }>({ epoch: refreshEpoch, cursor: null, page: 1 });
  const cursor = position.epoch === refreshEpoch ? position.cursor : null;
  const pageNumber = position.epoch === refreshEpoch ? position.page : 1;
  // Bind reads to the inspected revisions: a parent render must not start another read.
  const dataRevision = inspection?.dataRevision;
  const configurationRevision = inspection?.configurationRevision;
  const read = useCallback(
    async (signal: AbortSignal) => {
      const result = await fetchArchivePage(query, cursor, signal);
      if (
        result.kind === "ready" &&
        minimumDataRevision !== undefined &&
        result.value.dataRevision < minimumDataRevision
      )
        return { kind: "invalid-response" as const };
      if (
        dataRevision !== undefined &&
        result.kind === "ready" &&
        (result.value.dataRevision !== dataRevision ||
          result.value.configurationRevision !== configurationRevision)
      )
        return {
          kind: "unavailable" as const,
          reason: "archive_changed_since_analytics_refresh_the_analysis",
        };
      return result;
    },
    [query, cursor, dataRevision, configurationRevision, minimumDataRevision],
  );
  const { state, refresh } = useEconomicsRead(read, refreshEpoch);
  function restart() {
    setPosition({ epoch: refreshEpoch, cursor: null, page: 1 });
    if (onRefresh) onRefresh();
    else refresh();
  }
  return (
    <section aria-label={PAGE_LABELS[query.kind]} tabIndex={-1}>
      <div className="economics-subheading">
        <p>Retained local records. Completeness of GitHub history is not established.</p>
        <EconomicsRefresh onClick={restart} />
      </div>
      <EconomicsRead state={state} onRetry={restart}>
        {(page) => (
          <>
            {children(page)}
            <EconomicsPagination
              page={pageNumber}
              next={page.nextCursor}
              onNext={(next) => {
                setPosition({ epoch: refreshEpoch, cursor: next, page: pageNumber + 1 });
              }}
              onFirst={restart}
            />
          </>
        )}
      </EconomicsRead>
    </section>
  );
}

function ArchiveAttempt({
  query,
  record,
  onRetention,
  retentionAttempt,
  inspection,
  refreshEpoch,
  minimumDataRevision,
  onRefresh,
}: {
  readonly query: ArchiveQuery;
  readonly record: ArchiveRecord;
  readonly onRetention: (page: ArchiveRead) => void;
  readonly retentionAttempt: CiEconomicsAttemptIdentity | undefined;
  readonly inspection: ArchiveInspection | undefined;
  readonly refreshEpoch: number;
  readonly minimumDataRevision: number | undefined;
  readonly onRefresh: () => void;
}) {
  const attempt = record.header.attempt;
  const [jobsQuery] = useState(() =>
    archiveQuerySchema.parse({
      installationId: query.installationId,
      repositoryId: query.repositoryId,
      generation: query.generation,
      kind: "jobs",
      workflowRunId: attempt.workflowRunId,
      runAttempt: attempt.runAttempt,
      jobName: query.jobName,
    }),
  );
  return (
    <section aria-label="Retained attempt">
      <h3>
        Run #{attempt.workflowRunId}, attempt {attempt.runAttempt}
      </h3>
      <p>
        {record.header.workflowPath ?? `Workflow #${record.header.workflowId}`} /{" "}
        {record.header.event}
      </p>
      <p>
        Workflow version: <code>{record.header.workflowBlobSha ?? "Unknown"}</code>. Current
        availability in GitHub has not been checked.
      </p>
      <ArchivePage
        query={jobsQuery}
        inspection={inspection}
        refreshEpoch={refreshEpoch}
        minimumDataRevision={minimumDataRevision}
        onRefresh={onRefresh}
      >
        {(page) => (
          <>
            <p>Job evidence: {jobEvidenceLabel(page.records[0] ?? record)}.</p>
            <ScrollableRegion className="archive-table-scroll" label="Retained job table">
              <table className="archive-table">
                <caption>Retained job observations</caption>
                <thead>
                  <tr>
                    <th>Job</th>
                    <th>Result</th>
                    <th>Started</th>
                    <th>Completed</th>
                    <th>Runner</th>
                  </tr>
                </thead>
                <tbody>
                  {page.jobs.map((job) => (
                    <tr key={job.providerJobId}>
                      <td>
                        {job.name}
                        <small>#{job.providerJobId}</small>
                      </td>
                      <td>{job.conclusion}</td>
                      <td>{job.startedAt === null ? "Unknown" : formatDateTime(job.startedAt)}</td>
                      <td>
                        {job.completedAt === null ? "Unknown" : formatDateTime(job.completedAt)}
                      </td>
                      <td>
                        {job.runnerId === null ? "Unknown" : `#${job.runnerId}`}
                        <small>{job.labels.join(", ")}</small>
                      </td>
                    </tr>
                  ))}
                  {page.jobs.length === 0 ? (
                    <tr>
                      <td colSpan={5}>No retained jobs match this attempt.</td>
                    </tr>
                  ) : null}
                </tbody>
              </table>
            </ScrollableRegion>
            {inspection === undefined ? (
              <>
                <button
                  type="button"
                  className="button button--secondary"
                  disabled={retentionAttempt !== undefined}
                  onClick={() => onRetention(page)}
                >
                  Manage detail retention
                </button>
                {retentionAttempt ? (
                  <p>
                    Detail retention is already open for run #{retentionAttempt.workflowRunId},
                    attempt {retentionAttempt.runAttempt}.
                  </p>
                ) : null}
              </>
            ) : null}
          </>
        )}
      </ArchivePage>
      <ArchiveDetail
        query={query}
        record={record}
        inspection={inspection}
        refreshEpoch={refreshEpoch}
        minimumDataRevision={minimumDataRevision}
        onRefresh={onRefresh}
      />
    </section>
  );
}

function ArchiveDetail({
  query,
  record,
  inspection,
  refreshEpoch,
  minimumDataRevision,
  onRefresh,
}: {
  readonly query: ArchiveQuery;
  readonly record: ArchiveRecord;
  readonly inspection: ArchiveInspection | undefined;
  readonly refreshEpoch: number;
  readonly minimumDataRevision: number | undefined;
  readonly onRefresh: () => void;
}) {
  const [detailQuery] = useState(() =>
    archiveDetailQuerySchema.parse({
      installationId: query.installationId,
      repositoryId: query.repositoryId,
      generation: query.generation,
      kind: "detail",
      limit: 1,
      createdFrom: null,
      createdThrough: null,
      workflowId: null,
      workflowRunId: record.header.attempt.workflowRunId,
      runAttempt: record.header.attempt.runAttempt,
      jobName: null,
    }),
  );
  const dataRevision = inspection?.dataRevision;
  const configurationRevision = inspection?.configurationRevision;
  const read = useCallback(
    async (signal: AbortSignal) => {
      const result = await fetchArchiveDetail(detailQuery, signal);
      if (
        result.kind === "ready" &&
        minimumDataRevision !== undefined &&
        result.value.dataRevision < minimumDataRevision
      )
        return { kind: "invalid-response" as const };
      if (
        dataRevision !== undefined &&
        result.kind === "ready" &&
        (result.value.dataRevision !== dataRevision ||
          result.value.configurationRevision !== configurationRevision)
      )
        return {
          kind: "unavailable" as const,
          reason: "archive_changed_since_analytics_refresh_the_analysis",
        };
      return result;
    },
    [detailQuery, dataRevision, configurationRevision, minimumDataRevision],
  );
  const { state } = useEconomicsRead(read, refreshEpoch);
  return (
    <section className="archive-detail" aria-label="Numbered step details">
      <h4>Numbered step details</h4>
      <EconomicsRead state={state} onRetry={onRefresh}>
        {(page) => (
          <ArchiveDetailContent
            page={page.detailPayload}
            retention={page.detail}
            observedAt={page.observedAt}
          />
        )}
      </EconomicsRead>
    </section>
  );
}

function ArchiveDetailContent({
  page,
  retention,
  observedAt,
}: {
  readonly page: ArchiveAttemptDetail | null;
  readonly retention: ArchiveRecord["detail"];
  readonly observedAt: string;
}) {
  const due =
    retention.expiresAt !== null &&
    (observationInstant(retention.expiresAt) ?? "") <= (observationInstant(observedAt) ?? "");
  return (
    <>
      <p>Retention: {retentionLabel(retention, due)}</p>
      {page === null ? (
        <p>
          {retention.state === "not_imported"
            ? "Numbered steps were not imported for this attempt."
            : retention.state === "expired"
              ? `Numbered steps ${due ? "expired" : "were deleted"}; retained statistics remain available.`
              : "Numbered steps are retained but unavailable in a recognized format."}
        </p>
      ) : (
        <div>
          {page.jobs.map((job) => (
            <section key={job.providerJobId} aria-label={`Job #${job.providerJobId} steps`}>
              <h5>Job #{job.providerJobId}</h5>
              <ol>
                {job.steps.map((step) => (
                  <li key={step.number}>
                    Step {step.number}: {step.conclusion ?? "No conclusion"}; started{" "}
                    {step.startedAt === null ? "Unknown" : formatDateTime(step.startedAt)}
                    {"; completed "}
                    {step.completedAt === null ? "Unknown" : formatDateTime(step.completedAt)}
                  </li>
                ))}
              </ol>
            </section>
          ))}
        </div>
      )}
    </>
  );
}

/** Describes the whole run attempt; a job filter or a page may list fewer jobs. */
function jobEvidenceLabel({ header, jobCount, hasConflict }: ArchiveRecord): string {
  const state = hasConflict || header.population === "conflict" ? "conflicting" : header.population;
  return header.providerJobTotal === null
    ? `${state}; ${formatCount(jobCount, "job")} retained, total at GitHub unknown`
    : `${state}; ${formatInteger(jobCount)} of ${formatCount(header.providerJobTotal, "job")} retained`;
}

/** An expiry date is only planned: details deleted before it never reached it. */
function retentionLabel(detail: ArchiveRecord["detail"], due: boolean): string {
  if (detail.state === "not_imported") return "not imported";
  const expiry = detail.expiresAt === null ? null : formatDateTime(detail.expiresAt);
  if (detail.state === "retained")
    return expiry === null ? "retained" : `retained through ${expiry}`;
  if (due) return `expired on ${expiry}`;
  return `deleted by a retention change${expiry === null ? "" : ` before the planned expiry on ${expiry}`}`;
}
