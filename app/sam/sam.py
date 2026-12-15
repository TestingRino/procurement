"""SAM.gov Entity Management and Exclusions API v4 lookups.

Every call goes through a getter, ``(url, params) -> (status, body)``, so the
demo and the tests swap the network for local data without touching this code.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_HOST = "api.sam.gov"
ENTITY_PATH = "/entity-information/v4/entities"
EXCLUSION_PATH = "/entity-information/v4/exclusions"
ENTITY_URL = f"https://{DEFAULT_HOST}{ENTITY_PATH}"
EXCLUSION_URL = f"https://{DEFAULT_HOST}{EXCLUSION_PATH}"
SECTIONS = "entityRegistration,repsAndCerts"

Getter = Callable[[str, dict[str, str]], tuple[int, bytes]]


@dataclass
class Vendor:
    """One row of the vendor list."""

    row: int
    name: str
    uei: str
    cage: str


@dataclass
class Lookup:
    """One API call: what was asked, and what came back."""

    params: dict[str, str]
    status: int
    data: dict | None
    error: str | None = None


def is_sam(url: str) -> bool:
    """True for https URLs on sam.gov or a subdomain: the only places the key may go."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and (host == "sam.gov" or host.endswith(".sam.gov"))


class KeyGuard(HTTPRedirectHandler):
    """Follow redirects, but drop the API key when one leaves sam.gov."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not is_sam(newurl):
            new.remove_header("X-api-key")
        return new


OPENER = build_opener(KeyGuard)


def live_getter(api_key: str, timeout: float = 30) -> Getter:
    """Return a getter that sends the key as a header, not in the URL, and only to sam.gov.

    It fetches nothing but https URLs on sam.gov: the reps-and-certs PDF link comes from the API
    response, so a ``file:`` or internal address there must not be opened (dashboard change; the
    standalone vendor-check tool fetches any URL it is given)."""

    def get(url: str, params: dict[str, str]) -> tuple[int, bytes]:
        full = f"{url}?{urlencode(params)}" if params else url
        if not is_sam(full):
            return 0, b"refused: only https URLs on sam.gov are fetched"
        request = Request(full, headers={"X-Api-Key": api_key})  # noqa: S310 (https sam.gov only, checked above)
        try:
            with OPENER.open(request, timeout=timeout) as response:
                return response.status, response.read()
        except HTTPError as err:
            return err.code, err.read()
        except URLError as err:
            return 0, str(err.reason).encode()

    return get


def _call(get: Getter, url: str, params: dict[str, str]) -> Lookup:
    status, body = get(url, params)
    if status != 200:
        detail = body.decode(errors="replace")[:200]
        return Lookup(params, status, None, f"HTTP {status}: {detail}")
    try:
        return Lookup(params, status, json.loads(body))
    except ValueError:
        return Lookup(params, status, None, "response was not JSON")


def find_entity(get: Getter, vendor: Vendor, host: str = DEFAULT_HOST) -> Lookup:
    """Look up the entity by UEI, else CAGE, else legal business name."""
    if vendor.uei:
        query = {"ueiSAM": vendor.uei}
    elif vendor.cage:
        query = {"cageCode": vendor.cage}
    else:
        query = {"legalBusinessName": vendor.name}
    return _call(get, f"https://{host}{ENTITY_PATH}", query | {"includeSections": SECTIONS})


def entities(found: Lookup) -> list[dict]:
    """The entity records in a lookup, or none."""
    return (found.data or {}).get("entityData") or []


def _registered_uei(found: Lookup) -> str:
    records = entities(found)
    registration = records[0].get("entityRegistration") if len(records) == 1 else None
    return (registration.get("ueiSAM") or "") if isinstance(registration, dict) else ""


def find_exclusions(get: Getter, vendor: Vendor, found: Lookup, host: str = DEFAULT_HOST) -> Lookup:
    """Look up active exclusions by UEI (listed or from the entity record), else CAGE, else name."""
    url = f"https://{host}{EXCLUSION_PATH}"
    uei = vendor.uei or _registered_uei(found)
    if uei:
        return _call(get, url, {"ueiSAM": uei})
    if vendor.cage:
        return _call(get, url, {"cageCode": vendor.cage})
    return _call(get, url, {"exclusionName": vendor.name})


def reps_pdf_link(record: dict) -> str | None:
    """The reps and certs PDF link, preferring the combined FAR and DFARS one."""
    links = (record.get("repsAndCerts") or {}).get("pdfLinks") or {}
    return links.get("farAndDfarsPDF") or links.get("farPDF")
