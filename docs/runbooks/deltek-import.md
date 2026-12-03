# Importing projects and accounts from Deltek Costpoint

Admins can keep the project and account lists in sync with Deltek without retyping them.
Projects and accounts can also still be edited one at a time under **Admin → Reference data**.

## In the app (any admin)

1. In Costpoint, export the project list or the chart of accounts to **Excel (.xlsx) or CSV**.
   Any Costpoint screen, lookup or report that you can export works, as long as it includes the
   ID and the name. Exact menu names vary by Costpoint version and by your security setup.
   - **Projects:** include Project ID and Project Name. Also include Active, and/or Allow
     Charges, so that closed or non-chargeable projects can't be picked on a PR. Export only the
     chargeable (lowest) project level, the one requestors charge to. Higher levels would show
     up as projects too.
   - **Accounts:** include Account ID and Account Name. Either add a Direct/Indirect column, or
     export direct and indirect accounts as separate files and choose the type when uploading.
   - Database-style headings (`PROJ_ID`, `PROJ_NAME`, `ACTIVE_FL`, `ALLOW_CHARGES_FL`,
     `ACCT_ID`, `ACCT_NAME`) and screen-style headings (`Project ID`, `Project Name`, `Active`,
     `Allow Charges`) are both recognised.
   - Optional: a program name column (for example `Top Level Project`) and `PM Email` /
     `Program Lead Email`, to set the approvers. Costpoint stores managers by employee ID, so
     these email columns usually have to be added in Excel before uploading.
2. Go to **Admin → Reference data → Import from Deltek**. Choose Projects or Accounts and upload
   the file.
3. Read the preview. It shows every add, update, deactivation and skipped row, with the reason
   for each. Nothing has been saved yet.
4. Click **Apply these changes**. The file, its SHA-256 checksum and the list of changes are
   recorded in the audit history.

### What the import never does

- It never deletes anything.
- It never changes a record's identity: rows are matched to existing records by project or
  account number, so old requests keep their project.
- It never clears a project's leads. Leads are only set when the file has a lead email column,
  and only for people who already exist under **Users**.

**Deactivate active records not in this file** is off by default. Turn it on only when the file
is a complete export of everything that should stay selectable.

## Scheduled import (optional)

If Costpoint's Process Server can drop a scheduled export onto a file share the server can read, a cron job can
keep the lists current:

```bash
docker compose exec -T app sh -c '. /run/secrets/app_secrets && export PT_DATABASE_URL="postgresql+psycopg://procurement:$(cat /run/secrets/db_password)@db/procurement" && python -m app.cli import-reference projects /imports/projects.csv --apply'
```

Without `--apply`, the command only prints the changes it would make. Exit codes are:
0 = nothing to change, 1 = changes pending, 2 = the file could not be read.

## Live Costpoint connection (not built; see OPEN-7 in DECISIONS.md)

Which route fits depends on where Costpoint runs:

- **Costpoint on-prem:** the simplest option is a scheduled export to a file share (above).
  Another option is a read-only database account limited to a view of the project and account
  tables, which this app would read on a schedule. Your Costpoint admin and DBA would own that
  view.
- **Costpoint in Deltek's cloud:** use Costpoint's web-service API. This needs a
  Deltek-licensed integration (service) account. Its credentials would be stored with the
  app's other runtime secrets, never in the repo.

In both cases the app would reuse the same matching and preview logic, so nothing about how
records are updated would change.
