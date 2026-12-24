import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  test: {
    coverage: {
<<<<<<< HEAD
      // Measure every source file; only the generated contract and the mount point are exempt.
      exclude: ["src/api/generated.ts", "src/main.tsx"],
      include: ["src/**/*.{ts,tsx}"],
||||||| 08e4174
      exclude: ["src/api/generated.ts", "src/domain/**", "src/main.tsx"],
      include: [
        "src/api/**/*.ts",
        "src/features/auth/useControlPlaneSession.ts",
        "src/features/auth/sessionNavigation.ts",
        "src/features/ciEconomics/use*.ts",
        "src/features/ciEconomics/{History,Observation,BudgetPolicy}Editor.tsx",
        "src/features/workbench/use*.ts",
        "src/features/workbench/navigation.ts",
      ],
=======
      exclude: ["src/api/generated.ts", "src/domain/**", "src/main.tsx"],
      include: [
        "src/api/**/*.ts",
        "src/features/auth/useControlPlaneSession.ts",
        "src/features/auth/sessionNavigation.ts",
        "src/features/ciEconomics/use*.ts",
        "src/features/ciEconomics/{History,Observation,BudgetPolicy}Editor.tsx",
        "src/features/ciEconomics/{ArchiveBrowser,ArchiveGapRepair,ArchiveRetention,SourceDiscoveryPanel}.tsx",
        "src/features/workbench/use*.ts",
        "src/features/workbench/navigation.ts",
      ],
>>>>>>> lane/ui-economics
      provider: "v8",
      reporter: ["text", "json-summary"],
      reportsDirectory: "coverage",
      thresholds: {
        branches: 70,
        functions: 80,
        lines: 85,
        statements: 80,
        // A file without tests fails by name instead of disappearing into an aggregate.
        perFile: { lines: 40 },
        "src/api/activity/*.ts": {
          branches: 87,
          functions: 100,
          lines: 89,
          statements: 88,
        },
        "src/api/ciEconomics/*.ts": {
          branches: 88,
          functions: 97,
          lines: 94,
          statements: 92,
        },
        "src/api/configLifecycle/*.ts": {
          branches: 87,
          functions: 95,
          lines: 92,
          statements: 88,
        },
        "src/api/{configActivation,controlPlaneIdentity,repositoryAttestation}/{client,schema}.ts":
          {
            branches: 70,
            functions: 100,
            lines: 85,
            statements: 80,
          },
        "src/api/development/*.ts": {
          branches: 93,
          functions: 100,
          lines: 96,
          statements: 93,
        },
        "src/api/governanceBaseline/*.ts": {
          branches: 86,
          functions: 100,
          lines: 90,
          statements: 87,
        },
        "src/api/governanceComparison/*.ts": {
          branches: 85,
          functions: 100,
          lines: 87,
          statements: 85,
        },
        "src/api/governanceObservation/*.ts": {
          branches: 83,
          functions: 100,
          lines: 94,
          statements: 92,
        },
        "src/api/providerInventory/*.ts": {
          branches: 83,
          functions: 100,
          lines: 90,
          statements: 90,
        },
        "src/api/shared/boundedFetch.ts": {
          branches: 90,
          functions: 100,
          lines: 95,
          statements: 90,
        },
        "src/api/shared/{operationId,responseFailure,responseObservation}.ts": {
          branches: 95,
          functions: 100,
          lines: 95,
          statements: 95,
        },
        "src/api/workbench/*.ts": {
          branches: 98,
          functions: 100,
          lines: 100,
          statements: 98,
        },
        "src/api/workflowDiscovery/{client,manifestIdentity,policyProof,schema}.ts": {
          branches: 80,
          functions: 90,
          lines: 89,
          statements: 88,
        },
        "src/features/auth/sessionNavigation.ts": {
          branches: 95,
          functions: 100,
          lines: 93,
          statements: 93,
        },
        "src/features/auth/useControlPlaneSession.ts": {
          branches: 75,
          functions: 75,
          lines: 90,
          statements: 85,
        },
        "src/features/configuration/use*.ts": {
          branches: 82,
          functions: 85,
          lines: 89,
          statements: 87,
        },
        "src/features/configuration/*.tsx": {
          branches: 77,
          functions: 82,
          lines: 77,
          statements: 72,
        },
        "src/features/ciEconomics/{ArchiveGapRepair,ArchiveRetention,BudgetPolicyEditor,HistoryEditor,ObservationEditor,PurposeSettingsPanel,SourceDiscoveryPanel}.tsx":
          {
            branches: 81,
            functions: 85,
            lines: 85,
            statements: 82,
          },
        "src/features/workbench/navigation.ts": {
          branches: 95,
          functions: 100,
          lines: 95,
          statements: 95,
        },
        "src/features/workbench/{GovernanceBaselineApprovalControl,RepositoryActivationControl}.tsx":
          {
            branches: 90,
            functions: 88,
            lines: 92,
            statements: 90,
          },
        "src/features/workbench/use*.ts": {
          branches: 65,
          functions: 75,
          lines: 88,
          statements: 82,
        },
        "src/features/ciEconomics/use*.ts": {
          branches: 65,
          functions: 75,
          lines: 88,
          statements: 82,
        },
      },
    },
    environment: "jsdom",
    exclude: ["**/node_modules/**", "**/dist/**", "tests/browser/**", "tests/connected/**"],
    globals: true,
    setupFiles: ["./tests/setup.ts"],
  },
});
