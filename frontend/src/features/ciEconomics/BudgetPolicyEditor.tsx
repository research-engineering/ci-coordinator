import { Save, X } from "lucide-react";
import { type ComponentProps, useEffect, useId, useRef, useState } from "react";
import { configureBudgetPolicy } from "../../api/ciEconomics/budgetClient";
import { type BudgetPolicy, budgetCommandSchema } from "../../api/ciEconomics/budgetSchema";
import type { ControlPlaneSession } from "../../api/controlPlaneIdentity/schema";
import type { WorkbenchScope } from "../../api/workbench/client";
import { COUNTER_LABELS } from "./MeasurementReportDetail";

const KEY_RULE =
  "Start with a letter or digit, then use only letters, digits, dots, underscores and hyphens.";
const DIGEST_RULE = "Enter all 64 lowercase hexadecimal characters.";
const FIELDS = {
  policyKey: { label: "Policy key", rule: KEY_RULE },
  sampleKey: { label: "Sample key", rule: KEY_RULE },
  producerDigest: { label: "Producer SHA-256", rule: DIGEST_RULE },
  runnerClassDigest: {
    label: "Runner class SHA-256 (blank: any declared class)",
    rule: DIGEST_RULE,
  },
  maximumUs: {
    label: "Maximum (microseconds)",
    rule: `Enter a whole number from 0 to ${Number.MAX_SAFE_INTEGER}, without separators.`,
  },
} as const;
type Field = keyof typeof FIELDS;

