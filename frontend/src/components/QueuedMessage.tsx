// A message the user typed while the agent was working — shown immediately as a
// pending bubble, posted the instant the current run finishes (type-ahead queue).
export function QueuedMessage({ text }: { text: string }) {
  return (
    <div className="flex justify-end">
      <div
        className="max-w-[85%] rounded-2xl px-4 py-2.5 text-sm opacity-60"
        style={{ background: "var(--ac-user-bubble)", color: "var(--ac-user-bubble-text)" }}
      >
        <p className="whitespace-pre-wrap">{text}</p>
        <p className="mt-1 text-[10px] opacity-80">Queued · sends after this turn</p>
      </div>
    </div>
  );
}
