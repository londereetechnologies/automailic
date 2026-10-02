// INTEGRATION: This ambient declaration is a temporary stub so the Gmail side-panel
// entry typechecks in isolation while Lane A's PluginPanel.tsx does not yet exist
// in this worktree. Remove this file once Lane A lands and the real
// frontend/src/plugin/PluginPanel.tsx is present.
declare module "@/plugin/PluginPanel" {
  import type { PluginPanelProps } from "@/plugin/contract";
  export function PluginPanel(props: PluginPanelProps): JSX.Element;
}
