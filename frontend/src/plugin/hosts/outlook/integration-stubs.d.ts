/**
 * INTEGRATION: Ambient module stub for @/plugin/PluginPanel.
 *
 * Lane A (shared panel) owns the real frontend/src/plugin/PluginPanel.tsx.
 * This stub exists solely so Lane C's taskpane.tsx typechecks in isolation
 * while PluginPanel.tsx has not yet landed in this worktree.
 *
 * DELETE THIS FILE once Lane A's PluginPanel.tsx is merged into the branch.
 * The real module will satisfy the import; keeping the stub would cause a
 * "duplicate identifier" error.
 */

declare module "@/plugin/PluginPanel" {
  import type { PluginPanelProps } from "@/plugin/contract";
  export function PluginPanel(props: PluginPanelProps): JSX.Element;
}
