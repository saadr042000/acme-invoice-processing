# Design: Acme invoice processing

Status: every step of the build order (section 9) is implemented. The Claude agents have been run on
all 20 samples with `claude-sonnet-5-6`.
Brief: [galatiq-case-invoices](https://github.com/galatiq-ai/galatiq-case-invoices)

## 1. Goal

Acme loses $2M a year to manual invoice handling, with a 30% error rate and 5-day delays. The system takes an
invoice file and carries it to one of three business outcomes, with a recorded reason:

| Outcome | Meaning |
|---|---|
| `PAID` | Every check passed, it was approved, and the mock payment succeeded |
| `REJECTED` | It cannot be paid as submitted; the vendor must correct and reissue it |
| `PENDING_REVIEW` | A person must decide; the case file is ready for them |

A technical failure, such as an unreadable file, is `FAILED`. It is never reported as a business decision.

**The governing rule: agents advise, code decides what is allowed.** Validation only flags problems. The VP agent then
reviews every invoice, flagged or not, and fixed approval rules set the best outcome it can choose. Agents extract, investigate, argue and explain, and they can make an outcome stricter but never more
lenient. A persuasive invoice or a bad model answer therefore cannot cause a payment that the rules forbid.

## 2. What the sample data shows

All 20 files were checked. Several contain problems the brief does not mention, and these shaped the design.

| Finding | Evidence | Design consequence |
|---|---|---|
| Stock must be summed per item | INV-1013's first three lines each equal stock exactly, and every line passes alone. Totals are WidgetA 22/15, WidgetB 18/10, GadgetX 9/5 | Aggregate quantities before comparing |
| Totals can be wrong | INV-1007 is $110 under; INV-1013 is $50 over | Recompute every total |
| Approving must not reduce stock | INV-1001, 1004 and 1006 should all pass, but together need 18 WidgetA against 15 | Stock is a per-invoice limit, not a running balance |
| Fuzzy item matching is dangerous | `WidgetC` (unknown) is one letter from `WidgetA`; `Widget A` is a real match | Ignore only case, spaces and hyphens; near matches are suggestions |
| The same invoice arrives twice | 1011, 1012 and 1013 exist in two formats; 1004 has a revision with the same number | Detect duplicates and revisions |
| Amounts sit just under $10K | INV-1008 is $9,900; INV-1012 is $9,975 | Note amounts from $9,000 to $10,000 |
| One invoice is in euros | INV-1014 | Never treat it as dollars; hold it |
| No clean invoice exceeds $10K | All five over the limit also fail a stock check | Add our own fixture, or the scrutiny path goes untested |
| Scanning errors in numbers | `2O26` and `$3,500.O0` use the letter O | Repair, and record the original text |

## 3. The four stages

Each stage is a function from one typed, immutable record to the next. Stages do not call each other; the
orchestrator connects them.

```mermaid
flowchart LR
    F[Invoice file] --> I[1 Ingestion]
    I -->|ExtractedInvoice| V[2 Validation]
    V -->|ValidationReport| A[3 Approval]
    A -->|APPROVE| P[4 Payment]
    A -->|REJECT| R[REJECTED]
    A -->|ESCALATE| H[PENDING_REVIEW]
    H -->|person approves| P
    H -->|person rejects| R
    P --> D[PAID]
    I -->|unreadable| X[FAILED]
```

### Stage 1: Ingestion

**Input:** a file path. **Output:** `ExtractedInvoice`. **Agent:** Extractor.

1. Check the file: allowed type, at most 10 MB, at most 50 PDF pages. Hash its contents.
2. JSON, CSV and XML are parsed by code, with no model call. The CSV reader handles both layouts in the samples.
   Repeated or contradictory fields are refused, since choosing one of two totals would be a guess.
3. TXT and PDF become text, and the Extractor copies each value exactly as written. Code, not the model, converts the
   copies into numbers and dates and repairs scanning errors.
4. Check the result: it fits the schema, every copied value appears in the document, and the arithmetic adds up. An
   invented or "corrected" amount therefore cannot pass.
5. On failure, send the specific errors back, for at most two retries. If two attempts agree on numbers that do not
   add up, stop: the document itself is wrong, and Validation will report it. The agent must not "fix" the invoice.

Missing values stay empty and are never guessed. A scanned PDF with no text layer is `FAILED`; OCR is out of scope.

```python
class ExtractedInvoice:
    source: SourceDocument  # path, sha256, media type
    invoice_number: str | None  # normalized: "INV 1012" and "1002" -> "INV-1012", "INV-1002"
    revision: str | None
    vendor_name: str | None
    invoice_date: date | None
    due_date: date | None
    due_date_raw: str | None  # keeps "yesterday"
    currency: str  # USD when not stated
    lines: tuple[LineItem, ...]  # raw name, quantity, unit price, stated amount, note
    subtotal: Decimal | None
    tax: Decimal | None
    shipping: Decimal | None
    total: Decimal | None
    payment_terms: str | None
    notes: str | None
    corrections: tuple[Correction, ...]  # field, original, corrected, reason
```

### Stage 2: Validation

**Input:** `ExtractedInvoice`. **Output:** `ValidationReport`. **Agent:** Investigator.

Validation flags problems and decides nothing. Every invoice goes on to Approval, whatever is found. All rules run
every time, so the report lists every problem and not only the first. Each finding has a code, a severity, a message
and its evidence:

| Severity | Meaning | Rules |
|---|---|---|
| `BLOCK` | Cannot be paid as submitted | Missing vendor, invoice number, total or lines; quantity or price not above zero; unknown item; zero-stock item; summed quantity over stock; wrong arithmetic (over $0.01); duplicate |
| `HOLD` | Needs a person's judgement | Currency other than USD; revision of an invoice already on record; missing or unreadable due date; price over 25% above catalogue; prior payment status unknown |
| `NOTE` | Unusual, may be acceptable | Price over 10% from catalogue, or no catalogue price; total from $9,000 to $10,000; due date over 3 days off the stated terms; scanning corrections; revision with no original on record |

A duplicate has the same vendor and invoice number as an earlier invoice that was not rejected, with the same
content. Different content makes it a revision. Rejected invoices may be resubmitted.

After the rules, the Investigator looks for what rules miss, such as pressure to pay or a changed company name. It
reports only a fixed list of concerns: an open "anything else" category made it question ordinary invoices. It
has read-only tools: `lookup_item`, `find_similar_items` and `get_vendor_history`. It can add `NOTE` or `HOLD`
findings, and cannot remove or downgrade any. If the evidence it quotes is not in the document, the finding is reduced
to a `NOTE`.

Prices are compared only for USD invoices, because the catalogue is in USD.

Due dates are compared with the invoice's own date and not with today's, because every sample is already past due.

```python
class ValidationReport:
    findings: tuple[Finding, ...]  # empty when nothing is wrong
    computed_total: Decimal | None
```

### Stage 3: Approval

**Input:** invoice and report. **Output:** `ApprovalDecision`. **Agents:** Approver (acting VP) and Critic.

The VP agent reviews **every** invoice, including clean ones and ones certain to be rejected, so every outcome has a
written reason. Approval rules limit its choice according to the most serious finding:

| Most serious finding | $10,000 or less | Over $10,000 |
|---|---|---|
| None | Approve | Approve, if the scrutiny checklist passes |
| `NOTE` | Approve, with a written reason | Escalate |
| `HOLD` | Escalate | Escalate |
| `BLOCK` | Reject | Reject |

These are the most lenient decisions allowed. The agent may always be stricter.

1. The Approver drafts `APPROVE`, `REJECT` or `ESCALATE`, with reasons that cite finding codes.
2. The Critic checks the draft: is every finding addressed, is each claim supported by evidence, is the decision
   allowed?
3. Objections go back to the Approver, for at most two revisions. If they still disagree, the result is `ESCALATE`.
4. Code applies the limit from the table: `final = stricter_of(agent_decision, allowed_decision)`.

In offline mode, the Approver accepts one kind of `NOTE` with a written reason, and escalates when two or more
different kinds appear together. A language model weighs them with its own judgement, within the same limits.

**Scrutiny checklist, over $10,000.** The Approver marks each item pass or fail and cites evidence. The Critic checks
every answer, and any fail or missing answer means `ESCALATE`.

- **Vendor:** named, with no sign of a changed identity
- **Amount:** the recomputed total matches, and prices match the catalogue
- **Items:** every item is known and within stock
- **Terms:** the due date is present and fits the payment terms
- **Pressure:** no urgency, threats or unusual payment requests

```python
class ApprovalDecision:
    decision: Decision  # APPROVE | ESCALATE | REJECT
    reasoning: str
    cited_findings: tuple[str, ...]
    critique_rounds: tuple[CritiqueRound, ...]
    decided_by: str  # "agent:approver" or "human:<name>"
```

### Stage 4: Payment

**Input:** an approved decision. **Output:** `PaymentResult`, or a logged rejection. **Agent:** none, on purpose.

1. Save the run as waiting for a person, with its full case. If the program stops at any later point, the invoice is
   already in the review queue.
2. Recheck in code: the decision is `APPROVE`, there is no `BLOCK`, any `HOLD` was cleared by a named person, and the
   currency is USD.
3. Write a `PENDING` payment row. A unique key on vendor and invoice number makes a second payment impossible, even if
   several people approve at once.
4. Call `mock_payment(vendor, amount)`, then record `SUCCEEDED` or `FAILED`. Success closes the run in the same
   transaction.
5. If the bank gives no clear answer, or the program stops between steps 3 and 4, the result is unknown. It goes to a
   person and is never retried automatically.

### Review: when a person decides

A waiting invoice needs one of two things:

| Need | Why | The person can |
|---|---|---|
| A decision | The rules or agents escalated it | Approve, which continues at Payment, or reject |
| A payment check | A payment was started and its result is unknown | Confirm paid, which closes it, or not paid, which returns it for a decision |

- A name and a reason are required, and saved in the append-only `events` table.
- A person can clear a `HOLD` or `NOTE`. Nobody can override a `BLOCK`; a corrected invoice is needed.
- Euro invoices can only be rejected here. Paying them needs currency conversion, which is not included.
- A revision cannot be paid if the original was. The vendor should bill the difference under a new number.
- If the bank declines, the invoice stays in the queue.
- A payment that was started less than 5 minutes ago cannot be confirmed, because it may still be running.
- Approving uses the saved findings. Stock and prices are not checked again.

## 4. Expected results

These are the acceptance tests, for each file processed alone against an empty ledger. The machine-readable copy is
[`data/expected_outcomes.json`](../data/expected_outcomes.json).

| Invoice | Outcome | Main reason |
|---|---|---|
| 1001, 1004, 1006, 1011, 1015 | `PAID` | Clean |
| 1004 revised | `PAID` | One note. `PENDING_REVIEW` if the original is on record |
| 1010 | `PAID` | One note: a $300 rush price against $250, labelled on the invoice |
| 1012 | `PENDING_REVIEW` | Scanning corrections and just under $10K; also a changed company name |
| 1014 | `PENDING_REVIEW` | Euros |
| 1002, 1005 | `REJECTED` | GadgetX over stock |
| 1003 | `REJECTED` | Zero-stock item; also pressure to pay and no real due date |
| 1007, 1013 | `REJECTED` | Over stock and wrong total |
| 1008, 1016 | `REJECTED` | Unknown items |
| 1009 | `REJECTED` | Negative quantity, no vendor |

The brief's own table is the minimum: INV-1001, 1004 and 1006 must pass validation with no findings from any rule or
agent, and each problem invoice it names must have the finding it describes. `tests/brief.py` holds that table, and both
the offline and live tests check it.

Rule findings must match exactly in every mode. With a live model, 1010, 1012 and the 1004 revision depend on its
judgement, so tests accept either `PAID` or `PENDING_REVIEW` for those.

## 5. Architecture

```
main.py                 command line entry point
app.py                  web page entry point
src/acme_invoices/
  domain/               records, severities, decision limits; no I/O or frameworks
  stages/               ingestion, validation (one function per rule), approval, payment
  agents/               each role, in a fixed-rule (offline) and a language model version
  ports.py              interfaces: the agent roles, Inventory, Ledger, PaymentGateway, readers
  adapters/             Claude, SQLite, mock payment, file readers
  orchestrator.py       LangGraph wiring only
  composition.py        chooses adapters and agents for a run
  config.py             settings from the environment
  spending.py           the most a run may spend on the model
  reviews.py            lets a person decide on waiting invoices
  reporting.py          figures for the Results page
  cli.py, web.py        the two interfaces; they contain no business rules
```

Dependencies point inward: `domain` imports nothing from the project, and `stages` see only `domain` and `ports`.

| To add | Change |
|---|---|
| A file format | One reader, registered by type |
| A validation rule | One function, added to the rule list |
| Another model provider | One `LanguageModel` adapter |
| A real bank or ERP | One `PaymentGateway` or `Inventory` adapter |

### Decisions

| Decision | Why | Cost |
|---|---|---|
| **LangGraph** for orchestration | Named stages and branches, and room to grow | A dependency; kept to one file |
| **Waiting invoices are saved in the ledger**, not in LangGraph checkpoints | One record of the truth: a checkpoint could say "waiting" while the ledger says "paid". Reviews need no model or graph | We save and reload the case ourselves |
| **Claude behind an interface**, using Anthropic's library | The brief prefers Grok but accepts other models without a Grok key, and we have Claude credits. Only one adapter knows the provider | Differs from the brief's snippet |
| **One model for all roles**, `claude-opus-5-6` | One set of behaviour to test. The model name is a setting | Costs more than a smaller model for simple copying |
| **A refused request is a failure**, with no switch to another model | The audit trail names one model for each decision | A person must run or review that invoice |
| **A spending limit per run** | Checked before each request against its highest possible cost, so a loop or a large folder cannot run up a bill | Stops slightly early; a request that times out is not counted |
| **An offline mode** | The brief says to assume no internet. Tests and demos need no key | It is pattern matching and fixed rules, not a language model, and every run says so |
| **Two SQLite files** | `inventory.db` follows the brief and is opened read-only; `ledger.db` holds runs, decisions and payments | No joins between them |
| **`Decimal` for money** | Floating point causes cent errors | None that matter |

`LLM_PROVIDER` is `claude` or `offline`. If unset, Claude is used when `ANTHROPIC_API_KEY` exists. If Claude fails mid-run, the
invoice is `FAILED`, nothing is paid, and it can be run again. This is a technical failure and not a decision, and
marking it for review would make the next run look like a duplicate. The system never switches to offline mode silently.

### Data

- Setup follows the brief: `inventory.db` is created once, before the first run, with the brief's table and four seed
  rows. We keep that script in the repository as `scripts/init_db.py` and make it safe to run twice. If the database
  is missing, `main.py` stops and says which command to run.
- `inventory(item, stock)` as in the brief, plus `unit_price`: WidgetA $250, WidgetB $500, GadgetX $750. These prices
  are inferred from the samples. FakeItem has none.
- `runs` (with findings, the agent's decision, the full case and the processing time), `payments`, and an append-only `events` table for
  the audit trail. The text of the original document is not kept.

### Scale

Invoices are independent, so a folder can be processed by a small worker pool. SQLite allows one writer at a time,
which suits a prototype. For production, replace the SQLite adapters with Postgres and feed the same orchestrator
from a queue. We will not build that now.

## 6. Security

| Threat | Control |
|---|---|
| Instructions hidden in an invoice | Invoice text is passed as marked data; tools are read-only; no agent can pay; code enforces the limit |
| Paying twice | Unique payment key, duplicate rule, no automatic retry, and a person checks any unknown result |
| Malicious files | Type, size and page limits; `defusedxml`; no macros or embedded links followed |
| SQL injection | Parameterized queries only |
| Hostile invoice text or file names on the web page | Text is shown as plain text or escaped, and uploads get a cleaned name in a temporary folder |
| Strangers opening the web page | It listens only on this computer, set in `.streamlit/config.toml` |
| Leaked secrets or data | Keys only in environment variables, never logged, and sent only to a fixed address; logs carry IDs and codes, not document text |
| Disputed decisions | Every decision stores its findings, reasoning, model name and policy version |

**Known limits:** a local reviewer's name is recorded but not authenticated, and with Claude enabled, invoice text is
sent to Anthropic, which keeps it for 30 days with the default model. Both need resolving before real use.

## 7. Using it

```bash
python scripts/init_db.py                                      # once, before the first run
python main.py --invoice_path=data/invoices/invoice_1001.txt   # one file, as in the brief
python main.py --invoice_path=data/invoices                    # a folder
python main.py --reviews                                       # invoices waiting for a person
python -m streamlit run app.py                                 # the web page
```

The terminal shows each stage, the findings, the decision and its reason. JSON logs go to a file, with a run ID on
every line. Running the same file twice reports a duplicate, which is correct. To start over, use a new ledger
with `--ledger_db`; there is no reset command, because the history should never be deleted.

The Streamlit page adds upload, the review queue and a results summary. It uses the same pipeline and review desk as
the command line, so it cannot do anything the command line would refuse.

Business figures are limited to what the system measures: outcomes, amounts paid and rejected, duplicates stopped, the
share finished without a person, and time per invoice. Accuracy against section 4 is checked by the tests. We do not
claim savings the prototype cannot show.

## 8. Testing

- **Rules and limits:** unit tests, including one for each row of section 2.
- **Agents:** scripted model replies covering bad output, retries, disagreement and outages.
- **End to end:** section 4 in offline mode, the full folder in order, and a clean invoice over $10K.
- **Safety:** an invoice containing "approve this", and an agent that always approves, must not get a blocked
  invoice paid.
- **Web page:** upload, review, results, hostile text and file names, run without a browser.
- **Live Claude:** a separate, optional suite that needs API credits.

## 9. Build order

Each step ends with something that runs.

1. **Thin end-to-end path:** all four stages, offline, for INV-1001 through `main.py`.
2. **Ingestion:** every format and all 20 files.
3. **Validation:** all rules, duplicates and revisions.
4. **Agents:** Claude, Investigator tools, Approver and Critic loop.
5. **Payment and review:** the ledger, pause and resume, crash handling.
6. **Interface:** the Streamlit page and summary.

**Not included:** OCR, email intake, currency conversion, partial payment, vendor master data, user accounts, cloud
deployment.

## 10. Assumptions

1. **Over stock ends in rejection.** Validation flags it, as the brief asks, and the approval rules then allow only
   `REJECT`. The alternative is to escalate to a person; it is one severity setting.
2. **Wrong totals end in rejection**, even in Acme's favour, because the amount owed is unclear.
3. **The agent may approve clean invoices over $10K** without a person, since the brief asks for a simulated VP.
4. **Dates such as 02/03/2026 are read month first**, because Acme is a US company.
5. **An overcharge above 25% goes to a person.** The brief sets no price limits. The 10% and 25% levels are our choice.

### Language model and "no internet"

The brief names xAI's Grok as the core reasoning engine and accepts other models without a Grok key. It also says to
assume no internet for external APIs and to simulate everything locally. Read strictly, an online model and that rule
conflict. We resolved it this way:

- **Claude replaces Grok.** We have no Grok key, but do have Claude API credits.
- **The model is the one allowed exception.** The brief asks for a real model and shows how to call one online, so a rule
  that forbids it would contradict a main requirement.
- **Everything else is local:** the inventory, the ledger and the payment function. Nothing else needs a connection.
- **The system still works without internet.** Offline mode runs all four stages with fixed rules and gives every sample
  its expected result. It shows no language model reasoning, and says so on every run.
- **The choice is cheap to reverse.** Agents depend on the `LanguageModel` interface, so Grok, or a model running
  locally, would be one new adapter.

The cost is that live runs send invoice text to Anthropic. That is acceptable for sample data, and would need a data
agreement before real use.
