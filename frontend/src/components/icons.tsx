import type { SVGProps } from "react";

// Shared inline SVG glyphs. Each accepts standard SVG props (so callers set size via
// width/height or className, plus aria-label/aria-hidden as needed) over sensible
// defaults. Consolidated here to kill the copies that had drifted across feature files.

export function PaperclipIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
    </svg>
  );
}

export function SparkleIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" {...props}>
      <path d="M12 1.5l2.3 6.2 6.2 2.3-6.2 2.3L12 18.5l-2.3-6.2L3.5 10l6.2-2.3L12 1.5z" />
      <path d="M19 14l.9 2.4 2.4.9-2.4.9L19 20.6l-.9-2.4-2.4-.9 2.4-.9L19 14z" />
    </svg>
  );
}

export function LinkIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <path d="M9 14a5 5 0 0 0 7.07 0l2.83-2.83a5 5 0 0 0-7.07-7.07l-1.41 1.41" />
      <path d="M15 10a5 5 0 0 0-7.07 0L5.1 12.83a5 5 0 0 0 7.07 7.07l1.41-1.41" />
    </svg>
  );
}

export function PencilIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true" {...props}>
      <path d="M11 2l3 3-8 8H3v-3l8-8z" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
    </svg>
  );
}

export function PaperPlaneIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true" {...props}>
      <path d="M2 8l12-5-5 12-2-5-5-2z" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
    </svg>
  );
}

export function SecureLockIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg width="13" height="13" viewBox="0 0 16 16" aria-hidden="true" {...props}>
      <path
        d="M4 7V5a4 4 0 118 0v2m-9 0h10a1 1 0 011 1v5a1 1 0 01-1 1H3a1 1 0 01-1-1V8a1 1 0 011-1z"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

// --- Signal icon set additions: one stroke style (1.75px, round caps), 24-unit grid. -----

function Stroke({ children, ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      {children}
    </svg>
  );
}

export function MenuIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M4 7h16M4 12h16M4 17h16" /></Stroke>;
}

export function PlusIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M12 5v14M5 12h14" /></Stroke>;
}

export function SearchIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><circle cx="11" cy="11" r="6" /><path d="M20 20l-4.5-4.5" /></Stroke>;
}

export function ImageIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <Stroke {...props}>
      <rect x="4" y="5" width="16" height="14" rx="1.5" />
      <circle cx="9" cy="10" r="1.5" />
      <path d="M20 16l-5-5-7 8" />
    </Stroke>
  );
}

export function ArrowUpIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M12 19V5M6 11l6-6 6 6" /></Stroke>;
}

export function ArrowDownIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M12 5v14M6 13l6 6 6-6" /></Stroke>;
}

export function ExternalLinkIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M14 4h6v6M20 4l-9 9" /><path d="M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5" /></Stroke>;
}

export function EyeIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6S2 12 2 12z" /><circle cx="12" cy="12" r="3" /></Stroke>;
}

export function BoltIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z" /></Stroke>;
}

export function CheckIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M5 12l4 4L19 6" /></Stroke>;
}

export function CloseIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M6 6l12 12M18 6L6 18" /></Stroke>;
}

export function RulesIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M4 6h16M4 12h10M4 18h7" /></Stroke>;
}

export function InboxIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M3 13h5l2 3h4l2-3h5" /><path d="M5 5h14l2 8v6H3v-6z" /></Stroke>;
}

export function ChatIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M4 5h16v11H9l-5 4z" /></Stroke>;
}

export function ReplyIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M9 7L4 12l5 5" /><path d="M4 12h9a7 7 0 0 1 7 7v1" /></Stroke>;
}

export function ForwardIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M15 7l5 5-5 5" /><path d="M20 12h-9a7 7 0 0 0-7 7v1" /></Stroke>;
}

export function BellIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M6 16V11a6 6 0 0 1 12 0v5l2 2H4z" /><path d="M10 21h4" /></Stroke>;
}

// A document page with a folded corner — generic file / PDF chips.
export function FileIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M14 3H7a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V7z" /><path d="M14 3v4h4" /><path d="M9 13h6M9 17h4" /></Stroke>;
}

export function DownloadIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M12 4v11M7 10l5 5 5-5" /><path d="M5 20h14" /></Stroke>;
}

export function ChevronDownIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M6 9l6 6 6-6" /></Stroke>;
}

// A command prompt (">_") — work handed to a local coding agent.
export function TerminalIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><rect x="3" y="4" width="18" height="16" rx="1.5" /><path d="M7 9l3 3-3 3" /><path d="M12 15h5" /></Stroke>;
}

// A power plug — a hosted tool service (MCP) the user connects by signing in.
export function PlugIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M9 3v5M15 3v5" /><path d="M6 8h12v3a6 6 0 0 1-12 0z" /><path d="M12 17v4" /></Stroke>;
}

// --- connections --- one person (the Connections screen's "Your accounts").
export function PersonIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><circle cx="12" cy="8" r="3.5" /><path d="M5 20a7 7 0 0 1 14 0" /></Stroke>;
}

// A clockwise arrow closing on itself — check for new mail now ("Sync now").
export function RefreshIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M20 12a8 8 0 1 1-2.34-5.66L20 8.5" /><path d="M20 4v4.5h-4.5" /></Stroke>;
}

// --- thread actions --- the open thread's toolbar (archive, trash, read, star, move).
export function ArchiveIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><rect x="3" y="4" width="18" height="4" rx="1" /><path d="M5 8v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8" /><path d="M10 12h4" /></Stroke>;
}

export function TrashIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M4 7h16" /><path d="M10 4h4" /><path d="M6 7l1 12a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-12" /><path d="M10 11v5M14 11v5" /></Stroke>;
}

// A closed envelope — mark the thread unread (or, with a dot, read).
export function EnvelopeIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><rect x="3" y="5" width="18" height="14" rx="1.5" /><path d="M3.5 6.5L12 13l8.5-6.5" /></Stroke>;
}

// An opened envelope — mark the thread read.
export function EnvelopeOpenIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M3 10l9-6 9 6v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z" /><path d="M3.5 10.5L12 16l8.5-5.5" /></Stroke>;
}

// A five-point star; pass fill="currentColor" for a starred (flagged) message.
export function StarIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z" /></Stroke>;
}

// A folder with an arrow into it — "Move to…".
export function FolderMoveIcon(props: SVGProps<SVGSVGElement>) {
  return <Stroke {...props}><path d="M3 7a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z" /><path d="M10 13.5h6M13.5 11l2.5 2.5-2.5 2.5" /></Stroke>;
}
