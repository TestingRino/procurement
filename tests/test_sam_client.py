"""SAM.gov client (REQ-020): query choice, sections requested, key handling. Ported from vendor-check."""

import json
from unittest import mock
from urllib.request import Request

from app.sam import sam
from app.sam.sam import Vendor


def fake_get(responses: dict[str, object]):
    """Return a getter that answers by URL, and the list of calls it saw."""
    calls = []

    def get(url: str, params: dict[str, str]) -> tuple[int, bytes]:
        calls.append((url, dict(params)))
        body = responses.get(url, {"totalRecords": 0})
        return 200, body if isinstance(body, bytes) else json.dumps(body).encode()

    return get, calls


def entity(uei: str, **reps) -> dict:
    return {"entityRegistration": {"ueiSAM": uei}, "repsAndCerts": reps}


def test_REQ_020_uei_is_preferred_over_cage_and_name():
    get, calls = fake_get({})
    sam.find_entity(get, Vendor(2, "Acme", "UEI000000001", "1ABC2"))
    assert calls[0][1]["ueiSAM"] == "UEI000000001"
    assert "cageCode" not in calls[0][1]


def test_REQ_020_cage_then_name_when_no_uei():
    get, calls = fake_get({})
    sam.find_entity(get, Vendor(2, "Acme", "", "1ABC2"))
    sam.find_entity(get, Vendor(3, "Acme", "", ""))
    assert calls[0][1]["cageCode"] == "1ABC2"
    assert calls[1][1]["legalBusinessName"] == "Acme"


def test_REQ_020_entity_request_includes_reps_and_certs():
    get, calls = fake_get({})
    sam.find_entity(get, Vendor(2, "", "UEI000000001", ""))
    assert "repsAndCerts" in calls[0][1]["includeSections"].split(",")
    assert calls[0][0] == sam.ENTITY_URL


def test_REQ_020_exclusions_use_uei_from_entity_record():
    body = {"totalRecords": 1, "entityData": [entity("UEI000000009")]}
    get, calls = fake_get({sam.ENTITY_URL: body})
    found = sam.find_entity(get, Vendor(2, "Acme", "", "1ABC2"))
    sam.find_exclusions(get, Vendor(2, "Acme", "", "1ABC2"), found)
    assert calls[1] == (sam.EXCLUSION_URL, {"ueiSAM": "UEI000000009"})


def test_REQ_020_exclusions_by_name_when_no_uei_anywhere():
    get, calls = fake_get({})
    found = sam.find_entity(get, Vendor(2, "Acme Supply", "", ""))
    sam.find_exclusions(get, Vendor(2, "Acme Supply", "", ""), found)
    assert calls[1] == (sam.EXCLUSION_URL, {"exclusionName": "Acme Supply"})


def test_REQ_020_prefers_combined_far_and_dfars_pdf():
    links = {"farPDF": "https://x/far.pdf", "farAndDfarsPDF": "https://x/both.pdf"}
    assert sam.reps_pdf_link(entity("U", pdfLinks=links)) == "https://x/both.pdf"
    assert sam.reps_pdf_link(entity("U", pdfLinks={"farPDF": "https://x/far.pdf"})) == "https://x/far.pdf"
    assert sam.reps_pdf_link(entity("U")) is None


def test_REQ_020_http_error_is_reported_not_raised():
    def get(url, params):
        return 429, b'{"message": "rate limit exceeded"}'

    found = sam.find_entity(get, Vendor(2, "", "UEI000000001", ""))
    assert found.error and "429" in found.error


def test_REQ_020_live_key_goes_in_header_not_url():
    response = mock.MagicMock(status=200)
    response.read.return_value = b"{}"
    response.__enter__.return_value = response
    with mock.patch.object(sam.OPENER, "open", return_value=response) as opened:
        sam.live_getter("SECRET-KEY")(sam.ENTITY_URL, {"ueiSAM": "UEI000000001"})
    request = opened.call_args.args[0]
    assert "SECRET-KEY" not in request.full_url
    assert request.get_header("X-api-key") == "SECRET-KEY"


def test_REQ_020_key_dropped_on_redirect_away_from_sam():
    request = Request(sam.ENTITY_URL, headers={"X-Api-Key": "SECRET-KEY"})  # noqa: S310 (fixed https URL)
    guard = sam.KeyGuard()
    away = guard.redirect_request(request, None, 302, "Found", {}, "https://files.example.com/a.pdf")
    stay = guard.redirect_request(request, None, 302, "Found", {}, "https://api.sam.gov/b.pdf")
    assert away is not None and not away.has_header("X-api-key")
    assert stay is not None and stay.get_header("X-api-key") == "SECRET-KEY"


def test_REQ_020_api_host_comes_from_settings():
    get, calls = fake_get({})
    vendor = Vendor(2, "Acme", "UEI000000001", "")
    found = sam.find_entity(get, vendor, host="api-alpha.sam.gov")
    sam.find_exclusions(get, vendor, found, host="api-alpha.sam.gov")
    assert [url for url, _ in calls] == [
        "https://api-alpha.sam.gov/entity-information/v4/entities",
        "https://api-alpha.sam.gov/entity-information/v4/exclusions",
    ]


def test_REQ_020_live_getter_fetches_only_https_sam_gov():
    """The PDF link comes from the API response: a file: or internal URL there is never opened."""
    get = sam.live_getter("SECRET-KEY")
    with mock.patch.object(sam.OPENER, "open") as opened:
        for url in (
            "file:///etc/passwd",
            "http://api.sam.gov/x.pdf",
            "https://10.0.0.5/x.pdf",
            "https://evil.example/x",
        ):
            status, body = get(url, {})
            assert status == 0 and b"refused" in body
    opened.assert_not_called()
