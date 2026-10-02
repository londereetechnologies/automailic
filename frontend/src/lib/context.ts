import type { UiContext } from "@/lib/types";


const defaultFrameUrls = {
  workspace: "/ui",
  config_ui: "/ui",
};


export function readUiContext(): UiContext {
  const node = document.getElementById("automailic-ui-context");
  const payload = node?.textContent ? JSON.parse(node.textContent) : {};
  return {
    page_id: payload.page_id ?? "workspace",
    page_title: payload.page_title ?? "Automailic",
    surface: payload.surface,
    surface_label: payload.surface_label,
    heading: payload.heading,
    frame_urls: payload.frame_urls ?? defaultFrameUrls,
    default_tenant_id: payload.default_tenant_id,
    plugin_session_token: payload.plugin_session_token,
  } as UiContext;
}


export function getQueryParam(name: string): string | null {
  return new URLSearchParams(window.location.search).get(name);
}