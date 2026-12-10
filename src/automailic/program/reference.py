"""The automation-program language reference: the one text an agent needs.

It heads every program document (``program.get``) and the Automation Program skill, so
an agent that can see a program can also read how it runs. Keep it true to the code:
``tests/test_program_reference.py`` checks that every condition, action and setting it
names is one the parser accepts.
"""

LANGUAGE_REFERENCE = """\
THE PATTERN  (every program is written this way)
  1. A few RULES for well-known, high-volume senders, at the top: they say what the mail is
     with `tag:` (no move, no stop), e.g. a bank's alert address -> `tag: alert`. A tagged
     message skips the classifier below, so these save model calls on the mail that needs it
     least. Only for exact, studied patterns (an address or domain whose every message is the
     same kind), never a guess at a category from subject phrases.
  2. ONE CLASSIFY step that tags everything else by what it IS, from its content. Its classes
     are the kinds of mail the user cares about (alert, family, receipt, job, promotion...),
     each described so it covers senders nobody listed: "a notification about activity on
     any social network or app" catches a network the program has never seen.
  3. WORKFLOW steps below that filter on TAGS (`when: {tag: alert}`) and do the filing. Sender,
     subject and the rest may narrow a tag step (`when: {tag: family, subject: [Olivia]}`);
     they never decide on their own where mail goes. One workflow per kind of mail, whatever
     tagged it, rule or classifier.
  The exception is a block list: senders whose mail goes straight to Spam or Trash.
  A step that files mail (move, copy, later) on sender/subject/recipient with no tag is refused.

HOW AUTOMATION RUNS
Every arriving message runs through the ORGANIZATION program (every mailbox; editing it needs
org_admin), then its MAILBOX program (the mailbox owner can always edit it). Each program runs
its steps TOP TO BOTTOM: position is the order, there is no priority. `stop` ends only the
program it is in, so the mailbox program still runs after an org step stops.

A STEP is a `## Name` heading plus one yaml block. The name is the step's identity.
  when:    conditions that must ALL hold. Omit it to match every message.
  unless:  a list of condition sets; if ANY one holds, the step is skipped.
  do:      actions, carried out in order.
  also:    description (say why), enabled: false, dry_run: true (record only, act never),
           one_shot: true, expires_at: 2026-12-31T00:00:00Z, meta: [notes for tools, no effect]

CONDITIONS  (a list means "any of"; text ignores case; /.../ is a regex; * is a wildcard, so
             '*@x.com' is a whole domain and '*news*' is anything containing "news")
  sender: 'ann@x.com' | '*@x.com'   sender_domain: x.com         recipient: 'me@x.com'
  subject: 'invoice' (contains)      folder: Inbox (where it is now, after earlier moves)
  label: VIP                         tag: spam | missing_tag: spam (tags come from classify or tag: above)
  fired: <a step above>              has_attachment: true         attachment_type: application/pdf
  thread_length: 1 | {gte: 3}        day_of_week: [sat, sun]      time_of_day: {between: ['18:00', '08:00']}
  Quote a value that starts with * or contains ': '.

ACTIONS  (carried out as the message arrives, in order, except where noted)
  - move: <folder>       a real name from email.list_folders, nested ones by path (Inbox/IP);
                         later steps see the new folder
  - copy: <folder>       put a copy in this folder too; the message also stays where it is
  - mark: read | unread | flagged | unflagged   (or a list: mark: [read, flagged])
                         set the message's flags in the mailbox; done before a move
  - later: {after: 4h, do: [actions]}
                         wait (30m, 4h, 2d; up to 90d), then do these to the message, in order:
                         copy: <folder>, mark_read, mark_unread, and last at most one of
                         move: <folder> | archive | delete (to Trash, every copy on Gmail) |
                         remove (take it out of the folder it is in; copies elsewhere stay).
                         Skipped if the message has already left that folder (the user moved it).
                         e.g. keep alerts in the Inbox for 4h and in Alerts for good:
                           - copy: Alerts
                           - later: {after: 4h, do: [remove]}
  - label: [a, b]        later steps see the labels
  - tag: alert | [a, b]  say what the message is, as a classifier would; tag steps below act on it,
                         and a classify step below that has one of these classes is skipped
  - classify: {name, classes: {tag: what it means}}
                         ONE model call per message that reaches it; tags visible to steps BELOW.
                         It runs on the decision model when one is connected (cheap, and it says how
                         sure it is), else on the assistant's model. Optional keys:
                         min_confidence: 0.8  tag a class only when the model is at least 80% sure
                         uncertain: <tag>     added instead when it is not that sure, or cannot answer
                         multi_label: false   exactly one class (default: every class that applies)
                         model: assistant     run it on the assistant's model anyway
  - set: {...}           configure the assistant for this thread (SETTINGS)
  - notify: {message}    alert the user        - escalate: {message, severity: warning|critical}
  - run: {tool, args, as}  the assistant calls this tool when it next starts on the thread
  - forward: <address>     the assistant forwards it when it next runs, after the user approves
  - stop                 end this program for this message
  - contain              org program only: freeze the thread; no automation touches it again

SETTINGS  (under set:; a later step replaces an earlier value, lists add up)
  assistant: off | on-arrival | on-open | on-request   when the assistant starts on the thread
  replies: draft | send          send = its replies go out without asking the user
  approval: required | auto      required = anything that changes something waits for the user
  skills: [skill-id]   tools: [tool.name]   disable_tools: [tool.name]   model: <model id>
  instructions: 'extra instructions for the assistant on this thread'

THE ORDERING LAW  (enforced: a write that breaks it is refused, with the fix)
  A `tag:` condition reads only tags given ABOVE, by a classify step or a `tag:` action (org tags
  count in a mailbox program); `fired:` names only a step ABOVE. So: tagging rules, then the
  classifier, then the tag workflows.

POLICIES  a `## policies` section (not a step) sets approval per tool, checked at call time:
  - {tool: 'email.send*', approval: required}    - {tool: 'web.*', permission: org_admin}
  - {tool: email.reply, check: 'The reply only confirms the order and promises nothing new'}
    a call that would run without asking (e.g. `replies: send`) runs only when the decision model
    is at least min_confidence (default 0.9) sure the check holds; otherwise it waits for the user
"""
