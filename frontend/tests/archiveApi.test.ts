import { afterEach, expect, test, vi } from "vitest";
import {
  fetchArchiveDetail,
  fetchArchivePage,
  MAX_ARCHIVE_RESPONSE_BYTES,
} from "../src/api/ciEconomics/archiveReadClient";
import {
  type ArchiveDetailRead,
  archiveDetailReadSchema,
  archiveReadSchema,
} from "../src/api/ciEconomics/archiveReadSchema";
import {
  archiveAttemptDetailSchema,
  archiveRecordSchema,
} from "../src/api/ciEconomics/archiveRecordSchema";
import {
  applyArchiveRetention,
  previewArchiveRetention,
} from "../src/api/ciEconomics/archiveRetentionClient";
import {
  type RetentionPreview,
  type RetentionResult,
  retentionPreviewSchema,
  retentionResultSchema,
} from "../src/api/ciEconomics/archiveRetentionSchema";
import { economicsProxyRequestIsAdmitted } from "../src/api/development/economicsProxyPolicy";
import {
  archiveDetailPage,
  archiveDetailPayload,
  archiveJob,
  archivePage,
  archiveQuery,
  archiveRecord,
  retentionPreview,
} from "./archiveFixture";

afterEach(() => vi.unstubAllGlobals());
test.each(["records", "jobs", "gaps", "detail"] as const)(
  "archive %s request binds its query and private transport",
  async (kind) => {
    const query = archiveQuery(kind);
    const page = archivePage(query);
    const fetch = vi.fn(async (_request: Request) => Response.json(page));
    vi.stubGlobal("fetch", fetch);
    expect(await fetchArchivePage(query, null)).toEqual({ kind: "ready", value: page });
    const request = fetch.mock.calls[0]?.[0] as Request | undefined;
    expect(request?.credentials).toBe("same-origin");
    expect(request?.cache).toBe("no-store");
    expect(economicsProxyRequestIsAdmitted("GET", new URL(request?.url ?? ""))).toBe(true);
  },
);

test("detail request binds the selected attempt, generation and bounded transport", async () => {
  const query = archiveDetailPage().query;
  const page = archiveDetailPage(query);
  const fetch = vi.fn(async (_request: Request) => Response.json(page));
  vi.stubGlobal("fetch", fetch);
  expect(await fetchArchiveDetail(query)).toEqual({ kind: "ready", value: page });
  const request = fetch.mock.calls[0]?.[0] as Request | undefined;
  expect(new URL(request?.url ?? "").pathname).toBe(
    "/api/v2/economics/repositories/1/2/history/attempts/101/1/detail",
  );
  expect(new URL(request?.url ?? "").search).toBe("?generation=3");
  expect(request?.cache).toBe("no-store");
  expect(request?.credentials).toBe("same-origin");
  expect(economicsProxyRequestIsAdmitted(request?.method, new URL(request?.url ?? ""))).toBe(true);
});

test.each([
  { query: { ...archiveDetailPage().query, repositoryId: 9 } },
  { detailPayload: { ...archiveDetailPayload(), schemaVersion: "legacy" } },
])("rejects contradictory detail response %#", async (changes) => {
  const query = archiveDetailPage().query;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ ...archiveDetailPage(query), ...changes })),
  );
  expect((await fetchArchiveDetail(query)).kind).toBe("invalid-response");
});

test.each([
  ["installation", { installationId: 2 }],
  ["repository", { repositoryId: 1 }],
  ["generation", { generation: 4 }],
  ["workflow run", { workflowRunId: 102 }],
  ["run attempt", { runAttempt: 2 }],
] as const)("rejects a coherent detail response for another %s", async (_name, change) => {
  const selected = archiveDetailPage().query;
  const query = { ...selected, ...change };
  const page = archiveDetailPage(query);
  const attempt = {
    ...page.record.header.attempt,
    installationId: query.installationId,
    repositoryId: query.repositoryId,
    workflowRunId: query.workflowRunId,
    runAttempt: query.runAttempt,
  };
  page.record.header.attempt = attempt;
  if (page.detailPayload) page.detailPayload.attempt = attempt;
  expect(archiveDetailReadSchema.safeParse(page).success).toBe(true);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(page)),
  );
  expect((await fetchArchiveDetail(query)).kind).toBe("ready");
  expect((await fetchArchiveDetail(selected)).kind).toBe("invalid-response");
});

