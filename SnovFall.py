#!/usr/bin/env python3
"""
SnovFall - pull a company domain's emails from the Snov.io Domain Search API,
showing the credit cost and asking before spending. Validated mode returns
verified prospect emails; all-emails mode returns every address on the domain.
Optional Hunter.io and ZoomInfo sources can be turned on as well.

Requires: requests (pip install requests).
Credentials (env recommended): SNOV_CLIENT_ID, SNOV_CLIENT_SECRET, or
--client-id / --client-secret.

Author: Fulcanelli Rosetta
License: GNU Affero General Public License v3.0 (AGPL-3.0). See LICENSE.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
import time
from typing import Optional

try:
    import requests
except ImportError:
    sys.exit("This tool requires the 'requests' package. Install it with:\n"
             "    pip install requests")


API_BASE = "https://api.snov.io"
AUTH_URL = f"{API_BASE}/v1/oauth/access_token"

# Domain Search API v2 endpoints
DS_START = f"{API_BASE}/v2/domain-search/start"
DS_RESULT = f"{API_BASE}/v2/domain-search/result/"
DOMAIN_EMAILS_START = f"{API_BASE}/v2/domain-search/domain-emails/start"
DOMAIN_EMAILS_RESULT = f"{API_BASE}/v2/domain-search/domain-emails/result/"
PROSPECTS_START = f"{API_BASE}/v2/domain-search/prospects/start"
PROSPECTS_RESULT = f"{API_BASE}/v2/domain-search/prospects/result/"
PROSPECT_EMAIL_RESULT = f"{API_BASE}/v2/domain-search/prospects/search-emails/result/"

# Enrichment endpoints: 1 credit per person found
LI_PROFILES_START = f"{API_BASE}/v2/li-profiles-by-urls/start"
LI_PROFILES_RESULT = f"{API_BASE}/v2/li-profiles-by-urls/result"
PROFILE_BY_EMAIL = f"{API_BASE}/v1/get-profile-by-email"

# Free endpoint: returns the number of emails Snov.io has for a domain (0 credits).
EMAIL_COUNT_URL = f"{API_BASE}/v1/get-domain-emails-count"

POLL_INTERVAL = 2.0     # seconds between polls
POLL_TIMEOUT = 60.0     # give up on a single task after this many seconds
REQUEST_INTERVAL = 1.05 # Snov.io allows 60 requests per minute
REQUEST_TIMEOUT = 30.0  # seconds before a single HTTP request is abandoned
MAX_RATE_RETRIES = 3    # times to wait and retry after a 429 response
MAX_FAILURES_IN_A_ROW = 3   # stop a run after this many
MAX_TITLES = 10         # Snov.io's limit on positions per request
EMAILS_PER_PAGE = 50
PROSPECTS_PER_PAGE = 20
PROFILES_PER_REQUEST = 10


class SnovError(Exception):
    pass


class OutOfCreditsError(SnovError):
    pass


class FailureCount:
    """Warns about failed lookups and stops the run if they keep failing."""

    def __init__(self):
        self.total = 0
        self._in_a_row = 0

    def succeeded(self) -> None:
        self._in_a_row = 0

    def failed(self, what: str, error: SnovError, people: int = 1) -> None:
        if isinstance(error, OutOfCreditsError):
            raise error
        self.total += people
        self._in_a_row += 1
        print(f"Warning: {what} failed: {error}", file=sys.stderr)
        if self._in_a_row >= MAX_FAILURES_IN_A_ROW:
            raise SnovError(f"Stopped after {self._in_a_row} failed "
                            "lookups in a row.") from error


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
_next_request_at = 0.0


def _request(method: str, url: str, **kwargs):
    """Send one rate-limited request; retry only on 429 (a refusal, so it
    cannot double-charge)."""
    global _next_request_at
    for attempt in range(MAX_RATE_RETRIES + 1):
        time.sleep(max(0.0, _next_request_at - time.monotonic()))
        _next_request_at = time.monotonic() + REQUEST_INTERVAL
        try:
            resp = requests.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
        except requests.RequestException as e:
            # type only; the full text can leak the URL
            raise SnovError(f"Network error ({type(e).__name__})") from e
        if resp.status_code != 429 or attempt == MAX_RATE_RETRIES:
            return resp
        retry_after = resp.headers.get("Retry-After", "")
        wait = min(int(retry_after), 120) if retry_after.isdigit() else 60
        print(f"Rate limited by Snov.io. Waiting {wait} seconds...", file=sys.stderr)
        time.sleep(wait)


# ----------------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------------
class AccessToken:
    """API access token; renews before it expires."""

    def __init__(self, client_id: str, client_secret: str):
        self._credentials = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
        self._value = ""
        self._renew_at = 0.0

    def get(self) -> str:
        if time.monotonic() < self._renew_at:
            return self._value
        resp = _request("POST", AUTH_URL, data=self._credentials)
        if resp.status_code != 200:
            raise SnovError(f"Authentication failed ({resp.status_code}): {resp.text}")
        body = resp.json()
        if not body.get("access_token"):
            raise SnovError("No access_token in auth response.")
        self._value = body["access_token"]
        self._renew_at = time.monotonic() + int(body.get("expires_in") or 3600) - 120
        return self._value


def _auth_headers(token: AccessToken) -> dict:
    return {"Authorization": f"Bearer {token.get()}"}


# ----------------------------------------------------------------------------
# Generic polling helper for start/result endpoints
# ----------------------------------------------------------------------------
IN_PROGRESS_STATUSES = ("in_progress", "pending", "processing")


def _debug(label: str, url: str, body) -> None:
    """Print raw responses to stderr when SNOV_DEBUG is set (never the token)."""
    if os.environ.get("SNOV_DEBUG"):
        print(f"[debug {label}] {url}\n  {body}", file=sys.stderr)


def _is_finished(data: dict) -> bool:
    """True when a result response is final."""
    status = str(data.get("status") or "").replace(" ", "_")
    if status in IN_PROGRESS_STATUSES:
        return False
    if status:
        return True
    return "data" in data or _extract_next_url(data) is not None


def _poll_result(result_url: str, token: AccessToken) -> dict:
    """Poll a GET result endpoint until it is finished (or timeout)."""
    deadline = time.time() + POLL_TIMEOUT
    while True:
        resp = _request("GET", result_url, headers=_auth_headers(token))
        if resp.status_code != 200:
            raise SnovError(f"Result request failed ({resp.status_code}): {resp.text}")
        data = resp.json()
        _debug("poll", result_url, data)
        if data.get("status") == "not_enough_credits":
            raise OutOfCreditsError("Not enough Snov.io credits to continue.")
        if _is_finished(data):
            return data
        if time.time() > deadline:
            raise SnovError(f"Timed out waiting for result at {result_url}")
        time.sleep(POLL_INTERVAL)


def _extract_next_url(body: dict) -> Optional[str]:
    """Find the next-page URL across Snov.io's response shapes."""
    top = body.get("next")
    if isinstance(top, str) and top:
        return top
    links = body.get("links")
    if isinstance(links, dict):
        nxt = links.get("next")
        if isinstance(nxt, str) and nxt:
            return nxt
    elif isinstance(links, list):
        for entry in links:
            if isinstance(entry, dict):
                if entry.get("rel") == "next" and entry.get("href"):
                    return entry["href"]
                if isinstance(entry.get("next"), str) and entry["next"]:
                    return entry["next"]
    return None


