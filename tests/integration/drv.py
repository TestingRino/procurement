"""Browser-like driver for the integration stack: signs in, reads the app's own forms, submits them.

Every step is appended to <work>/evidence/steps.jsonl (who, what, HTTP status, flash messages). The work
folder (INTEG_WORK, default ~/.cache/procurement-integ) is made by prepare.sh; see README.md."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

WORK = Path(
    os.environ.get("INTEG_WORK")
    or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "procurement-integ"
)
URL = os.environ.get("INTEG_URL", "https://localhost:18443")
CERT = str(WORK / "tls" / "server.crt")
EVID = WORK / "evidence"
EVID.mkdir(parents=True, exist_ok=True)
LOG = EVID / "steps.jsonl"
BUSINESS_TZ = ZoneInfo(os.environ.get("PT_TIMEZONE", "America/Chicago"))
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
NEW_PW = "integration walk-through 2026"  # what each demo person changes to (throwaway stack only)


class ScenarioError(AssertionError):
    pass


def log(**kw) -> None:
    kw["t"] = time.strftime("%H:%M:%S")
    with LOG.open("a") as f:
        f.write(json.dumps(kw) + "\n")


class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._f = self._sel = self._opt = self._ta = self._st = None
        self._byid: dict[str, dict] = {}
        self._ext: dict[str, dict] = {}  # controls outside their form, linked by form="id"

    @staticmethod
    def _blank(action: str = "") -> dict:
        return {"action": action, "fields": [], "selects": {}, "radios": {}, "checks": {}}

    def merge(self) -> None:
        for fid, ext in self._ext.items():
            f = self._byid.get(fid)
            if f is not None:
                f["fields"] += ext["fields"]
                for k in ("selects", "radios", "checks"):
                    for n, v in ext[k].items():
                        f[k].setdefault(n, []).extend(v)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._f = self._blank(a.get("action", ""))
            self.forms.append(self._f)
            if a.get("id"):
                self._byid[a["id"]] = self._f
            return
        tgt = self._ext.setdefault(a["form"], self._blank()) if a.get("form") else self._f
        n = a.get("name")
        if tag == "option" and self._sel:
            self._opt = [a.get("value"), "", "selected" in a]
            self._st["selects"][self._sel].append(self._opt)
            return
        if tgt is None:
            return
        if tag == "input" and n:
            self._input(tgt, n, a)
        elif tag == "select" and n:
            self._sel, self._st = n, tgt
            tgt["selects"].setdefault(n, [])
        elif tag == "textarea" and n:
            self._ta = [n, ""]
            tgt["fields"].append(self._ta)

    @staticmethod
    def _input(tgt: dict, n: str, a: dict) -> None:
        kind = (a.get("type") or "text").lower()
        if kind in ("submit", "button", "file", "image", "reset"):
            return
        if kind in ("radio", "checkbox"):
            tgt["radios" if kind == "radio" else "checks"].setdefault(n, []).append(
                (a.get("value", "on"), "checked" in a)
            )
        else:
            tgt["fields"].append([n, a.get("value", "")])

    def handle_data(self, d):
        if self._opt is not None:
            self._opt[1] += d
        elif self._ta is not None:
            self._ta[1] += d

    def handle_endtag(self, tag):
        if tag == "form":
            self._f = None
        elif tag == "select":
            self._sel = self._opt = None
        elif tag == "option" and self._opt is not None:
            if self._opt[0] is None:
                self._opt[0] = self._opt[1].strip()
            self._opt = None
        elif tag == "textarea":
            self._ta = None


class Form:
    def __init__(self, raw: dict) -> None:
        self.action = raw["action"]
        self.raw = raw

    def option(self, name: str, label: str) -> str:
        for value, text, _ in self.raw["selects"][name]:
            if label.lower() in text.lower() and value:
                return value
        raise ScenarioError(f"no option {label!r} in {name}: {[t.strip() for _, t, _ in self.raw['selects'][name]]}")

    def options(self, name: str) -> list[tuple[str, str]]:
        return [(v, t.strip()) for v, t, _ in self.raw["selects"].get(name, []) if v]

    def data(self, **over) -> dict[str, list[str]]:
        d: dict[str, list[str]] = {}
        for n, v in self.raw["fields"]:
            d.setdefault(n, []).append(v)
        for n, opts in self.raw["selects"].items():
            chosen = [o[0] for o in opts if o[2]] or ([opts[0][0]] if opts else [])
            d[n] = chosen
        for n, opts in self.raw["radios"].items():
            chosen = [v for v, c in opts if c]
            if chosen:
                d[n] = chosen
        for n, opts in self.raw["checks"].items():
            chosen = [v for v, c in opts if c]
            if chosen:
                d[n] = chosen
        for k, v in over.items():
            if v is None:
                d.pop(k, None)
            else:
                d[k] = [str(x) for x in v] if isinstance(v, list) else [str(v)]
        return d


def forms(html: str) -> list[Form]:
    p = _Forms()
    p.feed(html)
    p.merge()
    return [Form(f) for f in p.forms]


def flashes(html: str) -> list[tuple[str, str]]:
    return [
        (k, unescape(re.sub(r"\s+", " ", m)).strip())
        for k, m in re.findall(r'<div class="flash (\w+)"[^>]*>(.*?)</div>', html, re.S)
    ]


def status_of(html: str) -> str:
    m = re.search(r'<span class="status s-(\w+)">', html)
    return m.group(1) if m else "?"


class Session:
    def __init__(self, who: str) -> None:
        self.who = who
        self.c = httpx.Client(base_url=URL, verify=CERT, follow_redirects=False, timeout=60)

    def get(self, path: str, expect: int = 200) -> httpx.Response:
        r = self.c.get(path)
        if r.status_code != expect:
            raise ScenarioError(f"{self.who}: GET {path} -> {r.status_code}, expected {expect}")
        return r

    def form(self, page: str, action: str, index: int = 0) -> Form:
        html = self.get(page).text
        found = [f for f in forms(html) if re.search(action, f.action)]
        if len(found) <= index:
            raise ScenarioError(f"{self.who}: no form {action!r} on {page}; have {[f.action for f in forms(html)]}")
        return found[index]

    def has_form(self, page: str, action: str) -> bool:
        return any(re.search(action, f.action) for f in forms(self.get(page).text))

    def post(self, path: str, data: dict, files=None, step: str = "") -> tuple[int, list, str]:
        r = self.c.post(path, data=data, files=files)
        code, html = r.status_code, r.text
        if r.is_redirect:
            nxt = self.c.get(r.headers["location"])
            html = nxt.text
        fl = flashes(html)
        log(who=self.who, step=step or path, http=code, flash=fl)
        if code >= 500:
            raise ScenarioError(f"{self.who}: POST {path} -> {code}")
        return code, fl, html

    def submit(self, page: str, act: str, step: str, files=None, index: int = 0, ok: bool = True, **over):
        f = self.form(page, act, index)
        code, fl, html = self.post(f.action, f.data(**over), files=files, step=step)
        errors = [m for k, m in fl if k == "error"]
        if ok is True and (errors or code >= 400):
            raise ScenarioError(f"{self.who}: {step}: HTTP {code}, {errors or html[:300]}")
        if ok is False and not (errors or code >= 400):
            raise ScenarioError(f"{self.who}: {step}: expected a refusal, got HTTP {code} {fl}")
        return code, fl, html

    def login(self, email: str, password: str) -> None:
        f = self.form("/login", r"^/login$")
        r = self.c.post("/login", data=f.data(email=email, password=password))
        if r.status_code != 303:
            raise ScenarioError(f"{self.who}: sign-in failed: HTTP {r.status_code}")
        if r.headers["location"].endswith("/me/password"):
            self.submit(
                "/me/password",
                r"/me/password",
                "change temporary password",
                current=password,
                new=NEW_PW,
                confirm=NEW_PW,
            )
        log(who=self.who, step="signed in", http=303, flash=[])


def admin_password() -> str:
    text = (WORK / "pw" / "app_env.sh").read_text()
    return re.search(r"PT_LOCAL_ADMIN_PASSWORD='([^']+)'", text).group(1)


def user_ids(admin: Session) -> dict[str, int]:
    html = admin.get("/admin/users").text
    out = {}
    for m in re.finditer(r"/admin/users/(\d+)/password", html):
        emails = re.findall(r"[\w.+-]+@example\.com", html[: m.start()])
        if emails:
            out.setdefault(emails[-1], int(m.group(1)))
    return out


def sign_in(email: str) -> Session:
    s = Session(email)
    s.login(email, admin_password() if email.startswith("integ-admin") else NEW_PW)
    return s


def today(days: int = 0) -> str:
    """A business date as the app counts them (PT_TIMEZONE), not the machine's date."""
    return (datetime.now(BUSINESS_TZ).date() + timedelta(days=days)).isoformat()


def attach(sess: Session, rid: int, category: str) -> None:
    """Upload a small PDF to a request under a file category, through the request page's upload form."""
    page = f"/requests/{rid}"
    f = next(x for x in forms(sess.get(page).text) if x.action == f"{page}/files" and "category" in x.raw["selects"])
    files = {"file": (category.replace(" ", "_") + ".pdf", PDF, "application/pdf")}
    sess.post(f.action, f.data(category=f.option("category", category)), files=files, step=f"attach {category}")


def approve_as(emails: tuple[str, ...], rid: int) -> None:
    """Each of these people approves their step on the request, if they have one (others get 404 or no form)."""
    page, decide = f"/requests/{rid}", rf"/requests/{rid}/steps/\d+/decide"
    for s in (sign_in(e) for e in emails):
        r = s.c.get(page)
        if r.status_code == 200 and any(re.search(decide, f.action) for f in forms(r.text)):
            s.submit(page, decide, "approve", decision="approve", comment="ok")