test.each(["not_imported", "retained", "expired"] as const)(
  "accepts unavailable detail with null payload and %s retention",
  async (state) => {
    const page = archiveDetailPage();
    page.detailPayload = null;
    page.detail =
      state === "not_imported"
        ? archiveRecord().detail
        : {
            ...page.detail,
            state,
            content: state === "expired" ? "expired" : "unavailable_format",
          };
    page.record.detail = page.detail;
    if (state === "expired") page.observedAt = "2026-10-12T10:00:00Z";
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(page)),
    );
    expect(await fetchArchiveDetail(page.query)).toEqual({ kind: "ready", value: page });
  },
);

test("admits a conflicting retained parent without detail content", async () => {
  const page = archiveDetailPage();
  page.record.hasConflict = true;
  page.detailPayload = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(page)),
  );
  expect(await fetchArchiveDetail(page.query)).toEqual({ kind: "ready", value: page });
});

const invalidDetailBindings: readonly [string, (page: ArchiveDetailRead) => void][] = [
  [
    "not imported",
    (page) => {
      page.detail = archiveRecord().detail;
    },
  ],
  [
    "expired state",
    (page) => {
      page.detail = { ...page.detail, state: "expired", content: "expired" };
    },
  ],
  [
    "foreign head",
    (page) => {
      page.record.header.attempt = { ...page.record.header.attempt, headSha: "b".repeat(40) };
    },
  ],
  [
    "partial parent",
    (page) => {
      page.record.header.population = "partial";
      page.record.header.providerJobTotal = 2;
    },
  ],
  [
    "conflict population",
    (page) => {
      page.record.header.population = "conflict";
    },
  ],
  [
    "conflict flag",
    (page) => {
      page.record.hasConflict = true;
    },
  ],
  [
    "expiry boundary",
    (page) => {
      page.observedAt = "2026-10-12T10:00:00Z";
    },
  ],
  [
    "past expiry",
    (page) => {
      page.observedAt = "2026-10-12T10:00:00.000001Z";
    },
  ],
  [
    "future detail import",
    (page) => {
      page.detail = {
        ...page.detail,
        firstImportedAt: "2026-09-12T10:00:00.000001Z",
        expiresAt: "2026-10-12T10:00:00.000001Z",
      };
    },
  ],
  [
    "future record import",
    (page) => {
      page.record.firstImportedAt = "2026-09-12T10:00:00.000001Z";
    },
  ],
  [
    "future run creation",
    (page) => {
      page.record.header.runCreatedAt = "2026-09-12T10:00:00.000001Z";
    },
  ],
];

test.each(invalidDetailBindings)("rejects payload with %s", async (_name, change) => {
  const page = archiveDetailPage();
  change(page);
  page.record.detail = page.detail;
  expect(archiveRecordSchema.safeParse(page.record).success).toBe(true);
  expect(archiveAttemptDetailSchema.safeParse(page.detailPayload).success).toBe(true);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(page)),
  );
  expect((await fetchArchiveDetail(page.query)).kind).toBe("invalid-response");
});

test("admits retained detail one microsecond before logical expiry", async () => {
  const page = { ...archiveDetailPage(), observedAt: "2026-10-12T09:59:59.999999Z" };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(page)),
  );
  expect(await fetchArchiveDetail(page.query)).toEqual({ kind: "ready", value: page });
});

test.each([
  ["GET", "/history/attempts/101/1/detail"],
  ["GET", "/history/attempts/101/1/detail?generation=3&generation=3"],
  ["GET", "/history/attempts/101/1/detail?generation=3&cursor=x"],
  ["GET", "/history/attempts/101/1/detail?generation=0"],
  ["GET", "/history/attempts/101/1/detail?generation=3.0"],
  ["GET", "/history/attempts/101/1/detail?generation=9007199254740992"],
  ["GET", "/history/attempts/9007199254740992/1/detail?generation=3"],
  ["GET", "/history/attempts/101/9007199254740992/detail?generation=3"],
  ["GET", "/history/attempts/0/1/detail?generation=3"],
  ["GET", "/history/attempts/101/01/detail?generation=3"],
  ["GET", "/history/attempts/101/1/detail/extra?generation=3"],
  ["POST", "/history/attempts/101/1/detail?generation=3"],
  ["PUT", "/history/attempts/101/1/detail?generation=3"],
])("detail proxy rejects %s %s", (method, path) => {
  expect(
    economicsProxyRequestIsAdmitted(
      method,
      new URL(`https://local.test/api/v2/economics/repositories/1/2${path}`),
    ),
  ).toBe(false);
});

