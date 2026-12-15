"""Result rules: Clear, Review or Flag, with every reason (requirements.md, Result rules)."""

from dataclasses import dataclass, field
from datetime import date

from app.sam.sam import Lookup, Vendor, entities


@dataclass
class Check:
    """What SAM.gov says about one vendor, and why it needs attention."""

    flags: list[str] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)
    legal_name: str = ""
    uei: str = ""
    cage: str = ""
    status: str = ""
    expires: str = ""
    days_left: int | None = None
    purpose: str = ""
    exclusions: str = ""
    reps_certs: str = ""

    @property
    def result(self) -> str:
        return "Flag" if self.flags else "Review" if self.reviews else "Clear"

    @property
    def reasons(self) -> list[str]:
        return self.flags + self.reviews


def assess(
    entity: Lookup,
    exclusion: Lookup,
    today: date,
    warn_days: int = 30,
    vendor: Vendor | None = None,
) -> Check:
    """Apply the result rules to one vendor's entity and exclusion lookups."""
    check = Check()
    _check_entity(check, entity, today, warn_days)
    if vendor:
        _identity_rules(check, vendor)
    _check_exclusions(check, exclusion)
    return check


def _identity_rules(check: Check, vendor: Vendor) -> None:
    """A UEI or CAGE on the list that SAM.gov disagrees with needs a person."""
    pairs = (("UEI", vendor.uei, check.uei), ("CAGE", vendor.cage, check.cage))
    for kind, listed, found in pairs:
        if listed and found and listed.upper() != found.upper():
            check.reviews.append(f"Listed {kind} {listed} differs from SAM.gov {kind} {found}")


def _label(record: dict) -> str:
    reg = record.get("entityRegistration")
    if not isinstance(reg, dict):
        return "record hidden from public view"
    return f"{reg.get('legalBusinessName')} (UEI {reg.get('ueiSAM')})"


def _check_entity(check: Check, found: Lookup, today: date, warn_days: int) -> None:
    records = entities(found)
    if found.error:
        check.reviews.append(f"Entity lookup failed: {found.error}")
    elif not records:
        check.reviews.append("No SAM.gov registration found for this vendor")
    elif len(records) > 1:
        total = (found.data or {}).get("totalRecords", len(records))
        names = "; ".join(_label(r) for r in records[:5])
        check.reviews.append(f"{total} SAM.gov entities match this name: {names}")
    elif not isinstance(records[0].get("entityRegistration"), dict):
        check.reviews.append("SAM.gov record is hidden from public view")
    else:
        _read_registration(check, records[0]["entityRegistration"], today)
        _registration_rules(check, records[0]["entityRegistration"], warn_days)
        _reps_rules(check, records[0])


def _read_registration(check: Check, reg: dict, today: date) -> None:
    check.legal_name = reg.get("legalBusinessName") or ""
    check.uei = reg.get("ueiSAM") or ""
    check.cage = reg.get("cageCode") or ""
    check.status = reg.get("registrationStatus") or ""
    check.expires = reg.get("registrationExpirationDate") or ""
    check.purpose = reg.get("purposeOfRegistrationDesc") or ""
    try:
        check.days_left = (date.fromisoformat(check.expires) - today).days
    except ValueError:
        check.days_left = None


def _registration_rules(check: Check, reg: dict, warn_days: int) -> None:
    if check.status != "Active":
        check.flags.append(f"Registration status is {check.status or 'not given'}")
    if reg.get("exclusionStatusFlag") == "Y":
        check.flags.append("SAM.gov shows an active exclusion on this registration")
    if reg.get("purposeOfRegistrationCode") == "Z1":
        check.reviews.append("Registered for federal assistance awards only, not contracts")
    days = check.days_left
    if check.status == "Active" and days is not None and days <= warn_days:
        check.reviews.append(f"Registration expires in {days} days ({check.expires})")


def _reps_rules(check: Check, record: dict) -> None:
    certs = (record.get("repsAndCerts") or {}).get("certifications") or {}
    on_file = bool(certs.get("fARResponses") or certs.get("dFARResponses"))
    check.reps_certs = "Yes" if on_file else "No"
    if not on_file:
        check.reviews.append("No FAR/DFARS reps and certs on file")


def _describe(record: dict) -> str:
    details = record.get("exclusionDetails") or {}
    name = (record.get("exclusionIdentification") or {}).get("entityName") or "unnamed"
    kind = details.get("exclusionType") or "type not given"
    return f"{name}: {kind}, {details.get('excludingAgencyName') or 'agency not given'}"


def _check_exclusions(check: Check, found: Lookup) -> None:
    if found.error:
        check.reviews.append(f"Exclusion lookup failed: {found.error}")
        return
    records = (found.data or {}).get("excludedEntity") or []
    count = (found.data or {}).get("totalRecords", len(records))
    check.exclusions = str(count)
    if not count:
        return
    detail = "; ".join(_describe(r) for r in records[:3])
    if "exclusionName" in found.params:
        check.exclusions = f"{count} possible (name match)"
        check.reviews.append(f"Possible exclusion match by name, confirm identity: {detail}")
    else:
        check.flags.append(f"{count} active exclusion record(s): {detail}")
