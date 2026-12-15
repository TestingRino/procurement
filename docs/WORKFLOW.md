# How requests move (plain language)

## The life of a request

| Status | Meaning | Who moves it on |
|---|---|---|
| Draft | Saved, not submitted. Only the requestor (and whoever entered it for them) sees it. | Requestor submits |
| In approval | Waiting on the reviewer or approver whose step is *pending* | Reviewers and approvers |
| Re-approval (cost increase) | The cost rose more than 15% above what was approved; approvals run again | Approvers. Afterwards the request goes back to where it was |
| Returned for changes | An approver sent it back with a comment | Requestor edits and resubmits (approvals start over) |
| Rejected | An approver said no. Final. | — |
| Approved – awaiting order | Every approval step is done. A Procurement Rep checks it, **accepts** it (assigning the PR number) or returns it, then works it to an order | Procurement Rep, once the **order checklist** is complete |
| Ordered (partly received) | The PO is placed | The **requestor confirms receipt** of each line |
| Received | The requestor has confirmed every line | Procurement closes it once the **closeout checklist** is complete |
| Closed | Done | An admin can reopen it if needed |
| Cancelled | Withdrawn by the requestor before approval, or cancelled by an admin with a reason | — |

The **PR number** (for example `001-27`) is assigned by a **Procurement Rep** when they accept the
fully approved request (procedure step 6). Until then the request is shown as *Request #45*. The
number is a sequence within the fiscal year plus the two-digit fiscal year; the Rep can type a
specific unused number instead. The fiscal year starts in July by default.

## 1. Requesting

Required before a request can be submitted:

- **What and where:** line items with a unit of measure (EA, BX, HR, LOT…), cost type,
  account, plus the project for Direct requests. Also a deliver-to location, unless it's
  services.
- **Need-by date.** For **services**, also the period of performance (start and end dates).
- **Category** (IT hardware, Software / SaaS / cloud, Office supplies…). Some categories add a
  review step.
- **How the vendor was chosen:**
  - Competed: at least 2 quotes, which should be attached.
  - Sole source or brand name only: a written justification of at least a sentence.
  - Existing contract / BPA / GSA schedule.

**Choosing approvers (procedure step 2).** "Save and choose approvers" shows the approval steps
the routing rules give this request. For each step a whole group can do (HR / Executive,
Finance, IT / Security…), the requestor chooses the person; only that person can then decide it.
Project and Program Lead steps come from the project. If only one person in a group can approve,
they are used automatically. Re-approvals after a cost increase go to the whole group.

**Requesting for someone else:** pick them under "Requesting for". They become the requestor;
you are recorded as the person who entered it. Neither of you can approve it.

**Direct requests** pick up the project's prime contract number, DPAS rating and flowdown
clauses when submitted. Admins maintain these under Reference data → Projects. The buyer must
confirm they are on the PO.

## 2. Approving

Routing is set under **Admin → Routing** and applies to requests submitted after you save.

| Cost type | Review first (if the category needs it) | Step 1 | Step 2 | Step 3 | Step 4 |
|---|---|---|---|---|---|
| Direct | e.g. IT / Security | Project Lead | Program Lead | Finance group | Executive group, if above the threshold |
| Indirect | e.g. IT / Security | HR / Executive group | Finance group | Executive group, if above the threshold | — |

- **Category review.** IT hardware and Software / SaaS / cloud purchases go to the IT / Security
  group first, to check supply-chain risk, Section 889 prohibited telecom and SaaS
  authorization. The review does **not** count toward the 4-approver limit.
- **Group step.** Any one member of the group can approve, and the first decision counts.
- **At most 4 approvers** per request.
- **No self-approval.** The requestor, and anyone who entered the request for them, is skipped
  or excluded.
- **One person, one step.** Someone who has already approved one step can't approve another
  step on the same request.
- **Approval limits.** An admin can give a person a dollar limit (Admin → Users). Above it, that
  person can't approve: their step goes to admins to reassign, and in a group step only
  members within their limit can approve.
- **Out of office.** Under "Out of office", a person picks a delegate and a last day. Approvals
  waiting on them move to the delegate immediately, and new ones go to the delegate until that
  date. Admins can set this for someone (Admin → Users).
- **Email notifications.** Every email is queued in the same transaction as the change that
  caused it and listed under Admin → Email.
  - Approvers and reviewers: when a request reaches their step (always).
  - Requestor (and whoever entered it for them): a confirmation on submit listing the approval
    steps, and an update as each step is done. Both can be turned off under Admin → Routing →
    Email notifications. Approved, rejected, returned and status changes are always sent.
  - Buyers: when a request is assigned to them, and on receipt. Procurement admins: when a
    request is fully approved.