def _extract_result_url(body: dict) -> Optional[str]:
    """Find the result URL across Snov.io's response shapes."""
    top = body.get("result")
    if isinstance(top, str) and top:
        return top
    links = body.get("links")
    if isinstance(links, dict):
        res = links.get("result")
        if isinstance(res, str) and res:
            return res
    elif isinstance(links, list):
        for entry in links:
            if isinstance(entry, dict):
                if entry.get("rel") == "result" and entry.get("href"):
                    return entry["href"]
                if isinstance(entry.get("result"), str) and entry["result"]:
                    return entry["result"]
    return None


def _start_and_result(start_url: str, params: Optional[dict], token: AccessToken,
                      result_base: Optional[str] = None) -> dict:
    """POST a start endpoint, then poll its result link (result_base when the
    endpoint returns only a task_hash)."""
    resp = _request("POST", start_url, headers=_auth_headers(token), data=params)
    if resp.status_code not in (200, 201, 202):
        raise SnovError(f"Start request failed ({resp.status_code}): {resp.text}")
    body = resp.json()
    _debug("start", start_url, body)
    result_url = _extract_result_url(body)
    if not result_url and result_base:
        data = body.get("data")
        task_hash = data.get("task_hash") if isinstance(data, dict) else None
        if task_hash:
            result_url = f"{result_base}?task_hash={task_hash}"
    if not result_url:
        raise SnovError(f"No result URL returned: {body}")
    return _poll_result(result_url, token)


# ----------------------------------------------------------------------------
# Step 1: company info (needed for the cost estimate)
# ----------------------------------------------------------------------------
def get_free_email_count(domain: str, token: AccessToken) -> Optional[int]:
    """Free domain-email count (0 credits); None for webmail or failure."""
    resp = _request("POST", EMAIL_COUNT_URL, data={"access_token": token.get(), "domain": domain})
    if resp.status_code != 200:
        return None
    body = resp.json()
    if not body.get("success"):
        return None
    if body.get("webmail"):
        return None
    return body.get("result", 0)


def get_company_info(domain: str, token: AccessToken) -> dict:
    """Domain-search result dict (1 credit if results are found)."""
    data = _start_and_result(DS_START, {"domain": domain}, token)
    return data


def summarize_counts(company_data: dict) -> dict:
    meta = company_data.get("meta") or {}
    data = company_data.get("data")
    name = data.get("company_name") if isinstance(data, dict) else None
    return {
        "prospects_count": meta.get("prospects_count") or 0,
        "emails_count": meta.get("emails_count") or 0,
        "generic_contacts_count": meta.get("generic_contacts_count") or 0,
        "company_name": name or domain_of(company_data),
    }


