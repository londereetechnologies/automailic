# Domain 14 — lane claim ledger

One file per lane: `14-<lane>.md` (e.g. `14-lane-c.md`). This is the durable, cross-turn record of
each lane's status and the hand-off the merge captain integrates from. Format and protocol are
defined in `../14-deployment-readiness.md` §8.

Status lifecycle: `CLAIMED → IN_PROGRESS → NEEDS_INTEGRATION → INTEGRATED | BLOCKED`. A lane agent
never sets `INTEGRATED` — only the merge captain (the orchestrating chat) does, after merging to the
`domain-14-deployment` trunk with the suite green.

Integration order: **C → B → H → D → G → F → V**, then **E2 (runbook) last**.
