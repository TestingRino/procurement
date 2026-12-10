"""SAM.gov result rules (REQ-021): Clear, Review or Flag, with reasons. Ported from vendor-check."""

from datetime import date

from app.sam.assess import assess
from app.sam.sam import Lookup, Vendor

TODAY = date(2026, 10, 21)
REPS = {"certifications": {"fARResponses": [{"provisionId": "x"}]}}


def registration(**changes) -> dict:
    reg = {
        "ueiSAM": "UEI000000001",
        "cageCode": "1ABC2",
        "legalBusinessName": "ACME LLC",
        "registrationStatus": "Active",
        "registrationExpirationDate": "2027-06-01",
        "purposeOfRegistrationCode": "Z2",
        "purposeOfRegistrationDesc": "All Awards",
        "exclusionStatusFlag": "N",
    }
    return reg | changes


def entities(*records) -> Lookup:
    return Lookup({}, 200, {"totalRecords": len(records), "entityData": list(records)})


def exclusions(count: int = 0, by: str = "ueiSAM") -> Lookup:
    return Lookup({by: "x"}, 200, {"totalRecords": count, "excludedEntity": [{}] * count})


def run(entity_lookup: Lookup, excl: Lookup | None = None):
    return assess(entity_lookup, excl or exclusions(), TODAY, warn_days=30)


def one(**changes) -> Lookup:
    return entities({"entityRegistration": registration(**changes), "repsAndCerts": REPS})


def test_REQ_021_clean_active_vendor_is_clear():
    check = run(one())
    assert (check.result, check.reasons) == ("Clear", [])
    assert check.days_left == 223


def test_REQ_021_active_exclusion_flags():
    assert run(one(), exclusions(1)).result == "Flag"
    assert run(one(exclusionStatusFlag="Y")).result == "Flag"


def test_REQ_021_expired_registration_flags():
    check = run(one(registrationStatus="Expired", registrationExpirationDate="2026-09-01"))
    assert check.result == "Flag"
    assert any("Expired" in r for r in check.reasons)


def test_REQ_021_expiring_soon_is_review():
    check = run(one(registrationExpirationDate="2026-11-08"))
    assert check.result == "Review"
    assert any("18 days" in r for r in check.reasons)


def test_REQ_021_not_found_and_name_only_exclusion_are_review():
    check = run(entities(), exclusions(1, by="exclusionName"))
    assert check.result == "Review"
    assert len(check.reasons) == 2
    assert check.exclusions == "1 possible (name match)"


def test_REQ_021_several_name_matches_is_review():
    reg2 = registration(ueiSAM="UEI000000002", legalBusinessName="ACME TWO")
    check = run(entities({"entityRegistration": registration()}, {"entityRegistration": reg2}))
    assert check.result == "Review"
    assert "UEI000000002" in check.reasons[0]


def test_REQ_021_assistance_only_without_reps_is_review():
    lookup = entities({"entityRegistration": registration(purposeOfRegistrationCode="Z1")})
    check = run(lookup)
    assert check.result == "Review"
    assert len(check.reasons) == 2
    assert check.reps_certs == "No"


def test_REQ_021_hidden_record_is_review():
    check = run(entities({"entityRegistration": "This entity has opted out of public search."}))
    assert check.result == "Review"


def test_REQ_021_lookup_failure_is_review():
    failed = Lookup({}, 403, None, "HTTP 403: An invalid API key was supplied.")
    check = run(failed, failed)
    assert check.result == "Review"
    assert any("403" in r for r in check.reasons)


def test_REQ_021_listed_id_that_differs_from_sam_is_review():
    vendor = Vendor(2, "Acme", "UEI000000001", "9Z999")
    check = assess(one(), exclusions(), TODAY, warn_days=30, vendor=vendor)
    assert check.result == "Review"
    assert check.reasons == ["Listed CAGE 9Z999 differs from SAM.gov CAGE 1ABC2"]