COMPANY_FIELDS = [
    ("industry", "Industry"),
    ("size", "Employees"),
    ("founded", "Founded"),
    ("city", "HQ city"),
    ("hq_phone", "HQ phone"),
    ("website", "Website"),
]


def company_details(company_data: dict) -> dict:
    """Company facts from the lookup. Empty when Snov.io has none."""
    data = company_data.get("data")
    return data if isinstance(data, dict) else {}


def print_company_details(details: dict) -> None:
    for key, label in COMPANY_FIELDS:
        if details.get(key):
            print(f"  {label + ':':<32}{details[key]}")
    related = details.get("related_domains") or []
    if related:
        print("  Related domains (same name, other TLDs; ownership not confirmed):")
        for name in related:
            print(f"    {name}")


def domain_of(company_data: dict) -> str:
    return (company_data.get("meta") or {}).get("domain", "")


# ----------------------------------------------------------------------------
# Cost estimation
# ----------------------------------------------------------------------------
def estimate_all_emails_cost(emails_count: int) -> int:
    """1 credit per page of up to 50 domain emails."""
    if emails_count <= 0:
        return 0
    return math.ceil(emails_count / EMAILS_PER_PAGE)


def estimate_validated_cost(prospects_count: int) -> int:
    """Upper bound: 1 list-page credit per 20 prospects + 1 credit per prospect."""
    if prospects_count <= 0:
        return 0
    list_cost = math.ceil(prospects_count / PROSPECTS_PER_PAGE)
    email_cost = prospects_count  # upper bound
    return list_cost + email_cost


def fmt_dollars(credits: int, credit_price: Optional[float]) -> str:
    if credit_price is None:
        return ""
    return f"  (~${credits * credit_price:,.2f} at ${credit_price:.4f}/credit)"


# ----------------------------------------------------------------------------
# Step 2a: retrieve ALL domain emails (unverified)
# ----------------------------------------------------------------------------
def fetch_all_domain_emails(domain: str, token: AccessToken, save_row,
                            max_pages: Optional[int] = None) -> None:
    """Pass every email to save_row as soon as its page arrives."""
    data = _start_and_result(DOMAIN_EMAILS_START, {"domain": domain}, token)
    pages = 1
    while True:
        for item in data.get("data") or []:
            # Domain emails only carry an 'email' field; they are unverified.
            save_row({"email": item.get("email", "") if isinstance(item, dict)
                      else str(item)})
        # 'next' is a full start URL that must be POSTed, like the first page.
        next_start_url = _extract_next_url(data)
        if not next_start_url or (max_pages and pages >= max_pages):
            return
        data = _start_and_result(next_start_url, None, token)
        pages += 1


# ----------------------------------------------------------------------------
# Step 2b: retrieve VALIDATED prospect emails
# ----------------------------------------------------------------------------
def full_name(person: dict) -> str:
    return f"{person.get('first_name') or ''} {person.get('last_name') or ''}".strip()


def fetch_validated_emails(domain: str, token: AccessToken, save_row,
                           max_prospects: Optional[int] = None,
                           titles: Optional[list] = None) -> int:
    """Walk prospect pages, resolve each prospect's verified email, and pass
    each one to save_row as soon as it arrives. Returns the number of
    prospects whose lookup failed."""
    page = 1
    attempted = 0
    failures = FailureCount()
    while True:
        params = {"domain": domain, "page": page}
        if titles:
            params["positions[]"] = titles
        page_data = _start_and_result(PROSPECTS_START, params, token)
        prospects = page_data.get("data") or []
        if not prospects:
            return failures.total

        for p in prospects:
            emails_start = p.get("search_emails_start")
            if not emails_start:
                continue
            # Failed lookups count toward the cap: they may have been charged.
            attempted += 1
            try:
                edata = _start_and_result(emails_start, None, token)
                failures.succeeded()
            except SnovError as e:
                failures.failed(f"email lookup for {full_name(p)}", e)
                edata = {}
            found = edata.get("data")
            email_list = (found.get("emails") or []) if isinstance(found, dict) else []
            for em in email_list:
                # Per Snov.io docs, the field is 'smtp_status' with values
                # 'valid' (green) or 'unknown' (yellow). Both count as verified.
                smtp_status = (em.get("smtp_status") or "").lower()
                if smtp_status in ("valid", "unknown"):
                    save_row({
                        "first_name": p.get("first_name", ""),
                        "last_name": p.get("last_name", ""),
                        "position": p.get("position", ""),
                        "email": em.get("email", ""),
                        "smtp_status": em.get("smtp_status", ""),
                        "source_page": p.get("source_page", ""),
                    })
            if max_prospects and attempted >= max_prospects:
                return failures.total

        total = (page_data.get("meta") or {}).get("total_count") or 0
        if page * PROSPECTS_PER_PAGE >= total:
            return failures.total
        page += 1


# ----------------------------------------------------------------------------
# Step 3: optional enrichment of the people found in step 2b
# ----------------------------------------------------------------------------
PROFILE_COLUMNS = ["first_name", "last_name", "email", "linkedin_url", "location",
                   "country", "industry", "skills", "current_roles"]