export function BudgetPolicyEditor({
  scope,
  policy,
  session,
  onClose,
  onSaved,
  onPendingChange,
}: {
  readonly scope: WorkbenchScope;
  readonly policy: BudgetPolicy | undefined;
  readonly session: ControlPlaneSession;
  readonly onClose: () => void;
  readonly onSaved: () => void;
  readonly onPendingChange: (pending: boolean) => void;
}) {
  const [key, setKey] = useState(policy?.policyKey ?? "");
  const [enabled, setEnabled] = useState(policy?.configuration.enabled ?? true);
  const [sample, setSample] = useState(policy?.configuration.selector.sampleKey ?? "");
  const [producer, setProducer] = useState(policy?.configuration.selector.producerDigest ?? "");
  const [runner, setRunner] = useState(policy?.configuration.selector.runnerClassDigest ?? "");
  const [counter, setCounter] = useState(policy?.configuration.counter ?? "elapsed");
  const [maximum, setMaximum] = useState(String(policy?.configuration.maximumUs ?? 300_000_000));
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState<string>();
  const controller = useRef<AbortController | undefined>(undefined);
  const submitted = useRef(false);
  useEffect(() => () => controller.current?.abort(), []);
  const [operation] = useState(() => crypto.randomUUID());
  const candidate = budgetCommandSchema.safeParse({
    installationId: scope.installationId,
    repositoryId: scope.repositoryId,
    policyKey: key,
    expectedRevision: policy?.revision ?? 0,
    operationId: operation,
    configuration: {
      enabled,
      selector: {
        sampleKey: sample,
        producerDigest: producer,
        method: "waited_children/v1",
        runnerClassDigest: runner || null,
      },
      counter,
      maximumUs: /^(0|[1-9][0-9]*)$/.test(maximum) ? Number(maximum) : NaN,
    },
  });
  const invalid = (Object.keys(FIELDS) as Field[]).filter(
    (field) =>
      !candidate.success && candidate.error.issues.some((issue) => issue.path.at(-1) === field),
  );
  async function submit() {
    if (!candidate.success || submitted.current || notice) return;
    submitted.current = true;
    const active = new AbortController();
    controller.current = active;
    setPending(true);
    onPendingChange(true);
    try {
      const result = await configureBudgetPolicy(candidate.data, session.csrfToken, active.signal);
      controller.current = undefined;
      if (active.signal.aborted) return;
      if (result.kind === "ready" && result.value.policy !== null) {
        onSaved();
      } else {
        setNotice(
          result.kind === "ready"
            ? {
                committed: "The write outcome could not be validated. Reload policies.",
                replayed: "The write outcome could not be validated. Reload policies.",
                revision_conflict: "The policy changed. Reload before editing again.",
                operation_conflict:
                  "The operation identity is already used. Reload before editing again.",
                capacity_reached:
                  "All 16 policy identities are allocated. Edit an existing policy.",
              }[result.value.outcome]
            : result.kind === "forbidden" || result.kind === "unauthenticated"
              ? "Configuration access was rejected. Check your session and reload."
              : "The write outcome is unknown. Reload policies before making another change.",
        );
      }
    } catch {
      if (!active.signal.aborted)
        setNotice("The write outcome is unknown. Reload policies before making another change.");
    } finally {
      controller.current = undefined;
      if (!active.signal.aborted) {
        setPending(false);
        onPendingChange(false);
      }
    }
  }
  return (
    <form
      className="economics-budget-editor"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <div className="economics-subheading">
        <h3>{policy ? `Edit ${policy.policyKey}` : "New budget policy"}</h3>
        <button
          type="button"
          className="icon-button"
          title="Close editor"
          aria-label="Close editor"
          onClick={notice === undefined ? onClose : onSaved}
          disabled={pending}
        >
          <X aria-hidden="true" />
        </button>
      </div>
      <fieldset disabled={pending || notice !== undefined}>
        <BudgetField
          field="policyKey"
          invalid={invalid}
          maxLength={128}
          value={key}
          onChange={(event) => setKey(event.target.value)}
          readOnly={policy !== undefined}
        />
        <BudgetField
          field="sampleKey"
          invalid={invalid}
          maxLength={128}
          value={sample}
          onChange={(event) => setSample(event.target.value)}
        />
        <BudgetField
          field="producerDigest"
          invalid={invalid}
          className="economics-budget-wide"
          maxLength={64}
          value={producer}
          onChange={(event) => setProducer(event.target.value)}
        />
        <BudgetField
          field="runnerClassDigest"
          invalid={invalid}
          className="economics-budget-wide"
          required={false}
          maxLength={64}
          value={runner}
          onChange={(event) => setRunner(event.target.value)}
        />
        <label>
          Counter
          <select
            value={counter}
            onChange={(event) => setCounter(event.target.value as typeof counter)}
          >
            {Object.entries(COUNTER_LABELS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <BudgetField
          field="maximumUs"
          invalid={invalid}
          inputMode="numeric"
          value={maximum}
          onChange={(event) => setMaximum(event.target.value)}
        />
        <label className="economics-budget-enabled">
          <input
            type="checkbox"
            checked={enabled}
            onChange={(event) => setEnabled(event.target.checked)}
          />
          Enabled
        </label>
      </fieldset>
      {invalid.length > 0 ? (
        <p className="economics-provenance" role="status">
          Complete these fields to save: {invalid.map((field) => FIELDS[field].label).join(", ")}.
        </p>
      ) : null}
      <div className="economics-actions">
        <span>Evaluation: newly accepted reports</span>
        <span>Expected revision {policy?.revision ?? 0}</span>
        <button
          type="submit"
          className="button button--compact"
          disabled={!candidate.success || pending || notice !== undefined}
        >
          <Save className="button-icon" aria-hidden="true" />
          {pending ? "Saving" : "Save policy"}
        </button>
      </div>
      {notice ? (
        <div className="economics-message" role="alert">
          <span>{notice}</span>
          <button type="button" className="button button--secondary" onClick={onSaved}>
            Reload policies
          </button>
        </div>
      ) : null}
    </form>
  );
}

function BudgetField({
  field,
  invalid,
  className,
  ...input
}: {
  readonly field: Field;
  readonly invalid: readonly Field[];
} & ComponentProps<"input">) {
  const id = useId();
  const { label, rule } = FIELDS[field];
  const rejected = input.value !== "" && invalid.includes(field);
  return (
    <div className={className}>
      <label>
        {label}
        <input
          required
          spellCheck={false}
          autoCapitalize="none"
          {...input}
          aria-invalid={rejected}
          aria-describedby={rejected ? id : undefined}
        />
      </label>
      {rejected ? (
        <p id={id} className="form-error">
          {rule}
        </p>
      ) : null}
    </div>
  );
}