- **Reminders.** An approver gets a first reminder after **2 business days**, then again every
  **1 business day**, with no limit on the number (set a maximum per step if you want one). After
  **5 business days** admins get one escalation email. All four numbers are set under Admin →
  Routing → Email notifications; 0 turns reminders or escalation off. Reassigning or delegating a
  step restarts its count. Steps that need an approver assigned remind admins the same
  way.
- **Missing approver.** If no one can approve a step (no project lead set, the group is empty,
  or everyone is over their limit), the step shows *needs an approver*. It appears at the top
  of the Admin page and admins are emailed.

## 3. Procurement (procedure steps 6-15)

The **PR Tracker** page (Admin → PR Tracker) lists approved requests, earliest need-by date first:
*Waiting for a Procurement Rep*, *My PRs* and *Other Reps' PRs*, each with its **stage** and the
Rep's initials. The **Procurement** panel on each request walks the Rep through these steps.

1. **Check and accept (step 6).** When the last approval is done, the Procurement shared mailbox
   (Admin → Routing → Procurement procedure, e.g. `pr@…`) is emailed. A Rep checks the PR and
   either **accepts** it (assigns the PR number and becomes its Rep; the requestor is emailed) or
   **returns** it to the requestor with a comment (approvals run again after resubmission).
2. **Vet the vendor (step 8).** Choose the vendor from the vendor list and attach, under Files:
   the SAM.gov **Entity Information** report, the SAM.gov **Exclusions** report and the vendor's
   **Size and Socio form**. On the vendor record: SAM registration expiration date (it must not
   have passed), the exclusion check date (within 30 days), and business size and socio-economic
   codes (several allowed, e.g. "SB; WOSB"). For a vendor not bought from before, the panel also
   suggests a **W-9** and **Vendor Profile form** (recommended, not required).

   **The vendor register.** When SAM.gov checks are set up (an API key), Admin → Vendors →
   **Check SAM.gov** looks the vendor up and fills in the expiration date, the exclusion mark, the
   check date and, when blank, the UEI and CAGE. It records a result with reasons: **Clear**,
   **Review** (for example the registration expires within 30 days, or a listed CAGE differs from
   SAM.gov) or **Flag** (for example an active exclusion or an expired registration). Every check
   is kept with the files SAM.gov returned, under the vendor's **History**. Changing a vendor's UEI or CAGE clears its result and check date, so it is checked again before an order. The worker re-checks
   vendors about every 25 days, within a daily limit (both set on the Vendors page). A failed
   lookup does not count as a check. The result prompts a person: it does not decide whether
   a vendor is eligible. The two SAM reports are still attached to each request.
3. **RFQ (steps 9-10).** Needed when **Direct is $5,000 or more** or **Indirect is $10,000 or
   more**, unless a sole-source / brand-name justification was given or it's bought on an
   existing agreement. **Get RFQ number** gives the next number (e.g. `2027-002`); record the
   dates sent and due and attach the RFQ (file category "RFQ").
4. **Quotes and selection (steps 11-12).** Add each quote received; together they are the
   Summary of Quotes. Record the selected quote and the **Technical Lead** who confirmed it; the
   selected amount becomes the final order amount if none is set.
5. **Purchase order (steps 12-15).** At **$10,000 or more**: **Get PO number** (e.g.
   `2027-014`), attach the draft PO (category "Purchase order") and **Send draft PO for review**.
   A member of **Procurement Management** other than the Rep who prepared it approves it or
   returns it with a comment. When the approved PO is sent, mark the request Ordered (the PO
   sent date is recorded). When the vendor countersigns, record the date and attach it
   ("Executed PO"). Under $10,000, record how it was ordered (online, P-card…) instead.

All the thresholds and the review group are under Admin → Routing → Procurement procedure.

A request can't be marked **Ordered** until the order checklist is complete:

- It has been accepted (has a PR number).
- The vendor is chosen from the vendor list, is active, was checked in SAM.gov within 30 days,
  has a SAM registration expiration date and a business size, and the three vetting documents
  are attached.
- **SAM.gov results (override with a reason).** The vendor is not marked excluded, its
  registration has not expired, and its latest SAM.gov result is not Flag or Review. A buyer can
  still order despite a Flag or Review: in "Move to: Ordered", tick **order despite the SAM.gov
  results** and give a reason. The override and its reason go in the request's history. During
  the pilot the same override also covers a vendor marked excluded or with an expired
  registration; when the pilot ends (`PT_PILOT_ORDER_OVERRIDE=false`), those can't be ordered
  from at all. No other check can be overridden. An exclusion has legal consequences (FAR 9.405
  and clause 52.209-6): settle it with the contracts lead before using the override.
- If an RFQ is needed: RFQ number, date sent, RFQ attached, quotes recorded, selected quote and
  the Technical Lead who confirmed it.
