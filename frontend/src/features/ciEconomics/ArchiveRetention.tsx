import { Eye, RefreshCw, Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { ArchiveRead } from "../../api/ciEconomics/archiveReadSchema";
import type { ArchiveRecord } from "../../api/ciEconomics/archiveRecordSchema";
import {
  applyArchiveRetention,
  previewArchiveRetention,
} from "../../api/ciEconomics/archiveRetentionClient";
import {
  type RetentionPreview,
  type RetentionRequest,
  type RetentionResult,
  type RetentionSelection,
  retentionSelectionSchema,
} from "../../api/ciEconomics/archiveRetentionSchema";
import { observationInstant } from "../../api/ciEconomics/observationSchema";
import type { ControlPlaneSession } from "../../api/controlPlaneIdentity/schema";
import { formatCount, formatDateTime } from "../../domain/format";

type State =
  | { readonly kind: "idle" }
  | { readonly kind: "previewing" }
  | {
      readonly kind: "review" | "applying" | "uncertain";
      readonly preview: RetentionPreview;
      readonly command: RetentionRequest;
    }
  | { readonly kind: "finished" | "rejected"; readonly message: string };

export function ArchiveRetention({
  page,
  defaultRevision,
  session,
  onChanged,
  onClose,
  stale,
}: {
  readonly page: ArchiveRead;
  readonly defaultRevision: number;
  readonly session: ControlPlaneSession | undefined;
  readonly onChanged: (result: RetentionResult) => void;
  readonly onClose: () => void;
  /** Why an unsubmitted review may not continue; a submitted command is unaffected. */
  readonly stale?: "evidence" | "attempt" | undefined;
}) {
  const record = page.records[0];
  const [state, setState] = useState<State>({ kind: "idle" });
  const controller = useRef<AbortController | undefined>(undefined);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    heading.current?.focus();
    return () => controller.current?.abort();
  }, []);
  if (record === undefined) return null;
  const detail = record.detail;
  const deleted = deletedEarly(detail, page.observedAt);
  const { workflowRunId, runAttempt } = record.header.attempt;
  const authorized = session?.roles.includes("configure") === true;
  async function preview(action: RetentionSelection["action"]) {
    if (!authorized || controller.current || stale) return;
    const active = new AbortController();
    controller.current = active;
    setState({ kind: "previewing" });
    try {
      const selection = retentionSelectionSchema.parse({
        installationId: page.query.installationId,
        repositoryId: page.query.repositoryId,
        generation: page.query.generation,
        configurationRevision: page.configurationRevision,
        dataRevision: page.dataRevision,
        defaultRevision,
        importedThrough: page.observedAt,
        action,
        keys: [{ workflowRunId, runAttempt }],
      });
      const result = await previewArchiveRetention(selection, active.signal);
      if (active.signal.aborted) return;
      setState(
        result.kind === "ready"
          ? {
              kind: "review",
              preview: result.value,
              command: {
                selection,
                reviewedDigest: result.value.reviewedDigest,
                operationId: crypto.randomUUID(),
              },
            }
          : {
              kind: "rejected",
              message:
                "The preview could not be validated. Refresh the archive before reviewing again.",
            },
      );
    } catch {
      if (!active.signal.aborted)
        setState({
          kind: "rejected",
          message: "Preview unavailable. No retention change was requested.",
        });
    } finally {
      if (controller.current === active) controller.current = undefined;
    }
  }
  async function apply(
    review: Extract<State, { readonly kind: "review" | "applying" | "uncertain" }>,
  ) {
    if (!session || !authorized || controller.current || (review.kind === "review" && stale))
      return;
    const active = new AbortController();
    controller.current = active;
    setState({ ...review, kind: "applying" });
    try {
      const result = await applyArchiveRetention(
        review.command,
        review.preview,
        session.csrfToken,
        active.signal,
      );
      if (active.signal.aborted) return;
      if (result.kind === "ready") {
        setState({
          kind: result.value.preview === null ? "rejected" : "finished",
          message:
            result.value.preview === null
              ? "The reviewed archive changed. No new change was admitted; refresh and review again."
              : "Retention change confirmed. Permanent statistics are preserved.",
        });
        onChanged(result.value);
      } else if (
        review.kind === "review" &&
        (result.kind === "unauthenticated" || result.kind === "forbidden")
      ) {
        setState({
          kind: "rejected",
          message: "The retention request was denied. No retention change was admitted.",
        });
      } else setState({ ...review, kind: "uncertain" });
    } catch {
      if (!active.signal.aborted) setState({ ...review, kind: "uncertain" });
    } finally {
      if (controller.current === active) controller.current = undefined;
    }
  }
  return (
    <section className="archive-retention" aria-label="Optional detail retention">
      <div className="economics-subheading">
        <h3 ref={heading} tabIndex={-1}>
          Optional detail retention: run #{workflowRunId}, attempt {runAttempt}
        </h3>
        <button
          type="button"
          className="button button--secondary"
          onClick={onClose}
          disabled={
            state.kind === "applying" || state.kind === "uncertain" || state.kind === "previewing"
          }
        >
          Close
        </button>
      </div>
      <dl>
        <dt>Detail content</dt>
        <dd>{deleted ? "deleted by a retention change" : detail.state.replaceAll("_", " ")}</dd>
        <dt>First detail import</dt>
        <dd>
          {detail.firstImportedAt === null ? (
            "Not imported"
          ) : (
            <time dateTime={detail.firstImportedAt}>{formatDateTime(detail.firstImportedAt)}</time>
          )}
        </dd>
        <dt>{deleted ? "Planned expiry" : "Expiry"}</dt>
        <dd>
          {detail.expiresAt === null ? (
            "No finite expiry"
          ) : (
            <time dateTime={detail.expiresAt}>{formatDateTime(detail.expiresAt)}</time>
          )}
        </dd>
      </dl>
      <p>
        Permanent run and job statistics are unaffected. Deleted details cannot be restored by
        changing retention.
      </p>
      {!authorized ? <p role="status">Configuration access required.</p> : null}
      {stale && (state.kind === "idle" || state.kind === "review") ? (
        <p role="status">
          {stale === "evidence"
            ? "Archive evidence changed. Close this review and open a fresh preview."
            : `This panel changes only run #${workflowRunId}, attempt ${runAttempt}. Open that run to continue, or close this panel.`}
        </p>
      ) : null}
      {state.kind === "idle" ? (
        <div className="economics-actions">
          <button
            type="button"
            className="button button--secondary"
            disabled={!authorized || stale !== undefined}
            onClick={() => void preview("apply_policy")}
          >
            <Eye className="button-icon" aria-hidden="true" />
            Preview current policy
          </button>
          <button
            type="button"
            className="button button--secondary"
            disabled={!authorized || stale !== undefined}
            onClick={() => void preview("erase_details")}
          >
            <Trash2 className="button-icon" aria-hidden="true" />
            Preview detail deletion
          </button>
        </div>
      ) : null}
      {state.kind === "previewing" || state.kind === "applying" ? (
        <p role="status">
          {state.kind === "previewing" ? "Preparing preview" : "Applying reviewed change"}
        </p>
      ) : null}
      {"preview" in state ? (
        <section aria-label="Retention change review">
          <p>
            {formatCount(state.preview.preview.deletedDetails, "detail payload")} will be deleted;{" "}
            {formatCount(state.preview.preview.releasedBytes, "byte")} released. Statistics are
            preserved.
          </p>
          <ul>
            {state.preview.preview.effects.map((effect) => (
              <li key={`${effect.key.workflowRunId}:${effect.key.runAttempt}`}>
                Run #{effect.key.workflowRunId} / {effect.key.runAttempt}:{" "}
                {reviewedStates(effect, state.command.selection.action, deleted)};{" "}
                {effect.deletePayload ? (
                  "step details will be deleted now"
                ) : effect.after.expiresAt === null ? (
                  "expiry none"
                ) : (
                  <>
                    {deleted ? "planned expiry" : "expiry"}{" "}
                    <time dateTime={effect.after.expiresAt}>
                      {formatDateTime(effect.after.expiresAt)}
                    </time>
                  </>
                )}
                .
              </li>
            ))}
          </ul>
          {state.kind === "review" ? (
            <div className="economics-actions">
              <button
                type="button"
                className="button button--primary"
                disabled={!authorized || stale !== undefined}
                onClick={() => void apply(state)}
              >
                Confirm reviewed change
              </button>
              <button
                type="button"
                className="button button--secondary"
                onClick={() => setState({ kind: "idle" })}
              >
                Cancel
              </button>
            </div>
          ) : null}
          {state.kind === "uncertain" ? (
            <div role="alert">
              <p>
                The result is unknown. Retry this exact operation to confirm it; do not create
                another change.
              </p>
              <button
                type="button"
                className="button button--secondary"
                disabled={!authorized}
                onClick={() => void apply(state)}
              >
                <RefreshCw className="button-icon" aria-hidden="true" />
                Confirm existing operation
              </button>
            </div>
          ) : null}
        </section>
      ) : null}
      {state.kind === "finished" || state.kind === "rejected" ? (
        <p role="status">{state.message}</p>
      ) : null}
    </section>
  );
}

/**
 * Names the states of a review. It is newer than the page, so an expiry date may have passed since
 * the page was read: only a deletion that the page already shows, or that the change makes, is early.
 */
function reviewedStates(
  { before, after }: RetentionPreview["preview"]["effects"][number],
  action: RetentionSelection["action"],
  deleted: boolean,
): string {
  const deletes =
    before.state === "retained" && (action === "erase_details" || after.expiresAt === null);
  const name = (state: typeof before.state, early: boolean) =>
    state === "expired" && early ? "deleted" : state.replaceAll("_", " ");
  return `${name(before.state, deleted)} to ${name(after.state, deleted || deletes)}`;
}

/** An expiry date is only planned: details deleted before it never reached it. */
export function deletedEarly(detail: ArchiveRecord["detail"], observedAt: string): boolean {
  return (
    detail.state === "expired" &&
    (detail.expiresAt === null ||
      (observationInstant(detail.expiresAt) ?? "") > (observationInstant(observedAt) ?? ""))
  );
}
