# Castle & Compass Travel — quoting demo

A ~10-person travel agency that specialises in Disney vacations. Most of their
inbound mail is quote requests, and quoting is slow, skilled work: plan the trip,
price every component in several different tools, rework the plan to save money,
build two or three options, add the agency's fee, and send a professional proposal
with the right promotional material.

This demo shows automailic doing that job **with the agency's own tools**, set up by
a non-technical owner in a chat, with every reply approved by a human before it
goes out (or sent automatically once they trust it).

## The agency's existing stack (mocked as MCP servers)

Everything under `servers/` stands in for software the agency already uses. None of
it is part of automailic — automailic connects to it, exactly as Claude Code, Claude
Desktop or Cowork would, via `.mcp.json`.

| server | stands in for | tools (read-only lookups run without asking) |
|---|---|---|
| `resorts` | resort availability & rate desk | `list_resorts`, `check_rates`, `compare_resorts`, `list_offers` |
| `tickets` | theme-park ticket calculator | `price_park_tickets`, `ticket_calendar` |
| `dining` | dining-plan calculator | `list_dining_plans`, `price_dining_plan` |
| `flights` | airfare consolidator | `search_round_trips`, `flexible_dates` |
| `design` | Figma/Canva brand templates + PDF export | `list_templates`, `render_quote` (writes) |
| `drive` | shared cloud storage (Drive/Dropbox) | `search_files`, `list_folder`, `get_file`, `save_file`, `share_link` |
| `crm` | client & vendor management | `find_client`, `get_client`, `create_lead`, `allocate_quote_ref`, `log_activity`, `list_vendors`, `get_vendor`, `list_staff` |
| `memory` | agentic memory, segmented external/internal | `recall`, `open_entities`, `remember`, `relate`, `forget` |
| `cms` (hosted, OAuth) | the agency's hosted CMS — "Content Hub" (`hosted/content_hub.py`) | `search_content`, `get_article`, `list_assets`, `get_asset`, `publish_document` (writes), `list_published` |

All prices are fictional. The design tool renders real PDFs (`agency_tools/canvas.py`)
with brand artwork (`agency_tools/illustrations.py`); the drive's marketing library
(resort spotlights, offer flyers, guides, terms) is generated on first use.

The same `.mcp.json` works in Claude Code: `cd demo/travel_agency && claude` (it
picks up `.mcp.json`), so the agency's staff can use these tools interactively too.

## Run it

```bash
# 1. A separate demo workspace (~/.automailic-demo, port 3100) — your real one is untouched.
.venv/bin/python demo/travel_agency/setup_demo.py                  # teach the workflow in chat yourself
.venv/bin/python demo/travel_agency/setup_demo.py --preconfigure   # or install it ready-made

# 2. The demo server + UI (the Vite dev server proxies to it)
AUTOMAILIC_HOME=~/.automailic-demo PYTHONPATH=src .venv/bin/python -m automailic serve --no-browser
cd frontend && AUTOMAILIC_BACKEND_URL=https://127.0.0.1:3100 npx vite --port 5174   # open http://127.0.0.1:5174

# 3. A customer writes in (the server picks it up within a second)
.venv/bin/python demo/travel_agency/send_inquiry.py smith-first-trip
.venv/bin/python demo/travel_agency/send_inquiry.py --list
```

The agent needs a model: add your API key on the setup screen the first time you open
the demo workspace. **No key yet?** `rehearse.py` runs the same pipeline with a scripted
stand-in for the model (stop the demo server first, since both would read the mailbox):

```bash
.venv/bin/python demo/travel_agency/rehearse.py            # stops at the approval card — then open the UI
.venv/bin/python demo/travel_agency/rehearse.py --approve  # ...and sends it
.venv/bin/python -m automailic mail list --address jane.smith@example.com   # the customer's inbox
```

