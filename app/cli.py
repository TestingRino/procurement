"""Operator commands.

  python -m app.cli seed                  load starting reference data (safe to re-run)
  python -m app.cli send-mail [--loop]    send queued notification emails (--loop also sends
                                          approval reminders/escalations once an hour)
  python -m app.cli send-reminders        queue approval reminders and escalations now
  python -m app.cli sam-check --vendor ID | --due
                                          check one vendor, or the vendors due for a check, in
                                          SAM.gov now (send-mail --loop also re-checks due vendors
                                          through the day, within the daily check limit)
  python -m app.cli check-config          print routing/config problems; exit 1 if any
  python -m app.cli demo-users            (not production) create sample users to log in as
  python -m app.cli bootstrap-local-admin create/update the local admin (staging, PT_LOCAL_AUTH)
  python -m app.cli import-reference projects|accounts FILE [--apply] [--deactivate-missing]
                                          [--cost-type direct|indirect]
                                          import a Deltek CSV/XLSX export; without --apply it only
                                          prints what would change (exit 1 if there are changes)

Exit codes: 0 ok, 1 problems found, 2 error.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time

from app.config import get_settings
from app.db import SessionLocal


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m app.cli", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed")
    m = sub.add_parser("send-mail")
    m.add_argument(
        "--loop",
        action="store_true",
        help="keep running: send mail every 30 seconds and approval reminders once an hour",
    )
    sub.add_parser("send-reminders", help="queue approval reminders and escalations now")
    sc = sub.add_parser("sam-check", help="check vendors in SAM.gov now; exit 1 if any result is not Clear")
    which = sc.add_mutually_exclusive_group(required=True)
    which.add_argument("--vendor", type=int, help="the vendor's id (in the Vendors page's History link)")
    which.add_argument("--due", action="store_true", help="every vendor due for a check, within today's limit")
    sub.add_parser("check-config")
    h = sub.add_parser("health", help="deep health check: exit 0 if healthy, 1 if not (for monitors)")
    h.add_argument("--only", default="", help="comma-separated subset of: database, mail, uploads")
    vf = sub.add_parser("verify-files", help="check every uploaded file against its recorded size and SHA-256")
    vf.add_argument("--quick", action="store_true", help="existence and size only (fast; skips the checksum)")
    sub.add_parser("demo-users")
    sub.add_parser("demo-data", help="example requests in every stage (staging/demo only; skipped if already loaded)")
    sub.add_parser(
        "bootstrap-local-admin",
        help="create/update the local admin from PT_LOCAL_ADMIN_EMAIL + PT_LOCAL_ADMIN_PASSWORD",
    )
    imp = sub.add_parser("import-reference", help="import projects or accounts from a Deltek export")
    imp.add_argument("kind", choices=["projects", "accounts"])
    imp.add_argument("file")
    imp.add_argument("--apply", action="store_true", help="write the changes (default: preview only)")
    imp.add_argument("--deactivate-missing", action="store_true", help="deactivate active records not in the file")
    imp.add_argument("--cost-type", choices=["direct", "indirect"], help="for accounts files without a type column")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.Formatter.converter = time.gmtime

    db = SessionLocal()
    try:
        if args.cmd == "seed":
            from app.seed import seed

            added = seed(db)
            print("\n".join(f"added {a}" for a in added) or "nothing to add; reference data already present")
            return 0
        if args.cmd == "send-mail":
            from app.mailer import send_pending
            from app.workflow import send_reminders

            # Stop promptly (between batches) when the container is asked to stop.
            stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
            last_reminder = 0.0
            next_sam = 0.0
            while not stop.is_set():
                try:
                    if args.loop and time.monotonic() - last_reminder >= 3600:
                        r, e = send_reminders(db)
                        db.commit()
                        last_reminder = time.monotonic()
                        if r or e:
                            print(f"queued {r} reminder(s), {e} escalation(s)")
                    if args.loop and time.monotonic() >= next_sam:
                        next_sam = time.monotonic() + _sam_tick(db)
                    sent, failed = send_pending(db)
                    if sent or failed:
                        print(f"sent {sent}, failed {failed}")
                    if not args.loop:
                        return 1 if failed else 0
                except Exception as e:
                    # A running mail loop must not die: it would stop every notification and reminder.
                    if not args.loop:
                        raise
                    db.rollback()
                    logging.getLogger("procurement.mail").exception("mail loop error, retrying in 30 s: %s", e)
                stop.wait(30)
            return 0
        if args.cmd == "send-reminders":
            from app.workflow import send_reminders

            r, e = send_reminders(db)
            db.commit()
            print(f"queued {r} reminder(s), {e} escalation(s)")
            return 0
        if args.cmd == "check-config":
            from app.workflow import validate_rules

            problems = validate_rules(db)
            for prob in problems:
                print(f"PROBLEM: {prob}")
            return 1 if problems else 0
        if args.cmd == "verify-files":
            from app.storage import verify_attachments

            checked, problems, orphans = verify_attachments(db, quick=args.quick)
            for p in problems:
                print(f"PROBLEM: {p}")
            print(
                f"{checked} file(s) checked{' (size only)' if args.quick else ''}; {len(problems)} problem(s); "
                f"{len(orphans)} file(s) not referenced by the database (harmless)."
            )
            return 1 if problems else 0
        if args.cmd == "health":
            from app.health import overall_ok, run_checks

            only = {x.strip() for x in args.only.split(",") if x.strip()} or None
            checks = run_checks(db, only)
            for c in checks:
                print(f"{'OK  ' if c.ok else 'FAIL'} {c.name}: {c.detail}{'  [warning]' if c.warn and c.ok else ''}")
            return 0 if overall_ok(checks) else 1
        if args.cmd == "demo-users":
            if get_settings().env == "production":
                print("demo-users is not allowed in production", file=sys.stderr)
                return 2
            from app.demo import create_demo_users

            print("\n".join(create_demo_users(db)))
            return 0
        if args.cmd == "demo-data":
            if get_settings().env == "production":
                print("demo-data is not allowed in production", file=sys.stderr)
                return 2
            from app.demo_data import create_demo_requests

            print("\n".join(create_demo_requests(db)))
            return 0
        if args.cmd == "bootstrap-local-admin":
            return _bootstrap_local_admin(db)
        if args.cmd == "import-reference":
            return _import_reference(db, args)
        if args.cmd == "sam-check":
            return _sam_check(db, args)
    except Exception as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 2


def _sam_tick(db) -> float:  # type: ignore[no-untyped-def]
    """One pass of the daily SAM.gov re-check in the mail loop; returns seconds until the next pass."""
    from app.sam import register

    if not register.configured():
        return 3600
    done = register.run_due_checks(db)
    if done:
        print("SAM.gov: " + ", ".join(f"vendor {c.vendor_id} {c.result}" for c in done))
    # Nothing due, today's limit used, or SAM.gov not answering: look again in an hour.
    return 0 if done and done[-1].lookup_ok else 3600


def _sam_check(db, args) -> int:  # type: ignore[no-untyped-def]
    from app.models import Vendor
    from app.sam import register

    if args.vendor is not None:
        vendor = db.get(Vendor, args.vendor)
        if vendor is None:
            print(f"no vendor with id {args.vendor}", file=sys.stderr)
            return 2
        done = [register.run_check(db, vendor, None)]
        db.commit()
    else:
        done = register.run_due_checks(db, batch=10_000)
    for c in done:
        print(f"vendor {c.vendor_id}: {c.result}" + "".join(f"\n  {r}" for r in c.reasons))
    print(f"{len(done)} vendor(s) checked")
    return 1 if any(c.result != "Clear" for c in done) else 0


def _import_reference(db, args) -> int:  # type: ignore[no-untyped-def]
    import hashlib
    from pathlib import Path

    from app import importer
    from app.models import CostType
    from app.workflow import audit

    path = Path(args.file)
    data = path.read_bytes()
    ct = CostType(args.cost_type) if args.cost_type else None
    rows = importer.read_table(path.name, data)
    try:
        if args.apply:
            plan = importer.apply_import(
                db, args.kind, rows, default_cost_type=ct, deactivate_missing=args.deactivate_missing
            )
        else:
            plan = importer.plan_import(
                db, args.kind, rows, default_cost_type=ct, deactivate_missing=args.deactivate_missing
            )
    except importer.ImportFileError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    for c in plan.changes:
        if c.action != "unchanged":
            print(f"{c.action:10} {c.number:30} {c.name}  {'; '.join(c.details)}")
    counts = {a: plan.count(a) for a in ("add", "update", "deactivate", "unchanged", "skip")}
    print(", ".join(f"{v} {k}" for k, v in counts.items()))
    if args.apply:
        audit(
            db,
            None,
            None,
            "reference_imported",
            f"CLI import of {args.kind} from {path.name}: {counts}",
            file=path.name,
            sha256=hashlib.sha256(data).hexdigest(),
            columns=plan.columns,
        )
        db.commit()
        return 0
    db.rollback()
    return 1 if plan.has_writes else 0


def _bootstrap_local_admin(db) -> int:  # type: ignore[no-untyped-def]
    """Idempotent: makes sure the configured local admin exists, is active, has both admin roles
    and the password from the secret (rotating the secret rotates the password). Prints no secrets."""
    from sqlalchemy import func, select

    from app.models import User
    from app.passwords import hash_password, password_problems, verify_password
    from app.workflow import audit

    s = get_settings()
    if not s.local_admin_bootstrap:
        print(
            "Local admin not configured (needs PT_LOCAL_AUTH=true, PT_LOCAL_ADMIN_EMAIL, PT_LOCAL_ADMIN_PASSWORD); skipping."
        )
        return 0
    email = s.local_admin_email.strip().lower()
    problems = password_problems(s.local_admin_password, email)
    if problems:
        print("ERROR: PT_LOCAL_ADMIN_PASSWORD: " + " ".join(problems), file=sys.stderr)
        return 2
    user = db.scalar(select(User).where(func.lower(User.email) == email))
    if user is None:
        user = User(email=email, display_name=s.local_admin_name)
        db.add(user)
    user.is_active = True
    user.roles = "procurement_admin,finance_admin"
    changed = not verify_password(s.local_admin_password, user.password_hash)
    if changed:
        user.password_hash = hash_password(s.local_admin_password)
        user.must_change_password = False
        user.failed_logins, user.locked_until = 0, None
        db.flush()
        audit(db, None, None, "password_set", f"Local admin {email} password set from PT_LOCAL_ADMIN_PASSWORD")
    db.commit()
    print(f"Local admin {email} ready ({'password updated' if changed else 'unchanged'}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
