# Demo: the whole workflow on one machine

Shows every part of the Procurement Tracker with nothing to set up: no server, no Entra, no
mail server, no SAM.gov key. Everything is fictional and resets on each start. Allow 30 to 45
minutes for the full run, or pick the acts you need.

What the demo leaves out is at the end of this page. What the pilot itself relaxes on a real
server, and the switch that ends each, is in [PRODUCTION-CHECKLIST.md](../PRODUCTION-CHECKLIST.md)
§ Pilot exit.

## Start

Needs Docker. From the repository folder:

```bash
docker build -t procurement-tracker:demo .
```

```bash
docker run --rm -p 127.0.0.1:8000:8080 --env-file docs/demo/env.example procurement-tracker:demo
```

Open http://localhost:8000. Choose a person from the list and **Sign in**.
**Sign out** (top right) to switch person. Stop with Ctrl+C.

[env.example](env.example) holds the demo settings; it needs no editing. It loads the reference
data, ten people and nine example requests at every start, answers SAM.gov checks from fictional
records, and writes email to the log and to **Admin → Email** instead of sending it.

## The people

| Person | Plays | Can |
|---|---|---|
| Riley Requestor | Requestor | Request, receive |
| Pat ProjectLead | Project Lead (Direct) | Approve; requestor of the laptop order |
| Morgan ProgramLead | Program Lead (Direct) | Approve |
| Harper HR, Emerson Exec | HR / Executive (Indirect) | Approve |
| Frankie Finance | Finance | Approve; finance admin (invoices, payment) |
| Indy ITSecurity, Ira ITSecurity | IT / Security review | Review IT purchases |
| Bailey Buyer | Procurement Rep | Procurement admin: accept, vet, order, close |
| Blake Buyer | Procurement Management | Procurement admin; approves draft POs |

## The example requests

Riley's **My requests** shows most of these; **Admin → All requests** (Bailey) shows all of them.