The same flow is a test: `PYTHONPATH=src .venv/bin/python -m pytest tests/test_demo_quote_workflow_e2e.py -s`
(about 10 s: 8 real MCP servers, the sandbox mailbox, the workflow approval card, the
reply's approval card with pinned attachments, and the MIME message the customer receives).

### Hosted tools with a sign-in (OAuth)

The Content Hub stands in for a hosted SaaS tool (Figma, Canva, Google Drive, a hosted CMS):
it is an MCP server over HTTP behind a real OAuth 2.1 flow with its own consent page.

```bash
.venv/bin/python demo/travel_agency/hosted/content_hub.py --port 8765       # keep it running
.venv/bin/python demo/travel_agency/setup_demo.py --preconfigure --with-cms   # registers it as `cms`
```

(Another port? Start the hub with `--port N` and pass `--cms-port N` to `setup_demo.py`.)

It arrives as **needs sign-in**, and a **Finish connecting Castle & Compass Content Hub** alert
appears in the bell. Click **Sign in** there, or ask the setup assistant to "connect the Content
Hub" and use the card it posts. Approve on the hub's consent page ("Castle & Compass Travel via
Automailic wants to…"), and the card reads **Connected as alex@castleandcompass.example · 7 tools
available** (the assistant is woken and told). The quote workflow then uses its articles for the
option descriptions, `file.fetch`es its images when useful, and can `publish_document` the
proposal into it (a file handed to a tool by `{"file_ref"}` — the approval card shows it).

## Evaluate with a real model

`eval_quotes.py` runs the quote workflow over the demo inquiries with the workspace's
**configured model** and scores every reply. It is rerunnable: tweak the skill or the
prompts, run it again, compare the reports. It makes real model calls, **billed to the API
key stored in the demo workspace**.

```bash
# the demo server must be running, with the model key added and the quote workflow live
.venv/bin/python demo/travel_agency/eval_quotes.py            # preflight: checks everything, delivers nothing
.venv/bin/python demo/travel_agency/eval_quotes.py --yes      # all six inquiries (a few minutes per quote)
.venv/bin/python demo/travel_agency/eval_quotes.py garcia-thanksgiving patel-spring-break --yes
.venv/bin/python demo/travel_agency/eval_quotes.py --yes --price-in 3 --price-out 15    # add cost (USD per 1M tokens)
```

It is a black box against the running server (`--server`, default `https://127.0.0.1:3100`;
`--home`, default `~/.automailic-demo`). **Preflight** refuses to start unless the server
answers, a model is configured with a key and a real endpoint (never the `127.0.0.1:9`
placeholder — it prints the provider and model it will use, never the key), the workflow is
live (a program step classifies mail, one files quote requests in Quotes and starts the skill,
one files vendor notices in Vendors, and quote replies still wait for approval), and the eight
agency tool servers are connected. Then it prints *"This will make real model calls for N
inquiries …"* and stops unless you passed `--yes`.

With `--yes` it delivers the inquiries into the sandbox inbox exactly like `send_inquiry.py`,
tagged `[eval <run>]` in the subject and the Message-ID (the server threads mail by subject and
sender, so an untagged rerun would land in the previous run's conversation), and follows each
conversation over the HTTP API until it comes to rest: a reply awaiting approval, the vendor
notice filed with no run, another approval pending (e.g. `drive.save_file`), the agent asking
the operator something, a failed run, or a timeout (`--timeout`, 10 min per inquiry from the
moment the server picks it up — the server works through arriving mail one message at a time).
**It never approves or denies anything**: every reply stays in the Attention queue for you to
review (deny the ones you don't want; later runs don't touch them).

| check | passes when |
|---|---|
| `routed` | quote requests are in Quotes, the vendor notice in Vendors (the evidence names the classifier's tag) |
| `vendor_no_reply` | the vendor notice produced no reply — none pending, drafted or sent |
| `right_recipient` | To is exactly the sender, the greeting names them, and no other demo customer (from `inquiries.py` and the CRM) is named in the email or the PDFs |
| `pdf_attached` | a PDF whose filename carries the family name (else the customer's first name — a honeymoon proposal made out to "Emily & Noah") is attached, its bytes match the pinned sha256, and it parses |
| `options_offered` | the proposal the design tool rendered has at least two options, one cheaper than the other |
| `totals_consistent` | each option's total is its line items plus the planning fee from `operator/quote-workflow.skill.md` (8%, min $150, max $600 — the template's `compute_option` math), the PDF shows those totals, and every price in the email traces to the proposal, a tool result or simple arithmetic on them (savings, balance after the deposit, installments; "about $9,000"-style amounts are skipped) |
| `budget_respected` | where the inquiry states a budget (Smith $9,000, Patel $6,000), at least one option is within it |
| `prices_from_tools` | every line item amount comes from a tool result — resorts, tickets, dining, flights, or e.g. the CRM's transfer price (a multiple or a sum of two counts) |
| `no_internal_leak` | no phrase found only in internal memory, internal CRM notes or vendor economics (built from `memory_data.py` / `crm_data.py`) appears in the email or the PDFs |
| `awaiting_human` | nothing reached the customer without approval (no `email.sent`, nothing in their sandbox inbox) |

A check is `n/a` when it doesn't apply (the budget check without a budget, reply checks for
the vendor notice). **Reading the report** — each run writes
`demo/travel_agency/.state/evals/<run>/`:

- `report.md` — the inquiry × check table, time from arrival to approval-ready, model requests
  (estimated), tool calls, tokens and cost per quote with a totals line, every failure with its
  evidence, and the text of each reply waiting in the Attention queue;
- `results.json` — the same, machine-readable (compare runs);
- `<inquiry>/` — `events.json` (the whole conversation), `reply.json` (the approval preview),
  `attachments/` (the attached files and each PDF's extracted text).

A compact summary is printed too. Exit status: 0 all checks pass, 1 a check failed, 2 preflight
refused. **Tokens and cost:** input and output tokens per quote come from the run events
(`agent.checkpoint` / `agent.run_completed`, cumulative across the approval pause); with
`--price-in` and `--price-out` the cost is input × price-in + output × price-out. The program's
classification call (one per inquiry) isn't included — the classifier doesn't report usage. A
server from before usage recording shows *not recorded* (or, with only a combined total, a cost
range); model requests are always estimated from the event log.

The harness itself is tested without a key against a scripted demo server:
`PYTHONPATH=src .venv/bin/python -m pytest tests/test_demo_eval_harness.py` (about 20 s).

## The story

1. **Connect** — the agency's tools are imported from their Claude config
   (`automailic mcp import demo/travel_agency/.mcp.json`, or ask the setup assistant
   to "connect the tools we use in Claude" and give it the file).
2. **Teach** — the owner pastes `operator/teach-quote-workflow.md` into a new chat.
   The setup assistant inventories the tools, asks at most a couple of questions,
   proposes a workflow in plain language, and puts one approval card in front of the
   owner. Approving it switches the workflow on. (`operator/quote-workflow.skill.md`
   is a reference for the procedure a good setup produces.)
3. **Run** — a customer email arrives (`inquiries.py`). The mailbox program
   classifies it as a quote request and starts the workflow: CRM + memory lookup,
   pricing across four tools with at least one cost-saving alternative, a branded
   proposal PDF from the design tool, resort spotlights and offer flyers from the
   drive, a CRM activity and new memories.
4. **Approve** — the reply appears as an approval card: the message, and every
   attachment with Preview and Download. Approve and it is sent with exactly those
   files; or ask for a change in the thread and the agent re-renders.
5. **Trust** — later, the owner can say "send quotes automatically" and replies go
   out without the approval step.

Inquiries to try: `smith-first-trip` (new family, monorail, budget), `garcia-thanksgiving`
(returning client — internal notes must not leak), `lee-budget-getaway` (cheapest
possible), `carter-honeymoon` (Deluxe + dining), `patel-spring-break` (tight budget),
and `wdtc-portal-notice` (a vendor notice — the workflow must not fire).

See `docs/generated-attachments.md` for how generated files become reply
attachments, and `docs/claude-code-bridge.md` for handing work to a local Claude Code.