JOB_COLUMNS = ["first_name", "last_name", "email", "status", "company", "position",
               "start_date", "end_date", "company_site", "company_industry",
               "company_size", "location", "last_updated"]


def linkedin_key(url: str) -> Optional[str]:
    """The profile name in a LinkedIn member URL, or None for any other URL."""
    match = re.match(r"https?://(?:[\w-]+\.)?linkedin\.com/in/([^/?#]+)", url or "", re.I)
    return match.group(1).lower() if match else None


def unique_people(rows: list) -> list:
    """One entry per person, so nobody with several emails is paid for twice.
    A 'valid' email is preferred over an 'unknown' one."""
    people = {}
    for row in rows:
        key = linkedin_key(row["source_page"]) or row["email"].lower()
        if key not in people or (row["smtp_status"] == "valid"
                                 and people[key]["smtp_status"] != "valid"):
            people[key] = row
    return list(people.values())


def fetch_linkedin_profiles(people: list, token: AccessToken, save_row) -> int:
    """Skills, location and current roles from Snov.io's LinkedIn data.
    Returns the number of people whose lookup failed."""
    failures = FailureCount()
    for i in range(0, len(people), PROFILES_PER_REQUEST):
        batch = {linkedin_key(p["source_page"]): p
                 for p in people[i:i + PROFILES_PER_REQUEST]}
        urls = [p["source_page"] for p in batch.values()]
        try:
            data = _start_and_result(LI_PROFILES_START, {"urls[]": urls}, token,
                                     LI_PROFILES_RESULT)
            failures.succeeded()
        except SnovError as e:
            failures.failed(f"profile lookup for {len(batch)} people", e, len(batch))
            continue
        for item in data.get("data") or []:
            profile = item.get("result")
            if not profile:
                continue      # not found, not charged
            person = batch.get(linkedin_key(item.get("url")), {})
            roles = []
            for job in profile.get("positions") or []:
                role = " at ".join(x for x in (job.get("title"), job.get("name")) if x)
                if role:
                    roles.append(role)
            save_row({
                "first_name": person.get("first_name") or profile.get("first_name"),
                "last_name": person.get("last_name") or profile.get("last_name"),
                "email": person.get("email"),
                "linkedin_url": item.get("url"),
                "location": profile.get("location"),
                "country": profile.get("country"),
                "industry": profile.get("industry"),
                "skills": "; ".join(profile.get("skills") or []),
                "current_roles": "; ".join(roles),
            })
    return failures.total


def fetch_job_history(people: list, token: AccessToken, save_row) -> int:
    """Current and previous jobs, one row per job, looked up by email.
    Returns the number of people whose lookup failed."""
    failures = FailureCount()
    for person in people:
        try:
            resp = _request("POST", PROFILE_BY_EMAIL, data={
                "access_token": token.get(), "email": person["email"]})
            if resp.status_code not in (200, 404):
                raise SnovError(f"Request failed ({resp.status_code}): {resp.text}")
            failures.succeeded()
        except SnovError as e:
            failures.failed(f"job history lookup for {full_name(person)}", e)
            continue
        if resp.status_code == 404:
            continue          # not found, not charged
        body = resp.json()
        _debug("job history", PROFILE_BY_EMAIL, body)
        if not body.get("success"):
            continue
        for status, key in (("current", "currentJobs"), ("previous", "previousJobs")):
            for job in body.get(key) or []:
                save_row({
                    "first_name": person["first_name"],
                    "last_name": person["last_name"],
                    "email": person["email"],
                    "status": status,
                    "company": job.get("companyName"),
                    "position": job.get("position"),
                    "start_date": job.get("startDate"),
                    "end_date": job.get("endDate"),
                    "company_site": job.get("site"),
                    "company_industry": job.get("industry"),
                    "company_size": job.get("size"),
                    "location": job.get("locality") or job.get("city"),
                    "last_updated": body.get("lastUpdateDate"),
                })
    return failures.total


# ----------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------
class CsvOutput:
    """Write each row to disk as it arrives, so paid results survive an error."""

    def __init__(self, path: str, fieldnames: list):
        self.path = path
        self.count = 0
        self._file = open(path, "w", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._file, fieldnames=fieldnames)
        self._writer.writeheader()
        self._file.flush()

    def save_row(self, row: dict) -> None:
        # leading quote stops a spreadsheet running a value as a formula
        self._writer.writerow({
            k: "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v
            for k, v in row.items()})
        self._file.flush()
        self.count += 1

    def close(self) -> None:
        self._file.close()


def unused_path(path: str) -> str:
    """Add a number if the file exists, so a rerun does not overwrite it."""
    root, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path = f"{root}_{n}{ext}"
        n += 1
    return path


def confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        print(prompt + " [auto-yes]")
        return True
    ans = input(prompt + " [y/N]: ").strip().lower()
    return ans in ("y", "yes")


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