| Request | Stage | Use it for |
|---|---|---|
| Toner and paper restock | Closed | A finished request: receipts, invoice, payment, audit file |
| 16 Framework laptops for SDA lab (Pat's) | Ordered, partly received | Receiving, asset tags, a small cost overrun |
| Adobe Acrobat Pro licenses (annual) | Approved, waiting for a Rep | Acceptance, vendor vetting, the order gate |
| Spectrum analyzer rental, 3 months | In approval (Program Lead) | Approving |
| Network switches for COS facility | In approval (IT / Security) | An IT review step |
| Conference booth, Space Symposium | Needs an approver | Over everyone's approval limit |
| Annual calibration services | Returned for changes | Editing and resubmitting |
| Whiteboards for training room | Draft | Submitting |
| Conference room AV upgrade | RFQ out, two quotes in | Quotes and the Technical Lead's pick |

Three closed requests from the old PR Log (`D41-26`, `D52-26`, `D63-26`) are also loaded, as the
history import would bring them in. Their two requestors who aren't users (Jordan Lee, Sam Patel)
appear in the sign-in list as inactive placeholders.

## Act 1. Request and approve (Riley, then the approvers)

1. **Riley:** open *Whiteboards for training room* and **Choose approvers and submit**. The page
   shows the approval steps the routing rules chose; pick Harper HR or Emerson Exec for the
   HR / Executive step, then **Submit for approval**.
2. **Riley:** open *Annual calibration services*. The Program Lead's comment says what to fix.
   **Edit** it, then **Choose approvers and submit** again: approvals start over.
3. **Riley:** **New request** shows the form with line items, accounts, need-by date and how
   the vendor was chosen. Nothing is sent until **Submit for approval**.
4. **Morgan:** **Approvals** lists *Spectrum analyzer rental*. Open it and **Approve**,
   **Return for changes** or **Reject** (comment required for the last two). Approved, it moves
   on to Finance (Frankie).
5. **Indy or Ira:** **Approvals** lists *Network switches for COS facility*, the IT / Security
   review step.
6. **Bailey:** *Conference booth* is over every HR / Executive approval limit, so it shows a
   step with no approver. **Add an approver** or **Re-route this step** fixes it.
7. Any approver: **Out of office** sets a delegate who approves while they are away.

Each email that would go out (your turn to approve, returned, accepted) is under
**Admin → Email** (Bailey).

## Act 2. Procurement: accept, vet the vendor, order (Bailey)

1. **PR Tracker** lists approved requests by need-by date. Open *Adobe Acrobat Pro licenses*
   under *Waiting for a Procurement Rep* and **Accept and assign PR number**. Riley is emailed.
2. **Vendors:** add a vendor named `Summit Electronics Supply LLC` with UEI `DEMO00000004`, then
   **Check SAM.gov**. The fictional record has an active exclusion, so the result is **Flag**,
   with the reasons and SAM.gov's files kept under the vendor's **History**. In Summit's row,
   tick a size from its Size and Socio form (say `SB`) and **Save**: the order checklist needs
   it, and the SAM.gov check doesn't fill it in. Other fictional UEIs to try:

   | UEI | Result |
   |---|---|
   | `DEMO00000001` (Cedar Ridge Machining) | Clear |
   | `DEMO00000002` (Harbor Point Logistics) | Review: registration expires within 30 days |
   | `DEMO00000003` (Northwind Fasteners) | Flag: registration expired |
   | `DEMO00000004` (Summit Electronics Supply) | Flag: active exclusion |

3. Back on the request: in the **Procurement** panel choose Summit Electronics and
   **Set vendor**. Under **Files and evidence** attach
   [samples/vendor-document-sample.pdf](samples/vendor-document-sample.pdf) three times, as
   *SAM entity report*, *SAM exclusions report* and *Size and socio form*.
4. **Admin edit:** set the final order amount (`1199.40`), payment method (*Purchase card*) and order
   method (`online`), with a reason. The order checklist on the request is now complete except
   for the SAM.gov results.
5. **Move to: Ordered** without ticking anything: refused, naming the SAM.gov results. Tick
   **order despite the SAM.gov results**, give a reason, and it is ordered. The override and
   its reason are in the request's **History** and in the audit file.

With `PT_PILOT_ORDER_OVERRIDE=false` (see [Pilot exit](#show-the-post-pilot-rules)) the excluded
vendor can't be ordered from at all; Flag and Review results keep the override with a reason.

*Conference room AV upgrade* shows the larger-order path: RFQ number, two quotes, and the
selection that the Technical Lead confirms. Over $10,000 a draft PO goes to **Blake** (another
member of Procurement Management) for approval.

## Act 3. Receive, pay, close

1. **Pat:** open the Framework laptops order. Six are outstanding (backordered). Confirm what
   arrived; a partial quantity is fine.
2. **Pat or Bailey:** the laptops are Direct Equipment, so each needs an **asset tag**.
3. **Bailey:** record the invoice under **Invoices and payment**; **Frankie** marks it paid.
4. The **Closeout checklist** shows what is still missing. When it is complete, **Move to:
   Closed**. *Toner and paper restock* is a closed example of the whole path.
5. On any submitted request, **Download audit file (ZIP)** gives the request, its history,
   approvals and every file with its SHA-256 checksum.

## Act 4. Bring in existing work

1. **Bailey:** **Reference data → Import from Deltek (CSV / Excel)**, choose
   *PR Log – existing PRs and history*, upload
   [samples/pr-log-sample.csv](samples/pr-log-sample.csv) and **Preview import**. Four rows: one
   closed, one ordered, one cancelled, one awaiting order. Jesse Newcomer isn't a user, so an
   inactive placeholder is created. **Apply these changes**; the open ones appear on the PR
   Tracker in their own *imported* group.
2. **Riley:** **New request → Start from an Excel PR form (the old template)**, upload
   [samples/pr-form-sample.xlsx](samples/pr-form-sample.xlsx), **Create draft from form**. The
   two lines, account, shipping and special instructions become a draft; add the need-by date,
   category and how the vendor was chosen, then submit.

## Act 5. Reports and records (Bailey or Frankie)

- **Reports:** spend by cost type, category, project and account; small-business share; days
  at each stage; approvals waiting longest; requests past their need-by date.
- **All requests → Export logs (Excel)** and **PR Log (CSV)**: the PR Log in its old layout,
  plus receiving and other sheets.
- **Admin → Email:** every message the demo would have sent.
- **Admin → Status:** health checks, the mail sender and the SAM.gov worker.

## Show the post-pilot rules

Stop the demo and start it with the pilot's order override off:

```bash
docker run --rm -p 127.0.0.1:8000:8080 --env-file docs/demo/env.example \
  -e PT_PILOT_ORDER_OVERRIDE=false procurement-tracker:demo
```

Repeat Act 2: the exclusion is now in the order checklist as a must-fix item and the order is
refused even with a reason. The page says that Flag and Review results can still be overridden,
and an exclusion or an expired registration can't.

## Sample files

All fictional, in [samples/](samples/):

| File | For |
|---|---|
| `pr-log-sample.csv` | Act 4: PR Log history import (the old PR Log columns) |
| `pr-form-sample.xlsx` | Act 4: a request on the old Excel PR Request Form |
| `vendor-document-sample.pdf` | Act 2: stand-in for the SAM.gov reports and Size and Socio form |

`tests/test_demo_kit.py` checks that the samples import as described here and that the demo
settings need no secrets.

## Not shown in the demo

- **Entra sign-in and local accounts.** The demo uses the pick-a-person page, which is refused
  in production. Production signs in with Entra, or with local accounts when
  `PT_REQUIRE_ENTRA=false` ([deploy-onprem.md](../runbooks/deploy-onprem.md) step 6).
- **Real email.** Messages go to the log; production sends through the mail relay.
- **Live SAM.gov.** Production uses an API key and network access to api.sam.gov.
- **PostgreSQL, backups, TLS and the proxy.** See [deploy-onprem.md](../runbooks/deploy-onprem.md).
