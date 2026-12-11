import { ApiError } from "@/lib/api";
import type { FolderNode } from "@/lib/types";

// Top-level folders every provider reserves (lower-cased). The server refuses to rename or
// delete these (and knows each provider's own precisely); the sidebar just doesn't offer to.
const SYSTEM_FOLDER_NAMES = new Set([
  "inbox", "sent", "sent items", "sent mail", "sent messages", "drafts", "trash",
  "deleted", "deleted items", "deleted messages", "junk", "junk email", "junk e-mail",
  "spam", "archive", "outbox", "all mail", "starred", "important",
  // Gmail's system labels, which its folder tree lists by id.
  "draft", "unread", "chat",
  // Outlook folders that only Exchange manages.
  "conversation history", "sync issues", "rss feeds",
]);

export function isSystemFolder(node: FolderNode): boolean {
  const id = node.id.toLowerCase();
  if (id.startsWith("[gmail]") || id.startsWith("[google mail]") || id.startsWith("category_")) return true;
  if (node.parent_id) return false; // "Projects/Archive" is the user's own
  return SYSTEM_FOLDER_NAMES.has(node.name.trim().toLowerCase()) || SYSTEM_FOLDER_NAMES.has(id);
}

// Every folder id in this subtree, the folder itself first.
export function folderSubtreeIds(node: FolderNode): string[] {
  return [node.id, ...(node.children ?? []).flatMap(folderSubtreeIds)];
}

export function flattenFolders(nodes: FolderNode[]): FolderNode[] {
  return nodes.flatMap((n) => [n, ...flattenFolders(n.children ?? [])]);
}

function countSubtree(node: FolderNode): { messages: number | null; subfolders: number } {
  let messages: number | null = node.total;
  let subfolders = 0;
  for (const child of node.children ?? []) {
    const inner = countSubtree(child);
    subfolders += 1 + inner.subfolders;
    messages = messages == null || inner.messages == null ? null : messages + inner.messages;
  }
  return { messages, subfolders };
}

function plural(n: number, word: string): string {
  return `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
}

// What deleting this folder does to the mail inside — which differs by provider — for the
// confirmation. `provider` is the mailbox's (MailboxSummary.provider).
export function folderDeleteWarning(provider: string | null | undefined, node: FolderNode): string {
  const { messages, subfolders } = countSubtree(node);
  const andSubs = subfolders ? ` and its ${plural(subfolders, "subfolder")}` : "";
  const mail = messages == null ? "the messages inside" : messages === 0 ? "" : `the ${plural(messages, "message")} inside`;
  switch ((provider ?? "").toLowerCase()) {
    case "imap":
    case "imap_smtp":
      return mail
        ? `This deletes “${node.name}”${andSubs} from the mail server, with ${mail}. They don’t go to Trash and can’t be recovered.`
        : `This deletes “${node.name}”${andSubs} from the mail server. It’s empty, so no mail is lost.`;
    case "gmail":
    case "gmail_api":
      return `This removes the “${node.name}” label${andSubs}. No mail is deleted: ${
        mail || "its messages"
      } stay in All Mail and under any other labels they have.`;
    case "graph":
    case "microsoft_graph":
      return `“${node.name}”${andSubs}${mail ? `, with ${mail},` : ""} moves to Deleted Items, where you can restore it.`;
    case "local":
      return mail
        ? `This deletes “${node.name}”${andSubs}. ${mail[0].toUpperCase()}${mail.slice(1)} ${messages === 1 ? "moves" : "move"} to Deleted.`
        : `This deletes “${node.name}”${andSubs}. It’s empty, so no mail moves.`;
    default:
      return `This deletes “${node.name}”${andSubs}. What happens to ${mail || "the mail inside"} depends on your mail provider.`;
  }
}

// The server's reason for refusing ({"detail": …} from the folder routes), else the error's.
export function folderErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    const payload = err.payload as { detail?: unknown } | undefined;
    if (payload && typeof payload.detail === "string" && payload.detail) return payload.detail;
  }
  return err instanceof Error && err.message ? err.message : "Something went wrong.";
}