# ----------------------------------------------------------------------------
# Optional extra sources (Hunter.io, ZoomInfo), off by default; Snov.io stays
# primary. Each writes its own CSV and a failure in one is non-fatal.
# ----------------------------------------------------------------------------
HUNTER_DOMAIN_SEARCH = "https://api.hunter.io/v2/domain-search"
HUNTER_COLUMNS = ["first_name", "last_name", "position", "email", "type",
                  "confidence", "verification", "department", "seniority"]

# ZoomInfo "GTM" API (docs.gtm.ai), OAuth client-credentials. Enterprise, no free
# tier; Search is free, Enrich costs 1 credit/record. UNTESTED here by design.
ZOOMINFO_TOKEN_URL = "https://api.zoominfo.com/gtm/oauth/v1/token"
ZOOMINFO_SEARCH_URL = "https://api.zoominfo.com/gtm/data/v1/contacts/search"
ZOOMINFO_ENRICH_URL = "https://api.zoominfo.com/gtm/data/v1/contacts/enrich"
ZOOMINFO_COLUMNS = ["first_name", "last_name", "position", "email", "company",
                    "source"]


def fetch_hunter_emails(domain, api_key, save_row, max_pages=None):
    """Hunter.io Domain Search: page the domain's emails to save_row, returning
    the reported email pattern or ''. Free keys return only a small window."""
    limit, offset, pages, pattern = 100, 0, 0, ""
    while True:
        resp = requests.get(HUNTER_DOMAIN_SEARCH, timeout=30, params={
            "domain": domain, "api_key": api_key, "limit": limit, "offset": offset})
        if resp.status_code == 401:
            raise RuntimeError("Hunter.io: unauthorized (check HUNTER_API_KEY).")
        if resp.status_code == 429:
            raise RuntimeError("Hunter.io: rate or usage limit reached (429).")
        if resp.status_code == 400 and offset == 0 and limit > 10:
            limit = 10              # free plan caps limit+offset at 10
            continue
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or {}
        pattern = pattern or (data.get("pattern") or "")
        emails = data.get("emails") or []
        for e in emails:
            conf = e.get("confidence")
            save_row({
                "first_name": e.get("first_name") or "",
                "last_name": e.get("last_name") or "",
                "position": e.get("position") or "",
                "email": e.get("value") or "",
                "type": e.get("type") or "",
                "confidence": "" if conf is None else conf,
                "verification": (e.get("verification") or {}).get("status") or "",
                "department": e.get("department") or "",
                "seniority": e.get("seniority") or "",
            })
        pages += 1
        if len(emails) < limit or (max_pages and pages >= max_pages):
            return pattern
        offset += limit


def _zoominfo_token(client_id, client_secret):
    """ZoomInfo OAuth client-credentials -> Bearer access token."""
    resp = requests.post(ZOOMINFO_TOKEN_URL, timeout=30,
                         auth=(client_id, client_secret),
                         headers={"Accept": "application/json",
                                  "Content-Type": "application/x-www-form-urlencoded"},
                         data={"grant_type": "client_credentials"})
    resp.raise_for_status()
    token = (resp.json() or {}).get("access_token")
    if not token:
        raise RuntimeError("ZoomInfo: no access_token in token response.")
    return token


def _zi_attrs(item):
    """Return the dict holding a ZoomInfo result's fields (flat or nested)."""
    if isinstance(item, dict):
        inner = item.get("attributes")
        return inner if isinstance(inner, dict) else item
    return {}


def fetch_zoominfo_emails(domain, args, save_row, max_records=None):
    """ZoomInfo contacts for a domain (optional, ENTERPRISE, UNTESTED). Two-step
    Search (free) -> Enrich (1 credit/record) via OAuth client-credentials; no
    free tier. Wired to the documented shape but not live-tested; confirm against
    your own account before relying on it."""
    cid = getattr(args, "zoominfo_client_id", None)
    secret = getattr(args, "zoominfo_client_secret", None)
    if not (cid and secret):
        raise RuntimeError("ZoomInfo: set ZOOMINFO_CLIENT_ID + ZOOMINFO_CLIENT_SECRET "
                           "(or --zoominfo-client-id / --zoominfo-client-secret).")
    token = _zoominfo_token(cid, secret)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
               "Content-Type": "application/json"}
    website = domain if domain.startswith("http") else f"http://www.{domain}"

    # Step 1: Search (free) -> person ids + whether an email exists.
    sresp = requests.post(ZOOMINFO_SEARCH_URL, timeout=30, headers=headers,
                          json={"companyWebsite": website})
    if sresp.status_code == 403:
        raise RuntimeError("ZoomInfo: not provisioned for contact search (403).")
    sresp.raise_for_status()
    people = (sresp.json() or {}).get("data") or []
    ids = []
    for person in people:
        attrs = _zi_attrs(person)
        pid = attrs.get("id") or (person.get("id") if isinstance(person, dict) else None)
        if pid and attrs.get("hasEmail", True):
            ids.append(str(pid))
        if max_records and len(ids) >= max_records:
            break
    if not ids:
        return

    # Step 2: Enrich (1 credit each) -> plaintext email. Batched up to 25.
    for i in range(0, len(ids), 25):
        batch = ids[i:i + 25]
        eresp = requests.post(ZOOMINFO_ENRICH_URL, timeout=30, headers=headers, json={
            "data": {"type": "ContactEnrich", "attributes": {
                "matchPersonInput": [{"personId": pid} for pid in batch],
                "outputFields": ["firstName", "lastName", "jobTitle", "email",
                                 "companyName"]}}})
        if eresp.status_code == 403:
            raise RuntimeError("ZoomInfo: not provisioned for contact enrich (403).")
        eresp.raise_for_status()
        for r in (eresp.json() or {}).get("data") or []:
            a = _zi_attrs(r)
            email = a.get("email") or ""
            if not email:
                continue
            save_row({
                "first_name": a.get("firstName") or "",
                "last_name": a.get("lastName") or "",
                "position": a.get("jobTitle") or "",
                "email": email,
                "company": a.get("companyName") or "",
                "source": "zoominfo",
            })