test.each([
  { query: { ...archiveQuery(), repositoryId: 1 } },
  { query: { ...archiveQuery(), generation: 4 } },
  { query: { ...archiveQuery(), workflowId: 18 } },
  { records: [archiveRecord(), archiveRecord()] },
  { records: [{ ...archiveRecord(), header: { ...archiveRecord().header, providerJobTotal: 2 } }] },
  { jobs: [archiveJob()] },
  { observedAt: "2020-01-01T00:00:00Z" },
  { records: [], nextCursor: "continuation" },
  { nextCursor: "x".repeat(4097) },
  { providerCompleteness: "complete" },
  { extra: true },
])("rejects contradictory archive response %#", async (changes) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ ...archivePage(), ...changes })),
  );
  expect((await fetchArchivePage(archiveQuery(), null)).kind).toBe("invalid-response");
});

test("expired cursor is recoverable but never a successful empty page", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ ok: false, error: "stale_cursor" }, { status: 409 })),
  );
  expect(await fetchArchivePage(archiveQuery(), "cursor")).toEqual({
    kind: "unavailable",
    reason: "stale_cursor",
  });
});

test("retention preview and exact replay preserve reviewed effects", async () => {
  const reviewed = retentionPreview();
  const command = {
    selection: reviewed.preview.selection,
    reviewedDigest: reviewed.reviewedDigest,
    operationId: "operation",
  };
  const result = {
    outcome: "replayed",
    operationId: "operation",
    preview: reviewed.preview,
    dataRevision: 6,
  };
  const fetch = vi.fn(async (request: Request) =>
    Response.json(new URL(request.url).pathname.endsWith("preview") ? reviewed : result),
  );
  vi.stubGlobal("fetch", fetch);
  expect((await previewArchiveRetention(command.selection)).kind).toBe("ready");
  expect(await applyArchiveRetention(command, reviewed, "c".repeat(43))).toEqual({
    kind: "ready",
    value: result,
  });
  expect(fetch.mock.calls[1]?.[0].headers.get("x-csrf-token")).toBe("c".repeat(43));
  expect(await fetch.mock.calls[1]?.[0].json()).toEqual(command);
  expect(
    (
      await applyArchiveRetention(
        { ...command, reviewedDigest: "a".repeat(64) },
        reviewed,
        "c".repeat(43),
      )
    ).kind,
  ).toBe("invalid-response");
  expect(fetch).toHaveBeenCalledTimes(2);
});

test.each([
  [6, "ready"],
  [9, "ready"],
  [5, "invalid-response"],
  [null, "invalid-response"],
] as const)("a retention receipt at data revision %s is %s", async (dataRevision, kind) => {
  const reviewed = retentionPreview();
  const command = {
    selection: reviewed.preview.selection,
    reviewedDigest: reviewed.reviewedDigest,
    operationId: "operation",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        outcome: "committed",
        operationId: "operation",
        preview: reviewed.preview,
        dataRevision,
      }),
    ),
  );
  expect((await applyArchiveRetention(command, reviewed, "c".repeat(43))).kind).toBe(kind);
});

test.each([
  { releasedBytes: 1 },
  { deletedDetails: 1 },
  { statisticsPreserved: false },
  { effects: [] },
])("retention preview accounting is causal %#", (changes) => {
  const value = retentionPreview();
  expect(
    retentionPreviewSchema.safeParse({ ...value, preview: { ...value.preview, ...changes } })
      .success,
  ).toBe(false);
});

function deletionPreview(workflowRunId = 101): RetentionPreview {
  const value = retentionPreview();
  const key = { workflowRunId, runAttempt: 1 };
  const { detail } = archiveDetailPage();
  const selection = { ...value.preview.selection, keys: [key] };
  return {
    ...value,
    preview: {
      ...value.preview,
      selection,
      effects: [
        {
          key,
          before: detail,
          after: { ...detail, state: "expired", content: "expired" },
          payloadBytes: 7,
          deletePayload: true,
        },
      ],
      releasedBytes: 7,
      deletedDetails: 1,
    },
  };
}

function deletionReceipt(changes: Partial<RetentionResult> = {}): RetentionResult {
  return {
    outcome: "committed",
    operationId: "operation",
    preview: deletionPreview().preview,
    dataRevision: 6,
    ...changes,
  };
}

function applyDeletion(selection = deletionPreview().preview.selection) {
  const reviewed = deletionPreview();
  return applyArchiveRetention(
    { selection, reviewedDigest: reviewed.reviewedDigest, operationId: "operation" },
    reviewed,
    "c".repeat(43),
  );
}

const refusedDeletion = {
  outcome: "revision_conflict",
  preview: null,
  dataRevision: null,
} as const;

test.each([
  ["committed deletion", deletionReceipt(), 200],
  ["replayed deletion", deletionReceipt({ outcome: "replayed" }), 200],
  ["deletion during an unrelated import", deletionReceipt({ dataRevision: 7 }), 200],
  ["revision refusal", deletionReceipt(refusedDeletion), 409],
] as const)("admits the exact %s receipt", async (_name, receipt, status) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(receipt, { status })),
  );
  expect(await applyDeletion()).toEqual({ kind: "ready", value: receipt });
});

