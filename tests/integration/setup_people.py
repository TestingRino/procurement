"""Setup: the local admin signs in, sets each demo person's temporary password, and each person signs in
and chooses their own (run sheet step 9 for a staging server; smoke-landing runbook § Local accounts)."""

import json
import secrets

from drv import EVID, Session, admin_password, log, user_ids

PEOPLE = [
    "requestor@example.com",
    "projlead@example.com",
    "proglead@example.com",
    "finance@example.com",
    "hr@example.com",
    "exec@example.com",
    "buyer@example.com",
    "buyer2@example.com",
    "itsec@example.com",
    "itsec2@example.com",
]

admin = Session("integ-admin")
admin.login("integ-admin@example.com", admin_password())
ids = user_ids(admin)
log(who="integ-admin", step="user ids", http=200, flash=[], ids=ids)
for email in PEOPLE:
    temp = "temp " + secrets.token_urlsafe(12)
    admin.submit(
        "/admin/users", rf"/admin/users/{ids[email]}/password$", f"set temporary password for {email}", password=temp
    )
    s = Session(email)
    s.login(email, temp)
print("PASS", json.dumps({"people": len(PEOPLE), "ids": ids}))
(EVID / "ids.json").write_text(json.dumps(ids))