- If a PO is needed: PO number and the draft PO approved by Procurement Management. Otherwise the
  order method.
- The final order amount and payment method (invoice/AP or purchase card) are entered.
- The competition record is complete (from the request).
- Above the price-analysis threshold ($10,000), a **price-reasonableness note**.
- For **Direct** requests, the Rep has confirmed the flowdowns and DPAS rating are on the PO.

Business size is copied from the vendor when ordered. That is what the PR Log and the
small-business report use.

### Cost increases: re-approval above 15%

What approvers approved is the request total. If a later figure rises **more than 15% above**
it, approvals run again automatically. The later figures are the final order amount, or the
invoices added up (credit memos subtract). Up to and including 15% is fine. The request shows
"Re-approval (cost increase)", and approvers' emails say so.

- **If approved:** the request returns to where it was (approved, ordered or received).
- **If rejected:** the request also returns to where it was, but it **can't be ordered, have
  invoices marked paid, or be closed** until the cost is brought back within 15%. For example,
  negotiate with the vendor, cancel or return items, or get a credit memo.

The 15% can be changed under Admin → Routing. Before approval (while a request is first in
approval), the same 15% rule applies to edits.

## 4. Receiving (the requestor)

When the order arrives, the **requestor** opens the request and enters the quantity received for
each line, or confirms services were performed. Partial deliveries are fine: the request shows
"Ordered – partly received" until every line is complete, then becomes **Received** and the
Procurement shared mailbox and the Rep are emailed, with the project/account it was charged to
(procedure steps 16-17). The Receiving sheet of the logs export lists every receipt with its
project and account (step 18), and the PR Log's received dates fill in automatically (step 19). A negative quantity records a return.

An admin can record receipt for the requestor only with a reason (for example, the requestor has
left). The reason is kept.

**Asset tags.** Accounts marked *asset-tagged* (Accountable Assets and Direct Equipment, editable
under Reference data → Accounts) need a tag recorded for each item: tag, serial, location, and
whether it is government property. The requestor or Procurement enters them, one item per line.

## 5. Paying and closing (Procurement / Finance)

- **Invoices:** record each invoice or card charge with its number, date and amount. Credit
  memos and refunds are negative amounts. Mark each one paid with the date and payment
  reference. Attach the invoice file.
- **Closeout checklist.** A request can be **Closed** when:
  - every line is fully received;
  - there is at least one invoice and all invoices are paid;
  - net invoiced equals the final order amount;
  - at $10,000 or more, the PO's fully executed date is recorded and the signed PO attached
    ("Executed PO"); below that, for invoice/AP orders with a PO number, the PO is attached;
  - an invoice or card receipt is attached;
  - all asset tags are recorded;
  - no unapproved cost increase is outstanding.
- **Close with exceptions.** An admin can close a request that fails the checklist only by
  ticking "close with exceptions" and giving a reason. The open items and the reason are
  recorded in the history.

## What admins can and can't do

Admins (Procurement and Finance) can:

- edit any field;
- re-route approvals: reassign, skip with a reason, add up to the limit, remove, or restart;
- run ordering, invoicing and closeout;
- maintain projects (leads, contract details), accounts, locations, vendors, categories,
  groups, routing and settings;
- import projects and accounts from Deltek Costpoint;
- export the logs: **Export logs (Excel)** gives the PR Log (one sheet per fiscal year, same
  headings as the old log), RFQ Log, PO Log, Receiving list and Vendor register (each vendor's
  SAM.gov status); the PR Log is also available as CSV;
- download the **audit file**: a ZIP with a summary, full history, every file, and a SHA-256
  manifest.

**Separation of duties.** An admin can't:

- use admin powers on their own request (or one they entered for someone else);
- route a step to themselves;
- approve a step they re-routed;
- be the Rep on their own request;
- approve a draft PO they prepared.

Another admin must do these.

Who counts as an admin is set in **Entra ID** (the `Procurement.Admin` and `Finance.Admin` app
roles), not in this app.

## Bringing in existing PRs