test.each([
  ["another operation", deletionReceipt({ operationId: "other" }), 200],
  ["another operation refusal", deletionReceipt({ ...refusedDeletion, operationId: "other" }), 409],
  ["another reviewed effect", deletionReceipt({ preview: deletionPreview(102).preview }), 200],
  ["an unchanged data revision", deletionReceipt({ dataRevision: 5 }), 200],
  ["a conflict status", deletionReceipt(), 409],
  ["a refusal with a success status", deletionReceipt(refusedDeletion), 200],
] as const)("rejects a coherent retention receipt with %s", async (_name, receipt, status) => {
  expect(retentionResultSchema.safeParse(receipt).success).toBe(true);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(receipt, { status })),
  );
  expect(await applyDeletion()).toEqual({ kind: "invalid-response" });
});

test("does not send a selection that differs from the reviewed preview", async () => {
  const fetch = vi.fn(async () => Response.json(deletionReceipt()));
  vi.stubGlobal("fetch", fetch);
  expect(await applyDeletion(deletionPreview(102).preview.selection)).toEqual({
    kind: "invalid-response",
  });
  expect(fetch).not.toHaveBeenCalled();
});

test("retention preview binds the requested selection and one effect per selected key", async () => {
  const requested = deletionPreview();
  const foreign = deletionPreview(102);
  expect(retentionPreviewSchema.safeParse(foreign).success).toBe(true);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(foreign)),
  );
  expect((await previewArchiveRetention(foreign.preview.selection)).kind).toBe("ready");
  expect((await previewArchiveRetention(requested.preview.selection)).kind).toBe(
    "invalid-response",
  );
  expect(
    retentionPreviewSchema.safeParse({
      ...requested,
      preview: { ...requested.preview, effects: foreign.preview.effects },
    }).success,
  ).toBe(false);
});

test("job and detail pages reject foreign populations and inconsistent retention", () => {
  const jobs = archivePage(archiveQuery("jobs"));
  expect(archiveReadSchema.safeParse({ ...jobs, jobs: [archiveJob(), archiveJob()] }).success).toBe(
    false,
  );
  const detail = archivePage(archiveQuery("detail"));
  expect(
    archiveReadSchema.safeParse({ ...detail, detail: { ...detail.detail, state: "retained" } })
      .success,
  ).toBe(false);
});

test.each([
  ["GET", "/history/archive/records?generation=3&limit=51"],
  ["GET", "/history/archive/jobs?generation=3"],
  ["GET", "/history/archive/records?generation=3&generation=3"],
  ["GET", "/history/archive/records?generation=3&actor=admin"],
  ["GET", "/history/archive/records?generation=3.0"],
  ["POST", "/history/archive/records?generation=3"],
  [
    "GET",
    "/history/analytics?generation=3&createdFrom=2026-01-01T00:00:00Z&createdUntil=2026-01-03T00:00:00Z&installationId=999",
  ],
])("proxy rejects %s %s", (method, path) => {
  expect(
    economicsProxyRequestIsAdmitted(
      method,
      new URL(`https://local.test/api/v2/economics/repositories/1/2${path}`),
    ),
  ).toBe(false);
});

test("a full admitted escaped-label page fits the finite archive transport budget", async () => {
  const query = archiveQuery("jobs");
  const labels = Array.from(
    { length: 32 },
    (_, index) => "\u0001".repeat(127) + String.fromCharCode(32 + index),
  );
  const record = archiveRecord();
  const page = {
    ...archivePage(query),
    records: [{ ...record, jobCount: 50, header: { ...record.header, providerJobTotal: 50 } }],
    jobs: Array.from({ length: 50 }, (_, index) => ({
      ...archiveJob(),
      providerJobId: 301 + index,
      labels,
    })),
  };
  const raw = JSON.stringify(page);
  expect(new TextEncoder().encode(raw).length).toBeGreaterThan(1024 * 1024);
  expect(new TextEncoder().encode(raw).length).toBeLessThan(MAX_ARCHIVE_RESPONSE_BYTES);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(raw, { headers: { "content-type": "application/json" } })),
  );
  expect((await fetchArchivePage(query, null)).kind).toBe("ready");
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(raw + " ".repeat(MAX_ARCHIVE_RESPONSE_BYTES), {
          headers: { "content-type": "application/json" },
        }),
    ),
  );
  expect((await fetchArchivePage(query, null)).kind).toBe("invalid-response");
});