def run_optional_sources(args, domain):
    """Run any optional sources the user enabled (Hunter.io, ZoomInfo), each to
    its own CSV and non-fatal on error. Returns True if any was requested."""
    requested = False

    if getattr(args, "hunter", False):
        requested = True
        if not args.hunter_key:
            print("[hunter] skipped: no key (set HUNTER_API_KEY or --hunter-key).")
        elif not confirm("[hunter] Pull domain emails from Hunter.io? "
                         "(uses your Hunter.io credits)", args.yes):
            print("[hunter] skipped by choice.")
        else:
            out = None
            try:
                out = CsvOutput(unused_path(f"{domain}_hunter_emails.csv"),
                                HUNTER_COLUMNS)
                print("[hunter] fetching domain emails (optional source)...")
                pattern = fetch_hunter_emails(domain, args.hunter_key, out.save_row,
                                              args.hunter_max_pages)
                if pattern:
                    print(f"[hunter] reported email pattern: {pattern}")
                print(f"[hunter] {out.count} rows -> {out.path}")
            except Exception as e:  # optional source: never fatal to the run
                print(f"[hunter] error (skipped): {e}")
            finally:
                if out:
                    out.close()

    if getattr(args, "zoominfo", False):
        requested = True
        if not (args.zoominfo_client_id and args.zoominfo_client_secret):
            print("[zoominfo] skipped: no credentials (set ZOOMINFO_CLIENT_ID + "
                  "ZOOMINFO_CLIENT_SECRET or --zoominfo-client-id/-secret).")
        elif not confirm("[zoominfo] Search + enrich contacts via ZoomInfo? "
                         "(enrich spends ZoomInfo credits; UNTESTED integration)",
                         args.yes):
            print("[zoominfo] skipped by choice.")
        else:
            out = None
            try:
                out = CsvOutput(unused_path(f"{domain}_zoominfo_emails.csv"),
                                ZOOMINFO_COLUMNS)
                print("[zoominfo] fetching contacts (optional, enterprise source)...")
                fetch_zoominfo_emails(domain, args, out.save_row,
                                      args.zoominfo_max_records)
                print(f"[zoominfo] {out.count} rows -> {out.path}")
            except Exception as e:  # optional source: never fatal to the run
                print(f"[zoominfo] error (skipped): {e}")
            finally:
                if out:
                    out.close()

    return requested