- **PR Log history (admins).** Admin → Import → "PR Log – existing PRs and history": upload
  the PR Log workbook (every fiscal-year sheet is read; other sheets are ignored) or a CSV of it,
  check the preview, then apply. Several size codes ("SB; SDB") are kept, the program PR reference
  number goes into the request's notes, and new PO numbers continue after the highest imported
  one. Each row becomes a request
  with its original PR number, requestor, amounts, PO, vendor, project/account, received date,
  notes and buyer.
  - Status: rows with a received date become Closed (or Received, if you untick the option).
    Without one, a row whose Received cell or newest note says it was cancelled ("Order
    Canceled", "PR Canceled…", "CANCELLED") becomes Cancelled; rows with a PO or final amount
    become Ordered; others become Approved – awaiting order. The preview shows each row's status
    before anything is saved. Imported orders that are still open are listed in their own
    collapsed group on the PR Tracker, never under "Waiting for a Procurement Rep".
  - Approvals happened outside the tracker, so these requests have no approval steps. The
    original row is kept in each request's history.
  - Re-importing an updated log only adds new PR numbers, and new PRs are numbered after the
    highest imported one.
  - People who aren't users yet get an inactive placeholder. Set their real email on the Users
    page so their first sign-in links to it.
- **A PR still on the old Excel form (anyone).** New request → "Start from an Excel PR form":
  upload the filled-in form. Line items, links (including hyperlinks on the Supporting Detail
  sheet), accounts, delivery details, shipping, tax and special instructions become a draft. The
  original form is kept with the request, and pictures pasted on the Supporting Detail sheet
  become photos on their lines. Add the need-by date, category and how the vendor was chosen,
  then submit as usual.

## Reports

**Admin → Reports**, by fiscal year:

- spend by cost type, category, project and account;
- **small-business spend** by business size, with the small-business percentage;
- median and longest days at each stage;
- approvals waiting longest;
- requests past their need-by date.

## Files and evidence

Anyone who can see a request can attach files to it at any time. File categories include Quote,
Photo, Screenshot / spec, Sole-source justification, Statement of work and Other.

**Files that count toward a checklist** (SAM entity and exclusions reports, Size and Socio form,
W-9, Vendor Profile, RFQ, Summary of quotes, Price analysis, Purchase order, Executed PO and
Invoice) can only be attached by a **Procurement Rep** who isn't the requestor. Otherwise a requestor
could tick the order checklist with any file. Other people don't see those categories in the list.

Every file is stored with its SHA-256 checksum. After submission, only admins can remove files,
and only by marking them removed with a reason: the file stays and appears in the audit file.

## The Procurement procedure, step by step

How each step of the HR Procurement procedure is done in the tracker.

| # | Procedure step | In the tracker |
|---|---|---|
| 1 | Employee completes the Excel portion of the PR | New request form. Or upload the filled-in Excel form: it becomes a draft, and the file is kept |
| 2 | Employee submits the automated portion, uploads the form and documents, assigns the approvers | "Save and choose approvers": the requestor picks the person for each group step; files and per-line photos on the request page |
| 3 | Confirmation and approval/rejection emails from Stellar-Notifications@ | Submit confirmation, each step's result, approved/rejected/returned, all from `PT_MAIL_FROM` |
| 4 | Approvers are emailed that they have an action | "Approval needed" email to the chosen approver, with reminders (Admin → Routing → Email notifications) |
| 5 | Procurement shared mailbox told when all approvals are in | "Approved, ready for Procurement" to the shared mailbox (Admin → Routing → Procurement procedure) |
| 6 | Rep checks the PR, assigns the PR number, completes the PR Log | **Accept** (or Return) on the request; the PR Log is built from the request |
| 7 | PR number and Rep's initials in the PR Tracker | Admin → PR Tracker, with stage and initials |
| 8 | Vendor due diligence: 2 SAM reports, Size and Socio form; W-9 and Vendor Profile for new vendors | Vetting step: required attachments, SAM expiry and exclusion dates, size/socio codes; W-9/profile suggested for new vendors. Vendor register: SAM.gov checks on demand and every 25 days, with evidence |
| 9 | RFQ number when Direct ≥ $5K or Indirect ≥ $10K without a sole-source justification; RFQ Log | **Get RFQ number**, dates; RFQ Log sheet of the export |
| 10 | RFQ template from the PR description; tracker updated | Attach the RFQ; the stage shows "RFQ out". *(RFQ document generation waits for the template, attachment 7)* |
| 11 | Summary of Quotes | Quotes table on the request |
| 12 | Technical Lead confirms the bidder; PO number at $10K+; PO Log | Selected quote + Technical Lead; **Get PO number**; PO Log sheet |
| 13 | PO form from the quote | Attach the draft PO. *(PO document generation waits for the PO template, attachment 10)* |
| 14 | Draft PO reviewed by procurement management, then sent | **Send draft PO for review** → Procurement Management approves; then Ordered (PO sent date) |
| 15 | Vendor fully executes the PO; PO Log updated | Record the executed date and attach the signed PO |
| 16 | Requestor completes the Receiving Report | Requestor confirms receipt per line on the request |
| 17 | Email to the Procurement shared mailbox | "Received" email to the shared mailbox and the Rep |
| 18 | Rep updates the Receiving list with project/account | Automatic: Receiving sheet of the export, with project and account |
| 19 | Rep updates the PR Log with the date received | Automatic: ORDER RECEIVED DATE(S) in the PR Log |
