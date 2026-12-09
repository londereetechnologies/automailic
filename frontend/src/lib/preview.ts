// Which preview text a message shows, by where it is shown.
//
// A message carries up to three previews (backend: message_digest.py):
// - `snippet`: the opening of its visible text, always present ("dumb" ingestion);
// - `summary`: at most two sentences, written by a model after ingest;
// - `brief`: one sentence of at most 20 words (the message itself when it is that short).
//
// - "turn": shown as one turn among the thread's other messages → brief > summary > snippet.
// - "standalone": shown out of context, without the rest of its thread → summary > snippet.
// - "search": a search result row → summary > snippet (callers that render search hits
//   show the hits instead).

export interface PreviewFields {
  snippet?: string | null;
  summary?: string | null;
  brief?: string | null;
}

export type PreviewContext = "turn" | "standalone" | "search";

const ORDER: Record<PreviewContext, (keyof PreviewFields)[]> = {
  turn: ["brief", "summary", "snippet"],
  standalone: ["summary", "snippet"],
  search: ["summary", "snippet"],
};

export function previewText(message: PreviewFields | null | undefined, context: PreviewContext): string {
  if (!message) return "";
  for (const field of ORDER[context]) {
    const value = message[field]?.trim();
    if (value) return value;
  }
  return "";
}

/** The inbox row preview: a one-message thread reads as that message's turn
 * (brief > summary > snippet); a longer thread shows its latest message on its own
 * (summary > snippet). */
export function threadRowPreview(latest: PreviewFields, messageCount: number): string {
  return previewText(latest, messageCount > 1 ? "standalone" : "turn");
}