def main():
    parser = argparse.ArgumentParser(
        description="Pull emails for a client domain from Snov.io, with a "
                    "credit-cost estimate shown before anything is charged.")
    parser.add_argument("domain", help="Client domain, e.g. example.com")
    parser.add_argument("--client-id", default=os.environ.get("SNOV_CLIENT_ID"))
    parser.add_argument("--client-secret", default=os.environ.get("SNOV_CLIENT_SECRET"))
    parser.add_argument("--mode", choices=["validated", "all", "ask"], default="ask",
                        help="'validated' = verified prospect emails only; "
                             "'all' = every domain email (unverified); "
                             "'ask' = show costs and prompt (default).")
    parser.add_argument("--credit-price", type=float, default=None,
                        help="Optional $ per credit for a dollar estimate "
                             "(e.g. 0.039 for the Starter plan).")
    parser.add_argument("--out", default=None, help="Output CSV path.")
    parser.add_argument("--yes", action="store_true",
                        help="Skip confirmation prompts (use with care - spends credits).")
    parser.add_argument("--max-prospects", type=positive_int, default=None,
                        help="Cap prospects resolved in validated mode (limits credit spend).")
    parser.add_argument("--title", action="append", metavar="TITLE",
                        help="Validated mode: only prospects with this job title. "
                             f"Repeat for more, up to {MAX_TITLES}.")
    parser.add_argument("--profiles", action="store_true",
                        help="Validated mode: also look up location, skills and "
                             "current roles from LinkedIn data held by Snov.io "
                             "(1 credit per profile found; asks first).")
    parser.add_argument("--job-history", action="store_true",
                        help="Validated mode: also look up current and previous "
                             "jobs (1 credit per person found; asks first).")
    parser.add_argument("--max-pages", type=positive_int, default=None,
                        help="Cap pages fetched in all-emails mode (limits credit spend).")
    parser.add_argument("--free-estimate", action="store_true",
                        help="Use the FREE email-count endpoint to estimate the "
                             "'all emails' cost without spending the 1-credit "
                             "domain lookup, then exit. (Prospect count for the "
                             "validated estimate is unavailable in this mode.)")
    # --- Optional, non-priority extra sources (OFF by default) ---
    parser.add_argument("--hunter", action="store_true",
                        help="OPTIONAL source: also pull domain emails from Hunter.io "
                             "(needs HUNTER_API_KEY or --hunter-key). Snov.io stays primary.")
    parser.add_argument("--hunter-key", default=os.environ.get("HUNTER_API_KEY"),
                        help="Hunter.io API key (else HUNTER_API_KEY env).")
    parser.add_argument("--hunter-max-pages", type=positive_int, default=None,
                        help="Cap Hunter.io pages fetched (optional source).")
    parser.add_argument("--zoominfo", action="store_true",
                        help="OPTIONAL source: ZoomInfo contacts (enterprise API, no "
                             "free tier, UNTESTED). Needs ZoomInfo API credentials.")
    parser.add_argument("--zoominfo-client-id",
                        default=os.environ.get("ZOOMINFO_CLIENT_ID"),
                        help="ZoomInfo OAuth client id (else ZOOMINFO_CLIENT_ID env).")
    parser.add_argument("--zoominfo-client-secret",
                        default=os.environ.get("ZOOMINFO_CLIENT_SECRET"),
                        help="ZoomInfo OAuth client secret (else ZOOMINFO_CLIENT_SECRET env).")
    parser.add_argument("--zoominfo-max-records", type=positive_int, default=None,
                        help="Cap ZoomInfo records enriched (limits credit spend).")
    args = parser.parse_args()

    if "/" in args.domain or ":" in args.domain:
        parser.error("DOMAIN must be a bare domain such as example.com, not a URL")
    if args.title and args.mode == "all":
        parser.error("--title only works with validated emails, not --mode all")
    if (args.profiles or args.job_history) and args.mode == "all":
        parser.error("--profiles and --job-history only work with validated "
                     "emails, not --mode all")
    if args.title and len(args.title) > MAX_TITLES:
        parser.error(f"Snov.io accepts at most {MAX_TITLES} --title values")

    # Optional, non-priority extra sources (Hunter.io, ZoomInfo) run first and
    # independently; they need no Snov.io credentials. Snov.io stays primary below.
    ran_optional = run_optional_sources(args, args.domain)

    if not args.client_id or not args.client_secret:
        if ran_optional:
            return
        sys.exit("Missing credentials. Set SNOV_CLIENT_ID and SNOV_CLIENT_SECRET, "
                 "or pass --client-id / --client-secret.")

    outputs = []
    try:
        print("Authenticating with Snov.io...")
        token = AccessToken(args.client_id, args.client_secret)
        token.get()

        if args.free_estimate:
            print(f"Checking free email count for '{args.domain}' (0 credits)...")
            count = get_free_email_count(args.domain, token)
            if count is None:
                print("No free count available (domain may be webmail or not in "
                      "Snov.io's database). Run without --free-estimate for a full lookup.")
                return
            all_cost = estimate_all_emails_cost(count)
            print("\n" + "=" * 60)
            print(f"Domain: {args.domain}")
            print(f"  Emails in Snov.io database: {count}")
            print(f"  Estimated 'all emails' cost: {all_cost} credits"
                  f"{fmt_dollars(all_cost, args.credit_price)}")
            print("=" * 60)
            print("This was a free estimate; no credits were spent. Run without "
                  "--free-estimate to see the validated-email option and retrieve emails.")
            return

        print(f"Looking up '{args.domain}' (this initial lookup costs 1 credit)...")
        company = get_company_info(args.domain, token)
        counts = summarize_counts(company)

        prospects_n = counts["prospects_count"]
        emails_n = counts["emails_count"]

        all_cost = estimate_all_emails_cost(emails_n)
        validated_cost = estimate_validated_cost(
            min(prospects_n, args.max_prospects or prospects_n))
        if args.max_pages:
            all_cost = min(all_cost, args.max_pages)

        print("\n" + "=" * 60)
        print(f"Company:  {counts['company_name']}  ({args.domain})")
        print(f"  Prospect profiles found:        {prospects_n}")
        print(f"  Total domain emails found:      {emails_n}")
        details = company_details(company)
        print_company_details(details)
        print("=" * 60)
        print("\nEstimated credit cost for each option:\n")
        print(f"  [1] VALIDATED emails only (verified prospect emails)")
        print(f"        up to {validated_cost} credits"
              f"{fmt_dollars(validated_cost, args.credit_price)}")
        print(f"        (upper bound - you're only charged for prospects with a")
        print(f"         green/yellow email; no charge when none is found)")
        if args.title:
            print(f"        (only titles matching: {', '.join(args.title)}; the")
            print(f"         estimate is for all titles, so expect to pay less)")
        for wanted, flag in ((args.profiles, "--profiles"),
                             (args.job_history, "--job-history")):
            if wanted:
                extra = min(prospects_n, args.max_prospects or prospects_n)
                print(f"        plus up to {extra} credits for {flag}"
                      f"{fmt_dollars(extra, args.credit_price)}")
        print()
        print(f"  [2] ALL domain emails (unverified, everything on the domain)")
        print(f"        {all_cost} credits"
              f"{fmt_dollars(all_cost, args.credit_price)}")
        print(f"        ({emails_n} emails at 1 credit per {EMAILS_PER_PAGE})")
        if args.title:
            print("        (--title does not apply to this option)")
        print()
        print("Note: credit values are Snov.io's billing unit; dollar figures")
        print("(if shown) depend on your plan's per-credit rate.")
        print("=" * 60 + "\n")

        if details:
            company_path = os.path.join(os.path.dirname(args.out or ""),
                                        f"{args.domain}_company.json")
            with open(company_path, "w", encoding="utf-8") as f:
                json.dump(details, f, indent=2, ensure_ascii=False)
            print(f"Company details saved to: {company_path}\n")

        # Decide mode
        mode = args.mode
        if mode == "ask":
            choice = input("Choose an option  -  [1] validated only, "
                           "[2] all emails, [q] quit: ").strip().lower()
            if choice == "1":
                mode = "validated"
            elif choice == "2":
                mode = "all"
            else:
                print("Cancelled. No further credits spent.")
                return

        # No results to fetch: stop before calling the retrieval API.
        if mode == "validated" and prospects_n == 0:
            print("No prospect profiles found for this domain. No credits spent.")
            return
        if mode == "all" and emails_n == 0:
            print("No domain emails found for this domain. No credits spent.")
            return

        if mode == "validated":
            label, cost = "VALIDATED emails", f"Up to {validated_cost}"
            fields = ["first_name", "last_name", "position", "email",
                      "smtp_status", "source_page"]
            default_out = f"{args.domain}_validated_emails.csv"
        else:
            label, cost = "ALL domain emails", f"About {all_cost}"
            fields = ["email"]
            default_out = f"{args.domain}_all_emails.csv"

        out_path = args.out or unused_path(default_out)
        prompt = f"Proceed with {label}? {cost} credits will be spent."
        if os.path.exists(out_path):
            prompt += f" This replaces the existing file {out_path}."
        if not confirm(prompt, args.yes):
            print("Cancelled. No further credits spent.")
            return

        # Opened before the paid step, so a bad path fails before spending.
        output = CsvOutput(out_path, fields)
        outputs.append(output)
        if mode == "all":
            print("Fetching all domain emails...")
            fetch_all_domain_emails(args.domain, token, output.save_row, args.max_pages)
            print(f"\nDone. {output.count} rows written to: {out_path}")
            return

        rows = []

        def save_contact(row):
            output.save_row(row)
            rows.append(row)

        print("Fetching validated prospect emails...")
        failed = fetch_validated_emails(args.domain, token, save_contact,
                                        args.max_prospects, args.title)
        print(f"\nDone. {output.count} rows written to: {out_path}")

        people = unique_people(rows)
        with_linkedin = [p for p in people if linkedin_key(p["source_page"])]
        base = os.path.splitext(args.out)[0] if args.out else args.domain
        for wanted, label, targets, fetch, columns, suffix in (
                (args.profiles, "LinkedIn profiles", with_linkedin,
                 fetch_linkedin_profiles, PROFILE_COLUMNS, "profiles"),
                (args.job_history, "job history", people,
                 fetch_job_history, JOB_COLUMNS, "job_history")):
            if not wanted:
                continue
            if not targets:
                print(f"\nNobody to look up for {label}. No credits spent.")
                continue
            n = len(targets)
            if not confirm(f"\nLook up {label} for {n} people? Up to {n} credits "
                           f"will be spent{fmt_dollars(n, args.credit_price)}.",
                           args.yes):
                print(f"Skipped {label}. No credits spent on it.")
                continue
            extra_output = CsvOutput(unused_path(f"{base}_{suffix}.csv"), columns)
            outputs.append(extra_output)
            print(f"Fetching {label}...")
            failed += fetch(targets, token, extra_output.save_row)
            print(f"Done. {extra_output.count} rows written to: {extra_output.path}")

        if failed:
            sys.exit(f"Incomplete: {failed} lookups failed (see warnings above).")

    except (SnovError, OSError, KeyboardInterrupt) as e:
        if isinstance(e, KeyboardInterrupt):
            message = "\nInterrupted."
        elif isinstance(e, SnovError):
            message = f"\nSnov.io API error: {e}"
        else:
            message = f"\nFile error: {e}"
        for output in outputs:
            message += f"\n{output.count} rows were saved before this, in: {output.path}"
        sys.exit(message)
    finally:
        for output in outputs:
            output.close()


if __name__ == "__main__":
    main()
