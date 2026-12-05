"""Origin resolver: find the company-hosted posting (careers site / ATS) behind an aggregator posting.

LinkedIn / Indeed / Glassdoor & co. are DISCOVERY ONLY: we always apply on the company's own page.

Ladder (stop at first confident hit), see `_resolve_one`:
  1. direct   apply_url points to a known ATS / an employer careers page corroborated by its HOST (company tokens in
              the registrable domain, or same domain as `company_website`) or by the fetched page; trackers /
              aggregators are followed (HEAD then GET, few hops) and the FINAL url is what gets classified
  2. classify the URL / page into a stable ATS id (see `classify_ats`)
  3. probe public ATS JSON endpoints; guessed tenants require employer evidence
  4. company careers-page discovery (embedded ATS links / matching anchors)              -> <= 0.8
  5. web search (Serper, else Firecrawl, else DuckDuckGo HTML) + page validation         -> <= 0.75
     Paid search is the costly step: results are cached on disk (`SearchCache`), each posting may spend at most
     `search_paid_per_job` paid queries and each run `search_paid_budget_per_run` (`SearchBudget`); the daily run only
     searches for jobs whose score makes them worth applying to (`search=False` before scoring).
Below MIN_CONFIDENCE origin_url stays None (best guess only goes to the log).
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx
from rapidfuzz import fuzz
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from jobhunt.fetch import is_http_url, require_http_request
from jobhunt.models import JobPosting
from jobhunt.sources import registry
from jobhunt.sources.base import SourceContext

log = logging.getLogger("jobhunt.origin")

MIN_CONFIDENCE = 0.6
FIRECRAWL_GAP_S = 1.5       # minimum spacing between two Firecrawl searches
FIRECRAWL_RETRIES = 3       # on a rate-limit answer
FIRECRAWL_BACKOFF_S = 20.0  # x attempt number
SERPER_URL = "https://google.serper.dev/search"
SEARCH_EXCLUDES = " -site:linkedin.com -site:indeed.com -site:glassdoor.com"
SEARCH_EMPTY_TTL = timedelta(days=3)
PAID_CREDITS = {"serper": 1, "firecrawl": 2}  # credits one query costs (Serper: 1 per 10 results, Firecrawl: 2 per 10)
CONCURRENCY = 4
SEARCH_REDIRECTS_IN_FLIGHT = 4  # search results given as the search engine's own redirect link, read at the same time
HIT_TTL = timedelta(days=30)
MISS_TTL = timedelta(days=3)
BOARD_MISS_TTL = timedelta(days=7)

# --------------------------------------------------------------------------------------------
# Aggregators / job boards (never an origin)
# --------------------------------------------------------------------------------------------

AGGREGATOR_DOMAINS = (
    "linkedin.com", "indeed.com", "indeed.fr", "glassdoor.com", "glassdoor.fr", "monster.fr",
    "monster.com", "hellowork.com", "regionsjob.com", "jooble.org", "adzuna.fr", "adzuna.com",
    "talent.com", "jobijoba.com", "neuvoo.com", "cadremploi.fr", "apec.fr", "francetravail.fr",
    "pole-emploi.fr", "jobrapido.com", "ziprecruiter.com", "ziprecruiter.fr", "simplyhired.com",
    "optioncarriere.com", "meteojob.com", "keljob.com", "lehibou.com", "jobteaser.com",
    "staffme.fr", "studentjob.fr", "jobs.makesense.org", "joblift.com", "lesjeudis.com",
    "defencejobs.org", "welcometothejungle.com", "labonnealternance.apprentissage.beta.gouv.fr",
    "emploi-store.fr", "jobtome.com", "jobijoba.net", "careerjet.fr", "careerjet.com", "emploi.fr",
    "wizbii.com", "chooseyourboss.com", "freework.com", "free-work.com", "malt.fr", "indeed.co.uk",
    "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com", "wikipedia.org",
    "pagepersonnel.fr", "michaelpage.fr", "randstad.fr", "hays.fr", "adecco.fr", "manpower.fr",
    "collective.work", "codeur.com", "freelance-informatique.fr", "malt.com", "civiweb.com",
    "mon-vie-via.businessfrance.fr", "choisirleservicepublic.gouv.fr", "place-emploi-public.gouv.fr",
    "francetravail.io", "apprentissage.beta.gouv.fr", "monster.co.uk", "reed.co.uk", "totaljobs.com",
    "wttj.co", "wttj.com", "civiweb.fr",
    # job boards / scrapers that showed up as "careers_site" origins: never apply there (milestone 2b)
    "bebee.com", "jobintree.com", "trabajo.org", "jobleads.com", "letudiant.fr", "stage.fr", "talents-handicap.com",
    "jobzmall.com", "iagora.com", "bordeaux-emplois.com", "bandana.com", "screeningpass.ai", "robopost.com",
    "versaillesgrandparc.fr", "stationf.co", "ycombinator.com",
    "gozapp.fr", "gozapp.com",
    "mon-emploi-ingenierie.fr", "jeunesdavenirs-recrut.fr", "jobtomove.fr", "semiconductorjobs.com", "engagement-jeunes.com",
    # click trackers / ad redirectors: never an origin, always followed to their final url
    "recruitics.com", "appcast.io", "doubleclick.net", "googleadservices.com", "googlesyndication.com",
    "dartsearch.net", "talroo.com", "joveo.com", "pandologic.com", "jobcase.com", "jobiak.ai", "equest.com", "grnh.se",
)


def aggregator_domains() -> set[str]:
    return set(AGGREGATOR_DOMAINS) | {domain.lower().removeprefix("www.")
                                    for source in registry().values() if source.is_aggregator
                                    for domain in source.domains}


def _host(url: str) -> str:
    try:
        h = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


_TRACKER_HOSTS = ("recruitics.com", "appcast.io", "doubleclick.net", "googleadservices.com", "dartsearch.net", "talroo.com",
                  "joveo.com", "pandologic.com", "jobcase.com")


def is_tracker_pattern(url: str | None) -> bool:
    """Redirect URLs hosted by an ATS / employer that merely bounce somewhere else (never the posting itself)."""
    if not url:
        return False
    try:
        p = urlparse(url)
    except ValueError:
        return False
    h = (p.hostname or "").lower()
    if h == "smartrecruiters.com" or h.endswith(".smartrecruiters.com"):
        return "redirect" in p.path.lower() or (p.path.strip("/") == "" and "redirect" in p.query.lower())
    return False


def is_aggregator(url: str | None) -> bool:
    if not url:
        return False
    h = _host(url)
    return any(h == d or h.endswith("." + d) for d in aggregator_domains()) or is_tracker_pattern(url)


# Job boards the owner recognised as application platforms: name -> (host, the address of one posting page there).
_APPLY_PLATFORMS = {
    "apec": ("apec.fr", re.compile(r"https://www\.apec\.fr/candidat/recherche-emploi\.html/emploi/detail-offre/[0-9A-Za-z]+")),
    "hellowork": ("hellowork.com", re.compile(r"https://www\.hellowork\.com/fr-fr/emplois/\d+\.html")),
}
# Boards whose application form stands on the posting page itself, for every posting (it either takes the application or
# hands the candidate over to the recruiter's site): any of their postings may be applied to from its page. APEC is not
# one of them: it says per posting where the application goes (`pipeline._apec_second_pass`).
PAGE_FORM_PLATFORMS = ("hellowork",)


def apply_platform(url: str | None) -> str | None:
    """Name of the job board ("apec") whose page this is, when the address is one posting there and the board is
    switched on as an application platform (setting `apply_platforms`): the one case where a job board's page may be a
    posting's link. None for every other address, the board's other pages included."""
    from jobhunt.config import get_settings  # noqa: PLC0415

    if not url:
        return None
    enabled = get_settings().apply_platforms
    return next((name for name, (_, page) in _APPLY_PLATFORMS.items() if name in enabled and page.fullmatch(url)), None)


def platform_of_host(host: str | None) -> str | None:
    """Name of the switched-on application platform that owns `host` (the board's own site), else None."""
    from jobhunt.config import get_settings  # noqa: PLC0415

    host = (host or "").lower().removeprefix("www.")
    enabled = get_settings().apply_platforms
    return next((name for name, (domain, _) in _APPLY_PLATFORMS.items()
                 if name in enabled and (host == domain or host.endswith("." + domain))), None)


def platform_evidence(url: str) -> dict | None:
    """The resolution record of a posting applied to on the board itself (`apply_platform`), else None."""
    name = apply_platform(url)
    return _resolution_data(OriginEvidence("resolved", 0.9, name, posting_url=url)) if name else None


# --------------------------------------------------------------------------------------------
# URL cleaning
# --------------------------------------------------------------------------------------------

_TRACKING_EXACT = {
    "gh_src", "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "trk", "trackingid", "refid",
    "ref", "referrer", "referral", "src", "sid", "lever-source", "lever-origin", "ss", "tm_source",
    "jr_id_src", "codes", "_ga", "igshid", "vjk", "jk", "tk", "from", "xpath", "xkcb", "campaignid",
    "adgroupid", "ittk", "sourcetype", "pipeline", "pipelineid", "origin", "trackinginfo",
    "applyfrom", "ats_source", "sourced", "iis", "iisn", "recommendedflag", "utm",
}
_TRACKING_PREFIX = ("utm_", "mkt_", "hsa_", "li_", "trk", "mc_", "pk_", "wt_", "cmp", "ga_", "fb_")
_SOURCE_VALUES = re.compile(
    r"linkedin|indeed|glassdoor|jobboard|job_board|google|facebook|twitter|hellowork|jobijoba|"
    r"welcometothejungle|wttj|monster|apec|francetravail|poleemploi|jooble|adzuna|talent|careerjet",
    re.I,
)


def clean_url(url: str) -> str:
    """Strip tracking params (utm_*, gh_src, source=linkedin...) and fragments; keep functional ids."""
    url = url.strip()
    try:
        p = urlparse(url)
    except ValueError:
        return url
    keep = []
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        kl = k.lower()
        if kl in _TRACKING_EXACT or kl.startswith(_TRACKING_PREFIX):
            continue
        if kl in ("source", "utm_source", "src", "via", "channel", "medium") and (_SOURCE_VALUES.search(v) or not v):
            continue
        if kl in ("source", "medium", "channel", "via") and v.lower() in ("job_board", "jobboard", "board", "career"):
            continue
        keep.append((k, v))
    path = p.path
    return urlunparse((p.scheme, p.netloc, path, p.params, urlencode(keep), ""))


_REDIRECT_PARAMS = ("url", "u", "redirect", "redirect_url", "redirecturl", "redirect_uri", "dest", "destination", "target", "to", "link",
                    "applyurl", "ad", "r", "rx_url", "adurl", "dest_url", "desturl", "externalurl", "external_url", "click_url",
                    "clickurl", "landing", "landingurl", "jobapplyurl", "out", "go", "href", "new_url", "targeturl")


def embedded_target(url: str, _depth: int = 0) -> str | None:
    """Aggregator / tracker redirectors often carry the destination in a query param (LinkedIn externalApply, Recruitics
    `rx_url`, DoubleClick `adurl`...). Double-encoded values are decoded; a target that is itself a tracker is unwrapped."""
    try:
        qs = parse_qsl(urlparse(url).query, keep_blank_values=False)
    except ValueError:
        return None
    for k, v in qs:
        if k.lower() in _REDIRECT_PARAMS:
            for _ in range(2):
                if "%" in v and not v.startswith(("http://", "https://")):
                    v = unquote(v)
            if v.startswith(("http://", "https://")):
                if not is_aggregator(v):
                    return v
                if _depth < 3 and (inner := embedded_target(v, _depth + 1)):
                    return inner
    return None


def is_redirector(url: str) -> bool:
    """URL on an aggregator that is known to bounce to the employer."""
    u = url.lower()
    return any(
        s in u
        for s in (
            "/rc/clk", "/pagead/clk", "/applystart", "/viewjob", "/jobs/externalapply", "/externalapply/",
            "/partner/joblisting", "/job-listing/", "/jobs/view", "/redirect", "/clk?", "/apply/",
            "/emplois/", "/offres/", "/candidat/", "/job/", "/jobs/", "/fr/annonce", "/annonce/", "/track/", "/click",
        )
    ) or _under(_host(url), *_TRACKER_HOSTS, "equest.com", "grnh.se") or is_tracker_pattern(url)


# --------------------------------------------------------------------------------------------
# ATS classifier
# --------------------------------------------------------------------------------------------

# (id, host regex, optional path regex). First match wins; order = specificity.
_ATS_RULES: list[tuple[str, re.Pattern, re.Pattern | None]] = [
    (a, re.compile(h, re.I), re.compile(p, re.I) if p else None)
    for a, h, p in [
        ("workday", r"(^|\.)myworkdayjobs\.com$|(^|\.)myworkdaysite\.com$", None),
        ("greenhouse", r"(^|\.)(boards|job-boards)(\.eu)?\.greenhouse\.io$|(^|\.)greenhouse\.io$", None),
        ("lever", r"(^|\.)jobs(\.eu)?\.lever\.co$", None),
        ("ashby", r"(^|\.)jobs\.ashbyhq\.com$|(^|\.)ashbyhq\.com$", None),
        ("smartrecruiters", r"^(jobs|careers)\.smartrecruiters\.com$", None),
        ("workable", r"(^|\.)workable\.com$", None),
        ("recruitee", r"\.recruitee\.com$", None),
        ("teamtailor", r"\.teamtailor\.com$", None),
        ("welcome_kit", r"(^|\.)welcomekit\.co$|(^|\.)welcome-kit\.com$|(^|\.)welcometothejungle\.com$", r"^/(?:[a-z]{2}/)?companies/|^/$|^/jobs|^/o/"),
        ("digitalrecruiters", r"(^|\.)digitalrecruiters\.(com|app|io)$", None),
        ("taleez", r"(^|\.)taleez\.com$", None),
        ("flatchr", r"(^|\.)flatchr\.io$", None),
        ("jobaffinity", r"(^|\.)jobaffinity\.fr$", None),
        ("beetween", r"(^|\.)beetween\.(com|fr)$", None),
        ("talentsoft", r"(^|\.)talent-soft\.com$|(^|\.)talentsoft\.com$", None),
        ("successfactors", r"^career\d*\.(successfactors|sapsf)\.(com|eu)$|(^|\.)jobs2web\.com$", None),
        ("taleo", r"(^|\.)taleo\.net$", None),
        ("icims", r"(^|\.)icims\.com$", None),
        ("jobvite", r"(^|\.)jobvite\.com$", None),
        ("bamboohr", r"(^|\.)bamboohr\.com$", None),
        ("personio", r"(^|\.)personio\.(de|com|fr)$", None),
        ("join", r"(^|\.)join\.com$", None),
        ("softy", r"(^|\.)softy\.pro$", None),
        ("altays", r"(^|\.)altays\.(com|fr|net)$", None),
        ("gestmax", r"(^|\.)gestmax\.(fr|eu|com)$", None),
        ("talentview", r"(^|\.)talentview\.io$", None),
        ("zoho_recruit", r"(^|\.)zohorecruit\.(com|eu|in)$", None),
        ("nibelis", r"(^|\.)recrutement\.nibelis\.com$", None),
        ("oracle_cloud", r"(^|\.)oraclecloud\.com$", r"candidateexperience|hcmui"),
        ("eightfold", r"(^|\.)eightfold\.ai$", None),
        ("avature", r"(^|\.)avature\.net$", None),
        ("cornerstone", r"(^|\.)csod\.com$", None),
        ("dover", r"^jobs\.dover\.com$", r"^/[^/]+/[0-9a-f-]{36}/?$"),
    ]
]
KNOWN_ATS_IDS = frozenset(ats for ats, *_ in _ATS_RULES)


def _under(host: str, *domains: str) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _safe_origin_url(url: str | None) -> bool:
    if not is_http_url(url) or any(char.isspace() or ord(char) < 32 for char in url) or "\\" in url:
        return False
    try:
        parsed = urlparse(url)
        return (parsed.username is None and parsed.password is None
                and parsed.port in (None, 443 if parsed.scheme.lower() == "https" else 80)
                and bool(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", parsed.hostname or "", re.I)))
    except ValueError:
        return False


def classify_ats(url: str, html: str | None = None) -> str | None:
    """Stable ATS id for a URL (and optionally its HTML). None if not a known ATS."""
    if not _safe_origin_url(url):
        return None
    try:
        p = urlparse(url)
    except ValueError:
        return None
    host = _host(url)
    for ats, hre, pre in _ATS_RULES:
        if hre.search(host) and (pre is None or pre.search(p.path)):
            return ats
    if html is not None:
        return _page_evidence(url, html).ats
    return None


def ats_of_host(host: str) -> str | None:
    """ATS id of a bare (canonical, lowercase) hostname, label-boundary safe: "jobs.lever.co" and "x.recruitee.com" match,
    "notdigitalrecruiters.com" does not. Same rules and data as `classify_ats` (evaluated on the path "/"), which is left as is."""
    host = (host or "").lower().rstrip(".")
    if not host:
        return None
    for ats, hre, pre in _ATS_RULES:
        m = hre.search(host)
        if m and (pre is None or pre.search("/")) and (m.start() == 0 or host[m.start()] == "." or host[m.start() - 1] == "."):
            return ats
    return None


def ats_or_site(url: str, html: str | None = None) -> str:
    return classify_ats(url, html) or "careers_site"


@dataclass(frozen=True)
class OriginEvidence:
    state: str = "unresolved"
    confidence: float = 0.0
    ats: str | None = None
    frontend: str | None = None
    posting_url: str | None = None
    apply_url: str | None = None
    tenant: str | None = None
    requisition_id: str | None = None
    site: str | None = None
    reason: str | None = None


def _resolution_data(evidence: OriginEvidence) -> dict:
    data = asdict(evidence)
    if evidence.reason is None:
        data.pop("reason")
    return _resolution_record(data)


def _resolution_record(evidence: dict) -> dict:
    return {**evidence, "submit_ats": evidence.get("ats"), "requisition": evidence.get("requisition_id"),
            "canonical_ok": _canonical_ok(evidence)}


def _canonical_ok(evidence: dict) -> bool:
    tenant, requisition = evidence.get("tenant"), evidence.get("requisition_id")
    ats = evidence.get("ats")
    if evidence.get("state") != "resolved" or ats in (None, "careers_site", "phenom") or not (tenant and requisition):
        return False
    if ats == "smartrecruiters":
        target = evidence.get("apply_url") or evidence.get("posting_url") or ""
        return _smart_publication(target) == (tenant.lower(), requisition.lower())
    return True


def _observation(evidence: dict, *, reason: str | None = None) -> dict:
    return {"state": evidence["state"], "observed_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason or evidence.get("reason") or evidence["state"],
            "host": _host(evidence.get("posting_url") or "")}


def store_origin(job, posting: JobPosting) -> bool:
    """Apply one observation and promote only compatible, positively verified records."""
    if posting.origin_lead:
        job.extra["origin_lead"] = posting.origin_lead
        job.changed = True
    evidence = posting.origin_resolution
    if evidence is None and posting.origin_url and posting.origin_ats:
        tenant, req, site = _identity(posting.origin_ats, posting.origin_url)
        if posting.origin_ats == "successfactors" and not _employer_destination(posting, posting.origin_url):
            tenant = None
        evidence = _resolution_data(OriginEvidence("resolved", posting.origin_confidence or 0.0, posting.origin_ats,
                                                   posting_url=posting.origin_url, tenant=tenant,
                                                   requisition_id=req, site=site))
    if not evidence:
        return False
    job.extra["origin_observation"] = _observation(evidence)
    job.changed = True
    if not (_safe_origin_url(posting.origin_url) and not is_aggregator(posting.origin_url)
            and evidence["state"] == "resolved" and evidence.get("posting_url") == posting.origin_url
            and evidence.get("ats") == posting.origin_ats and posting.origin_ats):
        return False
    if job.origin_url and job.origin_ats not in (None, "careers_site", "phenom") and not is_aggregator(job.origin_url):
        previous = job.extra.get("origin_resolution") or {}
        old_tenant, old_req, old_site = _identity(job.origin_ats, previous.get("apply_url") or job.origin_url)
        if job.origin_ats == "successfactors" and previous.get("tenant") == _host(job.origin_url):
            previous = {**previous, "tenant": None}
        old_tenant = previous.get("tenant") or (old_tenant if job.origin_ats != "successfactors" else None)
        old_req = previous.get("requisition_id") or old_req
        exact_url = clean_url(job.origin_url) == clean_url(posting.origin_url)
        new_tenant, new_req = evidence.get("tenant"), evidence.get("requisition_id")
        smart = job.origin_ats == posting.origin_ats == "smartrecruiters"
        previous_canonical = _canonical_ok(previous) if previous else bool(
            smart and _smart_publication(job.origin_url))
        if smart and previous_canonical and not _canonical_ok(evidence):
            job.extra["origin_observation"]["reason"] = "unmapped_publication"
            return False
        hosted_alias, hosted_req, _ = _identity("smartrecruiters", job.origin_url) if smart else (None, None, None)
        mapped_publication = (smart and exact_url and not previous_canonical and _canonical_ok(evidence)
                              and hosted_alias == old_tenant == new_tenant and hosted_req == old_req)
        compatible = (posting.origin_ats == job.origin_ats
                      and (not old_tenant or not new_tenant or old_tenant.lower() == new_tenant.lower())
                      and (not old_req or not new_req or old_req.lower() == new_req.lower() or mapped_publication)
                      and (exact_url or bool(old_tenant and new_tenant and old_req and new_req)))
        if not compatible:
            job.extra["origin_observation"]["reason"] = "different_or_unverified_requisition"
            return False
        evidence = {**evidence, "tenant": new_tenant or old_tenant, "requisition_id": new_req or old_req,
                    "site": evidence.get("site") or previous.get("site") or old_site}
        strong = (posting.origin_confidence or 0) >= (job.origin_confidence or 0)
        for field in ("apply_url", "frontend"):
            if previous.get(field) and (not evidence.get(field) or not strong
                                        or not (old_tenant and new_tenant and old_req and new_req)):
                evidence[field] = previous[field]
        if not strong:
            job.extra["origin_observation"]["reason"] = "weaker_evidence"
            return False
    evidence = _resolution_record(evidence)
    job.origin_url, job.origin_ats, job.origin_confidence = posting.origin_url, posting.origin_ats, posting.origin_confidence
    job.extra["origin_resolution"] = evidence
    return True


_SMART_APPLY = re.compile(r"^/oneclick-ui/company/([\w.-]+)/publication/([\w-]+)(?:/|$)", re.I)
_SAP_APPLY = re.compile(r"/talentcommunity/apply/(\d+)(?:/|$)", re.I)
_TEAM_APPLY = re.compile(r"^/jobs/(\d+)(?:-[^/]+)?/applications(?:/new)?/?$", re.I)
_TALENTSOFT_POST = re.compile(r"^/(?:[a-z]{2}/)?(?:offre-de-emploi|job|job-offer)/[^/]+?[_/](\d+)\.aspx$", re.I)


def _smart_publication(url: str) -> tuple[str, str] | None:
    if classify_ats(url) == "smartrecruiters" and (match := _SMART_APPLY.match(unquote(urlparse(url).path))):
        return match[1].lower(), match[2].lower()
    return None


def workday_requisition(value: str) -> str:
    value = value.casefold()
    match = re.fullmatch(r"((?:jr|r)\d+)-\d{1,2}", value)
    return match[1] if match else value


def _identity(ats: str, url: str) -> tuple[str | None, str | None, str | None]:
    parsed = urlparse(url)
    host, path = _host(url), unquote(parsed.path)
    params = {key.lower(): val for key, val in parse_qsl(parsed.query)}
    parts = path.strip("/").split("/")
    tenant, req, site = None, None, None
    if ats == "workday":
        segs = [part for part in parts if not re.fullmatch(r"[a-z]{2}-[a-z]{2}", part, re.I)]
        if _under(host, "myworkdayjobs.com") and "job" in segs:
            tenant = host.split(".")[0]
            site = segs[0] if segs[0] != "job" else None
        elif _under(host, "myworkdaysite.com") and len(segs) >= 5 and segs[0] == "recruiting" and segs[3] == "job":
            tenant, site = segs[1:3]
        job_path = re.split(r"/apply(?:/|$)", path, maxsplit=1)[0].rstrip("/")
        last = job_path.rsplit("/", 1)[-1]
        if tenant and re.fullmatch(r"[a-zA-Z]*[-_]?\d[\w-]*", candidate_id := last.rsplit("_", 1)[-1]):
            req = candidate_id
    elif ats == "smartrecruiters":
        if match := _SMART_APPLY.match(path):
            tenant, req = match.groups()
        elif len(parts) >= 2 and (match := re.match(r"(\d+)(?:-|$)", parts[1])):
            tenant, req = parts[0], match[1]
    elif ats == "greenhouse":
        if match := re.search(r"(?:^|/)boards/([^/]+)/jobs/(\d+)(?:/|$)", path):
            tenant, req = match.groups()
        elif match := re.match(r"^/([^/]+)/jobs/(\d+)(?:/|$)", path):
            tenant, req = match.groups()
        else:
            tenant = params.get("for")
            req = params.get("gh_jid") or (params.get("token") if path.startswith("/embed/job_app") else None)
    elif ats == "successfactors":
        match = _SAP_APPLY.search(path) or re.search(r"^/job/(?:[^/]+/)?(\d+)/?$", path, re.I)
        req = match[1] if match else params.get("jobreqid") or params.get("jobid")
        company = params.get("company", "")
        if classify_ats(url) == ats and re.fullmatch(r"[a-z0-9_-]+", company, re.I):
            tenant = company
    elif ats == "talentsoft":
        tenant = host
        path = "/" + path.lstrip("/")
        match = _TALENTSOFT_POST.match(path) or re.match(r"^/job-offer/(\d+)\.aspx$", path, re.I)
        req = match[1] if match else (params.get("id") or params.get("idoffre") or params.get("offreid")
                                      if path.lower().endswith("/pages/offre/detailoffre.aspx") else None)
    elif ats in ("gestmax", "teamtailor", "digitalrecruiters"):
        tenant = host
        pattern = {"gestmax": r"^/(?:cv/upload/vacancy/|vacancy/|apply/)?(\d+)(?:/|$)",
                   "teamtailor": r"^/jobs/(\d+)(?:-|/|$)",
                   "digitalrecruiters": r"^/(?:[a-z]{2}/)?(?:annonce|offre)/(\d+)(?:-|/|$)"}[ats]
        if match := re.search(pattern, path, re.I):
            req = match[1]
    elif ats in ("lever", "ashby", "dover") and len(parts) >= 2:
        tenant, req = parts[:2]
    elif ats == "workable" and len(parts) >= 2 and parts[0] == "j":
        req = parts[1]
    elif ats == "recruitee" and len(parts) >= 2 and parts[0] == "o":
        tenant, req = host, parts[1]
    req = req if req and re.fullmatch(r"[\w-]+", req) else None
    return tenant.lower() if tenant else None, req, site


def _page_evidence(url: str, html: str, status: int = 200, posting: JobPosting | None = None) -> OriginEvidence:
    parsed = urlparse(url)
    host, path = _host(url), parsed.path
    tree = HTMLParser(html[:600_000])

    def link(value: str) -> str:
        try:
            target = urljoin(url, value)
        except ValueError:
            return ""
        return target if value and _safe_origin_url(target) else ""

    assets = [link(node.attributes.get("src") or node.attributes.get("href") or "")
              for node in tree.css('script[src], link[rel="stylesheet"][href], link[rel="preload"][href]')]
    frontend = "phenom" if (_under(host, "phenompeople.com", "phenom.com") or
                            any(_under(_host(asset), "phenompeople.com", "phenom.com") for asset in assets)) else None
    base = dict(posting_url=url, frontend=frontend)
    header = " ".join(node.text() for node in tree.css("title, h1")[:4])
    if status in (404, 410) or re.search(r"job (?:is )?no longer available|offre (?:n.est plus disponible|expirée)", header, re.I):
        return OriginEvidence(state="expired", **base)
    if status == 429:
        return OriginEvidence(state="deferred", reason="rate_limited", **base)
    if status in (401, 403, 999) or tree.css_first('#challenge-form, #cf-challenge-running') or re.search(
            r"just a moment|verify (?:that )?you are human|attention required", header, re.I):
        return OriginEvidence(state="challenge", **base)
    if is_aggregator(url):
        return OriginEvidence(state="intermediate_board", **base)
    if status != 200:
        return OriginEvidence(**base)

    local = classify_ats(url)
    ld = jsonld_jobposting(html) or {}
    body = tree.css_first("main, [role=main], article")
    title = ld.get("title") or (body.css_first("h1").text() if body and body.css_first("h1") else "")
    job_path = re.search(r"/(?:job|jobs)/([^/]+)/", path, re.I)
    id_segment = job_path[1] if job_path else path.rstrip("/").rsplit("/", 1)[-1]
    front_match = re.match(r"^(\d+)(?:-|$)|^([A-Za-z]+-?\d+)$", id_segment)
    front_id = (front_match[1] or front_match[2]) if front_match else None
    controls = []
    login = False
    for node in tree.css("a[href], form[action], iframe[src], [data-apply-url]"):
        attrs = node.attributes
        target = link(attrs.get("data-apply-url") or attrs.get("action") or attrs.get("href") or attrs.get("src") or "")
        if not target:
            continue
        target_path = urlparse(target).path
        same_host = _host(target) == host
        login |= same_host and target_path.rstrip("/").lower() == "/account/login"
        ancestor, in_posting, excluded = node, False, False
        bound = False
        while ancestor and ancestor.tag != "html":
            heading = ancestor.css_first("h1") if ancestor.tag in ("main", "article", "section") or ancestor.attributes.get("role") == "main" else None
            in_posting |= bool(heading and title and title_score(title, heading.text()) >= 85)
            identifiers = {ancestor.attributes[key].lower() for key in ("data-job-id", "data-requisition-id", "data-posting-id")
                           if ancestor.attributes.get(key)}
            if identifiers and front_id:
                bound |= ancestor == node and front_id.lower() in identifiers
                excluded |= front_id.lower() not in identifiers
            excluded |= ancestor.tag in ("header", "footer", "nav", "aside") or bool(re.search(
                r"related|recommend|similar", (ancestor.attributes.get("class") or "") + " " + (ancestor.attributes.get("id") or ""), re.I))
            ancestor = ancestor.parent
        if excluded:
            continue
        action = bool(attrs.get("data-apply-url") or node.tag in ("form", "iframe") or
                      re.match(r"\s*(?:apply\b|postuler\b)", node.text() or "", re.I))
        if action:
            controls.append((target, in_posting, bound))

    if frontend == "phenom" and front_id:
        for script in tree.css("script:not([src])"):
            text = script.text().strip()
            start = text.find("{")
            if start < 0:
                continue
            try:
                payload, _ = json.JSONDecoder().raw_decode(text[start:])
            except ValueError:
                continue
            pending = [payload]
            while pending:
                obj = pending.pop()
                if isinstance(obj, list):
                    pending.extend(obj)
                elif isinstance(obj, dict):
                    if isinstance(obj.get("applyUrl"), str) and any(str(obj.get(key, "")).lower() == front_id.lower()
                            for key in ("jobId", "jobSeqNo", "jobRequisitionId", "jobReqId", "requisitionId", "reqId")):
                        controls.append((link(obj["applyUrl"]), True, False))
                    pending.extend(value for key, value in obj.items() if not re.search(r"related|recommend|similar", key, re.I))

    def resolved(ats: str, target: str | None = None) -> OriginEvidence:
        tenant, req, site = _identity(ats, target or url)
        if ats == "successfactors" and tenant and (not posting or not _employer_destination(posting, target or url)):
            tenant = None
        return OriginEvidence(state="resolved", confidence=0.98 if target or local else 0.9, ats=ats,
                              apply_url=clean_url(target) if target else None, tenant=tenant,
                              requisition_id=req, site=site, **base)

    vendor_targets = {}
    for target, scoped, bound in controls:
        if not target or is_aggregator(target):
            continue
        ats = classify_ats(target)
        if not ats or (local and ats != local):
            continue
        tenant, req, _ = _identity(ats, target)
        hosted_tenant, hosted_req, _ = _identity(ats, url) if local else (None, None, None)
        same_hosted_posting = (local == ats == "smartrecruiters" and bound and hosted_req
                               and not _smart_publication(url) and _smart_publication(target)
                               and hosted_tenant and hosted_tenant == tenant)
        if local and _continuity_rejection(url, target) and not same_hosted_posting:
            continue
        local_req = hosted_req if local else _identity(ats, url)[1] if ats == "successfactors" else front_id
        gh_id = dict(parse_qsl(parsed.query)).get("gh_jid")
        exact = bool(req and (req.lower() == (local_req or "").lower() or ats == "greenhouse" and req == gh_id
                              or ats == "workday" and workday_requisition(req) == workday_requisition(local_req or "")))
        different_ids_explicitly_bound = (bound and req and ats == "smartrecruiters" and not local
                                          and _SMART_APPLY.match(urlparse(target).path))
        if (_host(target) != host and (not posting or not _employer_destination(posting, url)
                                     or not _employer_destination(posting, target))):
            continue
        if (tenant or ats == "successfactors") and scoped and (exact or same_hosted_posting or different_ids_explicitly_bound):
            vendor_targets[(ats, tenant, req)] = target
    if len(vendor_targets) == 1:
        (ats, _, _), target = next(iter(vendor_targets.items()))
        return resolved(ats, target)

    if (_identity("talentsoft", url)[1] and login and
            any(re.search(r"(?:^|/)runclientscript(?:[./]|$)", urlparse(asset).path, re.I) for asset in assets)):
        return resolved("talentsoft")
    sap_req = _identity("successfactors", url)[1]
    sap_apply = next((target for target, scoped, _ in controls if scoped and _host(target) == host and
                      (match := _SAP_APPLY.search(urlparse(target).path)) and match[1] == sap_req), None)
    rmk = [asset for asset in assets if _host(asset) == "rmkcdn.successfactors.com"]
    if sap_req and rmk and (sap_apply or any(re.search(r"(?:^|/)j2w(?:[./_-]|$)", urlparse(asset).path, re.I) for asset in assets)):
        base["frontend"] = "sap_rmk"
        return resolved("successfactors", sap_apply)
    if _identity("digitalrecruiters", url)[1] and re.search(r"/annonce/", path, re.I):
        runtime = any(_host(asset) == "api.digitalrecruiters.com" and
                      re.match(r"^/careers/v1(?:/|$)", urlparse(asset).path) for asset in assets)
        if not runtime:
            runtime = any(re.search(r'''["']https://api\.digitalrecruiters\.com/careers/v1(?:/[^"']*)?["']''', script.text(), re.I)
                          for script in tree.css("script:not([src])"))
        if runtime:
            return resolved("digitalrecruiters")
    team_req = _identity("teamtailor", url)[1]
    if team_req and any(_under(_host(asset), "teamtailor-cdn.com", "cdn.teamtailor.com") for asset in assets):
        if target := next((target for target, _, _ in controls if _host(target) == host and
                           (match := _TEAM_APPLY.match(urlparse(target).path)) and match[1] == team_req), None):
            return resolved("teamtailor", target)
    if _identity("gestmax", url)[1] and any("gestmax-template" in urlparse(asset).path.lower() for asset in assets):
        return resolved("gestmax")
    if local and (_identity(local, url)[1] or looks_like_posting(url) and local not in {
            "workday", "smartrecruiters", "greenhouse", "successfactors", "gestmax", "teamtailor"}):
        return resolved(local)
    if local or not looks_like_posting(url):
        board_path = path.rstrip("/").lower() in ("", "/jobs", "/careers", "/carrieres", "/offres")
        return OriginEvidence(state="intermediate_board" if local or board_path else "unresolved", **base)
    if not frontend and title and (ld or any(scoped and _host(target) == host and
                                             urlparse(target).path != path for target, scoped, _ in controls)):
        return resolved("careers_site")
    return OriginEvidence(reason="no_verified_apply_target" if frontend else "no_posting_evidence", **base)


@dataclass(frozen=True)
class BoardRef:
    ats: str
    slug: str  # slug for most ATS; tenant for workday
    host: str | None = None  # workday host / teamtailor host
    site: str | None = None  # workday site

    @property
    def key(self) -> str:
        return f"{self.ats}:{self.host or ''}:{self.slug}:{self.site or ''}"


_WD_HOST = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$", re.I)


def board_ref(url: str) -> BoardRef | None:
    """Extract the board identifier (slug) from an ATS URL, so we can query its public API."""
    try:
        p = urlparse(url)
    except ValueError:
        return None
    host = p.netloc.lower().split(":")[0]
    parts = [x for x in p.path.split("/") if x]
    ats = classify_ats(url)
    if ats == "greenhouse" and parts and "greenhouse.io" in host:
        if parts[0] == "embed" and (m := dict(parse_qsl(p.query)).get("for")):
            return BoardRef("greenhouse", m)
        return BoardRef("greenhouse", parts[0])
    if ats == "lever" and parts:
        return BoardRef("lever", parts[0], host="eu" if ".eu." in host else None)
    if ats == "ashby" and parts:
        return BoardRef("ashby", parts[0])
    if ats == "smartrecruiters" and parts:
        return BoardRef("smartrecruiters", parts[0])
    if ats == "workable" and parts and host.startswith("apply."):
        return BoardRef("workable", parts[0]) if parts[0] != "j" else None
    if ats == "recruitee" and host.endswith(".recruitee.com"):
        return BoardRef("recruitee", host.split(".")[0])
    if ats == "teamtailor" and host.endswith(".teamtailor.com"):
        return BoardRef("teamtailor", host.split(".")[0], host=host)
    if ats == "workday" and (m := _WD_HOST.match(host)):
        segs = [s for s in parts if not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", s)]
        if segs and segs[0] != "job":
            return BoardRef("workday", m.group(1), host=host, site=segs[0])
    return None


# --------------------------------------------------------------------------------------------
# Text normalization & matching
# --------------------------------------------------------------------------------------------

def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


_GENDER = re.compile(
    r"[\(\[]?\s*\b(?:[hfmwxd]\s*[/\\|\-–]\s*){1,3}[hfmwxd]\b\s*[\)\]]?|"
    r"[\(\[]?\s*\ball\s+genders?\s*[\)\]]?|\(e\)|\(ne\)|\(se\)|\(trice\)|\(euse\)",
    re.I,
)


_REF = re.compile(
    r"[\(\[]?\s*\b(?:r[eé]f(?:[eé]rence)?|req(?:uisition)?|job\s*id|offre\s*n[°o]?)\b[\s.:#°n-]*[a-z0-9_/-]*\d[a-z0-9_/-]*\s*[\)\]]?|"
    r"#\s*\d{3,}|[\(\[]\s*[a-z]{0,4}[-_ ]?\d{4,}[a-z0-9_-]*\s*[\)\]]|\b[a-z]{1,4}[-_]\d{5,}\b",
    re.I,
)


def normalize_title(t: str) -> str:
    t = _strip_accents((t or "").lower().replace("’", "'"))
    t = _REF.sub(" ", t)
    t = _GENDER.sub(" ", t)
    t = re.sub(r"[^a-z0-9+#]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_CORE_NOISE = re.compile(
    r"\b(?:stage|stagiaire|intern|internship|alternance|alternant|apprentissage|apprenti|apprenticeship|pfe|"
    r"de fin d etudes?|fin d etudes?|\d+\s*(?:mois|months?)|contrat|vie)\b"
)


def core_title(normalized: str) -> str:
    """Normalised title without the contract wording ("stage", "alternance", "6 mois", "PFE"...)."""
    return re.sub(r"\s+", " ", _CORE_NOISE.sub(" ", normalized)).strip()


def search_title(title: str, limit_words: int = 8) -> str:
    """Human-readable short title for search queries: no gender mark, reference number or leading contract wording."""
    t = _REF.sub(" ", title or "")
    t = _GENDER.sub(" ", t)
    t = re.sub(r"^\s*[\(\[]?\s*(?:stage|stagiaire|alternance|alternant|apprentissage|apprenti|internship|intern)\b"
               r"(?:\s+(?:de\s+)?(?:fin\s+d['’ ]?[eé]tudes?|pfe|\d+\s*mois))?\s*[\)\]]?\s*[:\-–—|/]*\s*", "", t, flags=re.I)
    words = re.sub(r"\s+", " ", re.sub(r"[\"“”]", " ", t)).strip(" -–—:|/()[]").split()
    return " ".join(words[:limit_words])


_JOB_REF = re.compile(r"(?:\br[eé]f(?:[eé]rence)?|\bjob\s*id|\breq(?:uisition)?|\boffre\s*n[°o]?)\s*[.:#°]*\s*([A-Za-z0-9][A-Za-z0-9_/-]{4,})", re.I)


def job_refs(p: JobPosting) -> list[str]:
    """Reference numbers quoted in the title / head of the description (a strong cross-site match key)."""
    text = f"{p.title or ''}\n{(p.description or '')[:3000]}"
    out = [m.group(1).strip("-_/").lower() for m in _JOB_REF.finditer(text)]
    out += [m.group(0).lower() for m in re.finditer(r"\b[a-z]{0,3}[-_]?\d{5,}\b", p.title or "", re.I)]
    return [r for r in dict.fromkeys(out) if sum(c.isdigit() for c in r) >= 4]


_CONTRACT = {
    "stage": "stage", "stagiaire": "stage", "intern": "stage", "internship": "stage",
    "alternance": "alt", "alternant": "alt", "apprentissage": "alt", "apprenti": "alt", "apprenticeship": "alt",
}
_SENIORITY = {"senior", "junior", "confirme", "lead", "principal", "staff", "head", "manager", "directeur", "responsable", "stagiaire", "graduate", "executive"}


def _raw_title_score(na: str, nb: str, ca: set, cb: set) -> float:
    ta, tb = set(na.split()), set(nb.split())
    score = (fuzz.token_set_ratio(na, nb) + fuzz.token_sort_ratio(na, nb)) / 2
    if ca != cb:
        score -= 10 if (ca and cb) else 5
    if (ta ^ tb) & _SENIORITY:
        score -= 8
    return score


def title_score(a: str, b: str) -> float:
    """0..100 similarity of two job titles (accent/gender/reference-insensitive, penalizes seniority/contract mismatch).

    "STAGE - Ingénieur systèmes (H/F)" vs "Ingénieur systèmes" is compared a second time without the contract wording
    (only when the contracts do not CONTRADICT each other: stage vs alternance still scores low)."""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 100.0
    ca = {_CONTRACT[t] for t in na.split() if t in _CONTRACT}
    cb = {_CONTRACT[t] for t in nb.split() if t in _CONTRACT}
    score = _raw_title_score(na, nb, ca, cb)
    if not (ca and cb and ca != cb):
        ka, kb = core_title(na), core_title(nb)
        if ka and kb and (ka != na or kb != nb):
            score = max(score, _raw_title_score(ka, kb, set(), set()) - (2 if ca != cb else 0))
    return max(score, 0.0)


_STOP_LOC = {"france", "fr", "region", "idf", "ile", "area", "metropolitan", "remote", "hybrid", "teletravail", "de", "la", "le", "les", "du", "des", "sur", "en"}


def _loc_tokens(s: str | None) -> set[str]:
    if not s:
        return set()
    s = _strip_accents(s.lower())
    s = re.sub(r"\(\s*\d{2,3}\s*\)|\b\d{2,5}\b", " ", s)
    return {t for t in re.split(r"[^a-z]+", s) if len(t) >= 3 and t not in _STOP_LOC}


def location_match(a: str | None, b: str | None) -> bool | None:
    """True/False when both sides carry a location, None when unknown."""
    if any(re.search(r"\b(remote|full.?remote|telecommut\w*|multi.?location)\b", _strip_accents(value or "").lower())
           for value in (a, b)):
        return None
    ta, tb = _loc_tokens(a), _loc_tokens(b)
    if not ta or not tb:
        return None
    return bool(ta & tb)


def score_to_confidence(score: float, loc: bool | None) -> float:
    conf = 0.92 - (100 - score) * 0.03
    if loc is True:
        conf += 0.03
    elif loc is False:
        return 0.0
    return round(max(0.0, min(conf, 0.97)), 3)


_LEGAL = {"sas", "sa", "sarl", "sasu", "eurl", "snc", "inc", "ltd", "llc", "gmbh", "ag", "plc", "corp", "corporation", "co", "bv", "nv", "se", "spa", "srl", "limited", "company"}
_GENERIC = {"group", "groupe", "france", "international", "holding", "global", "technologies", "technology", "europe", "worldwide", "the", "et", "and"}


def _company_tokens(company: str) -> list[str]:
    c = _strip_accents(company.lower())
    c = re.sub(r"\(.*?\)", " ", c)
    c = c.replace("&", " ")
    return [t for t in re.split(r"[^a-z0-9]+", c) if t]


def main_company_name(company: str | None) -> str:
    """"Cea - Commissariat à l'énergie atomique" -> "Cea"; "Thales (Paris)" -> "Thales"; plain names unchanged."""
    c = re.sub(r"\(.*?\)", " ", company or "")
    c = re.split(r"\s+[-–—|:/]\s+|\s*[|:]\s+", c, maxsplit=1)[0]
    return re.sub(r"\s+", " ", c).strip() or (company or "").strip()


_SECTOR = {"ingenierie", "ingenierie", "engineering", "semiconductors", "semiconductor", "aerospace", "public", "security", "securite",
           "electronics", "electronic", "electronique", "defense", "defence", "systems", "systemes", "system", "technologies",
           "technologie", "technology", "industries", "industrie", "industrial", "solutions", "services", "service", "consulting",
           "conseil", "digital", "energy", "energies", "healthcare", "sante", "automotive", "aircraft", "engines", "landing",
           "helicopters", "missile", "infrared", "space", "spatial", "networks", "software", "logiciels", "lab", "labs", "research"}


def _brand_tokens(company: str | None) -> list[str]:
    """Distinctive tokens of the company's main name: legal forms, generic words and sector words removed
    ("Safran Electronics & Defense" -> safran, "NXP Semiconductors" -> nxp, "IDEMIA Public Security" -> idemia).
    Sector words are only dropped while a token of >= 3 letters remains ("GE HealthCare" stays ge+healthcare)."""
    toks = [t for t in _company_tokens(main_company_name(company)) if t not in _LEGAL and t not in _GENERIC and len(t) >= 2]
    core = [t for t in toks if t not in _SECTOR]
    return core if core and any(len(t) >= 3 for t in core) else toks


def slug_candidates(company: str | None, website: str | None = None, limit: int = 6) -> list[str]:
    """Plausible ATS board slugs for a company (best first, deduplicated)."""
    out: list[str] = []

    def add(s: str | None):
        if s and len(s) >= 2 and s not in out:
            out.append(s)

    if website:
        h = _host(website if "//" in website else "//" + website)
        parts = h.split(".")
        if len(parts) >= 2 and not is_aggregator(website):
            add(parts[-2] if parts[-2] not in ("co", "com", "org") or len(parts) < 3 else parts[-3])
    if company:
        toks = _company_tokens(main_company_name(company))
        core = [t for t in toks if t not in _LEGAL]
        brand = [t for t in core if t not in _GENERIC] or core
        if core:
            brand = [t for t in brand if t not in _SECTOR] if any(len(t) >= 3 for t in brand if t not in _SECTOR) else brand
            add("".join(brand))
            add("-".join(brand))
            add("".join(t for t in core if t not in _GENERIC))
            add("".join(core))  # keeps "group": boschgroup
            add("-".join(core))
            if len(brand) > 1 and len(brand[0]) >= 5:
                add(brand[0])  # "Thales SIX GTS France" -> thales
    return out[:limit]


_SKIP_WEB = re.compile(r"^(www|fr|en)$")


def company_in_text(company: str | None, text: str, loose: bool = False) -> bool:
    """Is the company named in `text`? Tries the whole name, then its main segment ("Cea - Commissariat..." -> "cea").
    `loose` (page checks on the company's own site, never employer checks on shared ATS boards) also accepts the
    first distinctive word of a longer name when it is specific enough ("Thales SIX GTS France" -> "thales")."""
    if not company:
        return False
    nt = _strip_accents(text.lower())
    words = set(re.findall(r"[a-z0-9]+", nt))

    def has(toks: list[str]) -> bool:
        return bool(toks) and ("".join(toks) in words or all(token in words for token in toks))

    full = [t for t in _company_tokens(company) if t not in _LEGAL and t not in _GENERIC and len(t) >= 2]
    if has(full):
        return True
    main = [t for t in _company_tokens(main_company_name(company)) if t not in _LEGAL and t not in _GENERIC and len(t) >= 2]
    if main != full and has(main):
        return True
    if not loose:
        return False
    brand = _brand_tokens(company)  # sector words dropped: "NXP Semiconductors" -> nxp, "Safran Electronics & Defense" -> safran
    if brand != main and has(brand):
        return True
    return bool(len(main) > 1 and len(main[0]) >= 5 and main[0] in words)


_SLD = {"co", "com", "org", "net", "gouv", "gov", "ac", "asso", "edu"}
_HOST_SUFFIXES = {"", "group", "groupe", "france", "fr", "jobs", "job", "careers", "career", "carrieres", "recrutement", "recrute",
                  "emploi", "emplois", "international", "global", "corp", "sa", "sas", "company", "online", "eu", "recrut"}


def registrable_domain(host: str) -> str:
    parts = [x for x in (host or "").lower().strip(".").split(".") if x]
    if len(parts) >= 3 and parts[-2] in _SLD and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _company_keys(company: str | None) -> list[str]:
    main = _brand_tokens(company)
    full = [t for t in _company_tokens(company or "") if t not in _LEGAL and len(t) >= 2]
    keys = []
    if main:
        keys.append("".join(main))
        if len(main) > 1 and len(main[0]) >= 5:
            keys.append(main[0])
    if full:
        keys.append("".join(full))
    return [k for k in dict.fromkeys(keys) if len(k) >= 3]


def label_matches_company(label: str, company: str | None) -> bool:
    label = (label or "").lower().replace("-", "").replace("_", "")
    if len(label) < 3:
        return False
    return any(label.startswith(k) and label[len(k):] in _HOST_SUFFIXES for k in _company_keys(company))


def host_matches_company(host: str, company: str | None) -> bool:
    """Company name tokens make up the registrable domain: capgemini.com, thalesgroup.com, elsys-design.com, cea.fr."""
    if not company or not host:
        return False
    return label_matches_company(registrable_domain(host).split(".")[0], company)


_GENERIC_HOST_LABELS = {"www", "jobs", "job", "careers", "career", "carriere", "carrieres", "apply", "boards", "job-boards", "api", "app", "recrutement",
                        "emploi", "fr", "en", "eu", "candidat", "talent", "recruiting", "recruit"}
_PATH_TENANT_ATS = {"smartrecruiters", "lever", "greenhouse", "ashby", "workable", "join", "personio", "jobvite", "bamboohr"}


def ats_tenant_labels(url: str) -> list[str]:
    """Tenant names an ATS URL carries (subdomain, first path segment, `company=` / `for=` query): valeo.wd3.myworkdayjobs.com
    -> valeo; jobs.lever.co/acme/1 -> acme; career5.successfactors.eu/career?company=safran -> safran."""
    ats = classify_ats(url)
    if not ats:
        return []
    try:
        p = urlparse(url)
    except ValueError:
        return []
    labels: list[str] = []
    host_labels = (p.hostname or "").lower().split(".")
    first = host_labels[0] if host_labels else ""
    if first not in _GENERIC_HOST_LABELS and not re.fullmatch(r"career\d*|jobs\d*", first):
        labels.append(re.sub(r"^(careers?|jobs?|recrutement|emploi)[-_]", "", first))
    parts = [x for x in p.path.split("/") if x]
    if ats in _PATH_TENANT_ATS and parts and parts[0].lower() not in {"embed", "j", "company", "o", "jobs"}:
        labels.append(parts[0].lower())
    qs = {k.lower(): v for k, v in parse_qsl(p.query)}
    for k in ("company", "for", "tenant", "client", "organization"):
        if qs.get(k):
            labels.append(qs[k].lower())
    return [x for x in dict.fromkeys(label.replace("-", "").replace("_", "") for label in labels) if x]


def tenant_matches_company(url: str, company: str | None) -> bool:
    """The ATS tenant of `url` is this company's (name tokens in the tenant, or the curated Workday seeds)."""
    if not company or not url:
        return False
    if any(label_matches_company(label, company) for label in ats_tenant_labels(url)):
        return True
    host = _host(url)
    for slug in slug_candidates(company)[:4]:
        seed = WORKDAY_ALIASES.get(slug, slug)
        if seed in WORKDAY_SEEDS and WORKDAY_SEEDS[seed][0] == host:
            return True
    return False


def _employer_destination(posting: JobPosting, url: str) -> bool:
    """Corroborate a destination using its actual vendor routing fields, never arbitrary query text."""
    if not _safe_origin_url(url) or is_aggregator(url):
        return False
    ats, host = classify_ats(url), _host(url)
    if ats:
        tenant, _, _ = _identity(ats, url)
        if tenant and (label_matches_company(tenant.split(".")[0], posting.company) or
                       host_matches_website(tenant, posting.company_website)):
            return True
        if ats == "workday":
            return any(WORKDAY_SEEDS.get(WORKDAY_ALIASES.get(slug, slug), (None,))[0] == host
                       for slug in slug_candidates(posting.company, posting.company_website))
        return False
    if _under(host, "profils.org"):
        return label_matches_company(host.split(".")[0], posting.company)
    return bool(host_matches_website(host, posting.company_website) or host_matches_company(host, posting.company))


def _continuity_rejection(source: str, target: str) -> str | None:
    source_ats, target_ats = classify_ats(source), classify_ats(target)
    if source_ats and source_ats == target_ats:
        before_tenant, before_id, _ = _identity(source_ats, source)
        after_tenant, after_id, _ = _identity(target_ats, target)
        if before_tenant and after_tenant and before_tenant.lower() != after_tenant.lower():
            return "tenant_mismatch"
        normalize_id = workday_requisition if source_ats == "workday" else str.casefold
        if before_id and after_id and normalize_id(before_id) != normalize_id(after_id):
            return "requisition_mismatch"
    return None


_GREENHOUSE_ALIASES = {"boards.greenhouse.io", "job-boards.greenhouse.io"}


def _same_vendor_alias(source: str, target: str) -> bool:
    if {_host(source), _host(target)} != _GREENHOUSE_ALIASES:
        return False
    identity = _identity("greenhouse", source)
    return bool(all(identity[:2]) and identity == _identity("greenhouse", target))


def _redirect_rejection(source: str, target: str, posting: JobPosting | None) -> str | None:
    if not _safe_origin_url(target):
        return "unsafe_url"
    if urlparse(source).scheme == "https" and urlparse(target).scheme != "https":
        return "scheme_downgrade"
    if reason := _continuity_rejection(source, target):
        return reason
    if urlparse(source).hostname == urlparse(target).hostname:
        return None
    if {_host(source), _host(target)} == _GREENHOUSE_ALIASES:
        return None if _same_vendor_alias(source, target) else "unverified_redirect_tenant"
    if _under(_host(source), *_TRACKER_HOSTS, "equest.com", "grnh.se") and _under(
            _host(target), *_TRACKER_HOSTS, "equest.com", "grnh.se"):
        return None
    if posting and _employer_destination(posting, target):
        return None
    return "intermediate_board" if is_aggregator(target) else "unverified_redirect_tenant"


def looks_like_posting(url: str) -> bool:
    """A path/query that points at ONE posting (never an ATS board root or a homepage)."""
    try:
        p = urlparse(url)
    except ValueError:
        return False
    segs = [x for x in p.path.split("/") if x]
    if classify_ats(url) == "workday":
        return "job" in [x.lower() for x in segs]
    return len(segs) >= 2 or any(c.isdigit() for c in p.path) or bool(p.query)


def host_matches_website(host: str, website: str | None) -> bool:
    if not website or is_aggregator(website if "//" in website else "https://" + website):
        return False
    site_host = _host(website if "//" in website else "//" + website)
    return bool(site_host and host and registrable_domain(host) == registrable_domain(site_host))


def host_corroborated(url: str | None, company: str | None, website: str | None = None) -> str | None:
    """"website" / "name" when the URL's HOST proves it is the employer's own site, else None. Aggregators, trackers
    and the bare homepage never qualify (a posting URL needs a path or a query)."""
    if not url or not is_http_url(url) or is_aggregator(url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if not (parsed.path.strip("/") or parsed.query):
        return None
    host = _host(url)
    if host_matches_website(host, website):
        return "website"
    if host_matches_company(host, company):
        return "name"
    return None


def employer_verified(company: str | None, candidate: Candidate) -> bool:
    employer = candidate.employer if isinstance(candidate.employer, str) else ""
    if company_in_text(company, employer + " " + (candidate.description or "")):
        return True
    expected = " ".join(token for token in _company_tokens(company or "") if token not in _LEGAL | _GENERIC)
    actual = " ".join(token for token in _company_tokens(employer) if token not in _LEGAL | _GENERIC)
    return bool(expected and actual) and fuzz.ratio(expected, actual) >= 90


# --------------------------------------------------------------------------------------------
# HTML helpers
# --------------------------------------------------------------------------------------------

def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    try:
        tree = HTMLParser(html)
        for n in tree.css("script,style"):
            n.decompose()
        txt = tree.text(separator="\n")
    except Exception:
        txt = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", txt)).strip()


def _parse_date(s) -> datetime | None:
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        try:
            return datetime.fromtimestamp(s / 1000 if s > 1e11 else s, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(s).strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+00:00", s):
        s = s.replace(" ", "T", 1)
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _workday_posted(s: str | None) -> datetime | None:
    if not s:
        return None
    now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    sl = s.lower()
    if "today" in sl:
        return now
    if "yesterday" in sl:
        return now - timedelta(days=1)
    m = re.search(r"(\d+)(\+?)\s*days?", sl)
    if m:  # "30+ Days Ago" is a lower bound: use it as-is (older than any cutoff we apply)
        return now - timedelta(days=int(m.group(1)))
    return None


def jsonld_jobposting(html: str) -> dict | None:
    try:
        tree = HTMLParser(html)
    except Exception:
        return None
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text() or "")
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                t = d.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    clean = {key: value for key, value in d.items()
                             if key not in {"title", "description", "datePosted"} or isinstance(value, str)}
                    organization = clean.get("hiringOrganization")
                    if isinstance(organization, dict) and not isinstance(organization.get("name"), str):
                        clean.pop("hiringOrganization")
                    return clean
                if "@graph" in d:
                    stack.append(d["@graph"])
    return None


def _ld_location(ld: dict) -> str | None:
    if ld.get("jobLocationType") == "TELECOMMUTE":
        return "remote"
    loc = ld.get("jobLocation")
    if isinstance(loc, list):
        return ", ".join(filter(None, (_ld_location({"jobLocation": place}) for place in loc))) or None
    if isinstance(loc, dict):
        a = loc.get("address")
        if isinstance(a, dict):
            return ", ".join(x for x in (a.get("addressLocality"), a.get("addressRegion")) if isinstance(x, str) and x) or None
    return None


# --------------------------------------------------------------------------------------------
# Candidates & ATS board fetchers
# --------------------------------------------------------------------------------------------

@dataclass
class Candidate:
    url: str
    title: str
    ats: str
    location: str | None = None
    posted_at: datetime | None = None
    description: str | None = None
    employer: str | None = None
    evidence: OriginEvidence | None = None


@dataclass
class Match:
    cand: Candidate
    score: float
    conf: float
    via: str


@dataclass
class SearchHit:
    url: str
    title: str = ""
    snippet: str = ""
    provider: str = ""


def is_search_redirect(url: str | None) -> bool:
    """A search result given as the search engine's own redirect link (https://www.google.com/goto?url=<opaque token>):
    it names no page until the link is asked where it leads."""
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return False
    return ((parsed.hostname or "").lower() in ("google.com", "www.google.com") and parsed.path == "/goto"
            and "url=" in parsed.query)


class Pacer:
    """Min gap between two requests to the same host (we are a polite personal tool)."""

    def __init__(self, gap: float = 0.5):
        self.gap = gap
        self._last: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, url: str, gap: float | None = None) -> None:
        host = _host(url)
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            g = self.gap if gap is None else gap
            wait = g - (time.monotonic() - self._last.get(host, 0))
            if wait > 0:
                await asyncio.sleep(wait)
            self._last[host] = time.monotonic()


def parse_greenhouse(data: dict, slug: str) -> list[Candidate]:
    out = []
    for j in data.get("jobs", []):
        out.append(Candidate(
            url=clean_url(j.get("absolute_url") or f"https://job-boards.greenhouse.io/{slug}/jobs/{j.get('id')}"),
            title=j.get("title", ""), ats="greenhouse",
            location=(j.get("location") or {}).get("name"),
            posted_at=_parse_date(j.get("first_published")),
            description=_gh_content(j.get("content")),
        ))
    return out


def _gh_content(c: str | None) -> str | None:
    if not c:
        return None
    import html as _h
    return html_to_text(_h.unescape(c)) or None


def parse_lever(data: list, slug: str) -> list[Candidate]:
    out = []
    for j in data if isinstance(data, list) else []:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or []) or None
        out.append(Candidate(
            url=clean_url(j.get("hostedUrl") or ""), title=j.get("text", ""), ats="lever", location=loc,
            posted_at=_parse_date(j.get("createdAt")), description=j.get("descriptionPlain") or None,
            employer=j.get("company"),
        ))
    return out


def parse_ashby(data: dict, slug: str) -> list[Candidate]:
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or []]
        out.append(Candidate(
            url=clean_url(j.get("jobUrl") or ""), title=j.get("title", ""), ats="ashby",
            location="remote" if j.get("isRemote") else ", ".join(x for x in locs if x) or None, posted_at=_parse_date(j.get("publishedAt")),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")) or None,
            employer=(data.get("organization") or {}).get("name") if isinstance(data.get("organization"), dict) else data.get("organizationName"),
        ))
    return out


def parse_smartrecruiters(data: dict, slug: str) -> list[Candidate]:
    out = []
    for j in data.get("content", []):
        loc = (j.get("location") or {}).get("fullLocation") or (j.get("location") or {}).get("city")
        out.append(Candidate(
            url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}-" + re.sub(r"[^a-z0-9]+", "-", normalize_title(j.get("name", ""))).strip("-"),
            title=j.get("name", ""), ats="smartrecruiters", location=loc, posted_at=_parse_date(j.get("releasedDate")),
            employer=(j.get("company") or {}).get("name"),
        ))
    return out


def parse_workable(data: dict, slug: str) -> list[Candidate]:
    out = []
    for j in data.get("jobs", []):
        loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x) or None
        out.append(Candidate(
            url=clean_url(j.get("url") or j.get("shortlink") or ""), title=j.get("title", ""), ats="workable",
            location=loc, posted_at=_parse_date(j.get("published_on") or j.get("created_at")),
            description=html_to_text(j.get("description")) or None,
            employer=(data.get("account") or {}).get("name") if isinstance(data.get("account"), dict) else data.get("name"),
        ))
    return out


def parse_recruitee(data: dict, slug: str) -> list[Candidate]:
    out = []
    for j in data.get("offers", []):
        if j.get("status") not in (None, "published"):
            continue
        out.append(Candidate(
            url=clean_url(j.get("careers_url") or f"https://{slug}.recruitee.com/o/{j.get('slug')}"),
            title=j.get("title", ""), ats="recruitee", location=j.get("location"),
            posted_at=_parse_date(j.get("published_at") or j.get("created_at")),
            description=html_to_text(j.get("description")) or None,
            employer=(data.get("company") or {}).get("name") if isinstance(data.get("company"), dict) else data.get("company"),
        ))
    return out


def parse_teamtailor(html: str, host: str) -> list[Candidate]:
    out, seen = [], set()
    tree = HTMLParser(html)
    for a in tree.css('a[href*="/jobs/"]'):
        href = a.attributes.get("href") or ""
        if not re.search(r"/jobs/\d+", href):
            continue
        url = clean_url(urljoin(f"https://{host}/", href))
        if url in seen:
            continue
        seen.add(url)
        title = ((a.css_first("span") or a).text() or "").strip().split("\n")[0].strip()
        if title:
            out.append(Candidate(url=url, title=title, ats="teamtailor"))
    return out


# --------------------------------------------------------------------------------------------
# Disk cache
# --------------------------------------------------------------------------------------------

class DiskCache:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._boards_path = root / "_boards.json"
        try:
            self._boards: dict[str, dict] = json.loads(self._boards_path.read_text())
        except (OSError, ValueError):
            self._boards = {}

    @staticmethod
    def key(company: str | None, title: str, location: str | None, apply_url: str | None) -> str:
        loc = sorted(_loc_tokens(location))[:1]
        raw = "v7|" + "|".join([" ".join(t for t in _company_tokens(company or "") if t not in _LEGAL), normalize_title(title), "".join(loc), apply_url or ""])
        return hashlib.sha1(raw.encode()).hexdigest()[:20]

    def get(self, key: str) -> dict | None:
        try:
            d = json.loads((self.root / f"{key}.json").read_text())
        except (OSError, ValueError):
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(d["ts"])
        if age > (HIT_TTL if d.get("origin_url") else MISS_TTL):
            return None
        return d

    def put(self, key: str, data: dict) -> None:
        data = {**data, "ts": datetime.now(timezone.utc).isoformat()}
        tmp = self.root / f"{key}.json.tmp"
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False))
            tmp.replace(self.root / f"{key}.json")
        except OSError as e:
            log.debug("cache write failed: %s", e)

    def board_known_missing(self, key: str) -> bool:
        d = self._boards.get(key)
        if not d or d.get("found"):
            return False
        return datetime.now(timezone.utc) - datetime.fromisoformat(d["ts"]) < BOARD_MISS_TTL

    def board_result(self, key: str, found: bool) -> None:
        self._boards[key] = {"found": found, "ts": datetime.now(timezone.utc).isoformat()}
        try:
            self._boards_path.write_text(json.dumps(self._boards))
        except OSError:
            pass


class SearchCache:
    """Answers of the PAID search providers, per query, on disk: a re-run (new code, `use_cache=False`, a later run) re-checks
    the same results instead of buying them again. Empty answers are kept `SEARCH_EMPTY_TTL` only."""

    def __init__(self, root: Path, days: float):
        self.root = root
        self.ttl = timedelta(days=days)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def _path(self, query: str) -> Path:
        return self.root / (hashlib.sha1(("s1|" + query).encode()).hexdigest()[:24] + ".json")

    def get(self, query: str) -> list[SearchHit] | None:
        if self.ttl <= timedelta(0):
            return None
        try:
            d = json.loads(self._path(query).read_text())
            age = datetime.now(timezone.utc) - datetime.fromisoformat(d["ts"])
            hits = [SearchHit(h["url"], h.get("title") or "", h.get("snippet") or "", d.get("provider") or "")
                    for h in d.get("hits") or []]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return hits if age <= (self.ttl if hits else min(self.ttl, SEARCH_EMPTY_TTL)) else None

    def put(self, query: str, provider: str, hits: list[SearchHit]) -> None:
        data = {"ts": datetime.now(timezone.utc).isoformat(), "provider": provider,
                "hits": [{"url": h.url, "title": h.title, "snippet": h.snippet} for h in hits]}
        path = self._path(query)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False))
            tmp.replace(path)
        except OSError as e:
            log.debug("search cache write failed: %s", e)


class SearchBudget:
    """Paid web searches of ONE run (shared by every resolver of the run): a hard cap, counts per provider and one JSON
    line per paid call in <data_dir>/logs/search-usage.jsonl (provider, results, credits; never the query)."""

    def __init__(self, limit: int, usage_log: Path | None = None):
        self.limit = limit
        self.usage_log = usage_log
        self.calls: Counter[str] = Counter()
        self.cached = 0  # queries answered by SearchCache
        self.over_budget = 0  # paid queries refused because the run budget was spent
        self.over_job_cap = 0  # paid queries refused because the posting already spent its share

    @classmethod
    def for_settings(cls, settings) -> "SearchBudget":
        return cls(settings.search_paid_budget_per_run, settings.data_dir / "logs" / "search-usage.jsonl")

    @property
    def paid(self) -> int:
        return sum(self.calls[p] for p in PAID_CREDITS)

    @property
    def credits(self) -> int:
        return sum(self.calls[p] * c for p, c in PAID_CREDITS.items())

    def available(self) -> bool:
        return self.paid < self.limit

    def record(self, provider: str, results: int) -> None:
        self.calls[provider] += 1
        if self.usage_log is None:
            return
        try:
            self.usage_log.parent.mkdir(parents=True, exist_ok=True)
            with self.usage_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "provider": provider, "results": results,
                                    "credits": PAID_CREDITS.get(provider, 0)}) + "\n")
        except OSError as e:
            log.debug("search usage log failed: %s", e)

    def summary(self) -> dict[str, int]:
        return {"paid": self.paid, "credits": self.credits, **{p: self.calls[p] for p in PAID_CREDITS},
                "duckduckgo": self.calls["duckduckgo"], "cached": self.cached, "over_budget": self.over_budget,
                "over_job_cap": self.over_job_cap}

    def line(self) -> str:
        d = self.summary()
        return (f"recherche web : {d['paid']} requête(s) payante(s) (serper {d['serper']}, firecrawl {d['firecrawl']}, "
                f"~{d['credits']} crédits), {d['cached']} depuis le cache, {d['duckduckgo']} DuckDuckGo"
                + (f", {d['over_budget']} refusée(s) budget du lancement ({self.limit}) atteint" if d["over_budget"] else "")
                + (f", {d['over_job_cap']} au-delà du plafond par offre" if d["over_job_cap"] else ""))


# Paid queries the posting being resolved may still spend (a one-item list shared with the tasks it spawns); None = no cap.
_PAID_LEFT: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("origin_paid_left", default=None)


# --------------------------------------------------------------------------------------------
# Diagnostics (why did a posting get no origin?)
# --------------------------------------------------------------------------------------------

REASON_LABELS = {
    "below_threshold": "meilleur candidat sous le seuil de confiance",
    "redirect_aggregator": "la redirection aboutit sur un site d'annonces",
    "employer_not_corroborated": "site non relié à l'entreprise (hôte et page)",
    "location_mismatch": "lieu de l'annonce d'origine différent",
    "search_none_validated": "résultats de recherche, aucun validé",
    "search_failed": "moteur de recherche en échec ou bloqué",
    "search_no_results": "recherche web sans aucun résultat",
    "careers_not_found": "site carrières de l'entreprise introuvable",
    "http_blocked": "site inaccessible en HTTP (bloqué ou sans réponse)",
    "redirect_failed": "redirection impossible à suivre",
    "no_candidate": "aucun candidat trouvé (ATS, page carrières, recherche web)",
    "no_apply_url": "aucun lien de candidature capturé (et rien trouvé)",
}
# the outcome of the search steps (3-5) always outranks the plain fact that no apply_url was captured
_REASON_ORDER = ("below_threshold", "redirect_aggregator", "employer_not_corroborated", "location_mismatch",
                 "search_none_validated", "search_failed", "search_no_results", "careers_not_found", "http_blocked",
                 "redirect_failed", "no_candidate", "no_apply_url")


@dataclass
class Trace:
    """What happened while resolving ONE posting; filled through `note` / `note_best` / `tlog` / `tcand` (a ContextVar, so
    the Resolver methods keep their signatures). Company names, titles and hosts only."""
    notes: list[tuple[str, str]] = field(default_factory=list)
    best_url: str | None = None
    best_conf: float = 0.0
    via: str = ""
    lines: list[str] = field(default_factory=list)
    cands: dict[str, list[tuple[float, str]]] = field(default_factory=dict)  # step -> [(rank, text)] (top 3 kept)

    def main_reason(self, p: JobPosting) -> tuple[str, str]:
        codes = {c: d for c, d in reversed(self.notes)}
        if self.best_url and "below_threshold" not in codes:
            codes["below_threshold"] = f"{_host(self.best_url)} ({self.best_conf:.2f})"
        if not p.apply_url:
            codes.setdefault("no_apply_url", "")
        for code in _REASON_ORDER:
            if code in codes:
                return code, codes[code]
        return "no_candidate", ""

    def render(self) -> list[str]:
        out = list(self.lines)
        for step, items in self.cands.items():
            out.append(f"  candidats [{step}] (3 meilleurs) :")
            out += [f"    - {text}" for _, text in sorted(items, key=lambda x: -x[0])[:3]]
        return out


_TRACE: contextvars.ContextVar[Trace | None] = contextvars.ContextVar("origin_trace", default=None)


def note(code: str, detail: str = "") -> None:
    if (t := _TRACE.get()) is not None:
        t.notes.append((code, detail))


def tlog(text: str) -> None:
    if (t := _TRACE.get()) is not None:
        t.lines.append(text)


def tcand(step: str, url: str, title: str | None, tscore: float | None, loc: bool | None, conf: float | None, verdict: str) -> None:
    """Record a candidate considered at a ladder step (only the 3 best by confidence/score are kept)."""
    if (t := _TRACE.get()) is None:
        return
    text = (f"{_host(url)} | titre « {(title or '')[:60]} » | score titre {'-' if tscore is None else f'{tscore:.0f}'}"
            f" | lieu {'?' if loc is None else ('ok' if loc else 'différent')} | confiance {'-' if conf is None else f'{conf:.2f}'} | {verdict}")
    rank = (conf or 0.0) * 1000 + (tscore or 0.0)
    items = t.cands.setdefault(step, [])
    items.append((rank, text))
    items.sort(key=lambda x: -x[0])
    del items[3:]


def note_best(url: str | None, conf: float) -> None:
    if (t := _TRACE.get()) is not None and url and conf > t.best_conf:
        t.best_url, t.best_conf = url, conf


@dataclass
class Resolution:
    posting: JobPosting  # the resolved posting (origin fields filled or cleared)
    via: str = ""  # ladder step that hit: direct, direct_host, direct_param, direct_redirect, ats_api, careers_*, web_search
    reason: str = ""  # REASON_LABELS key when there is no origin
    detail: str = ""  # host / candidate (company-level data only)
    best_url: str | None = None
    best_conf: float = 0.0
    cached: bool = False
    trace: list[str] = field(default_factory=list)  # human-readable ladder trace (company/title/host only)

    @property
    def found(self) -> bool:
        return bool(self.posting.origin_url)


# --------------------------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------------------------

WORKDAY_SEEDS = {  # verified live: slug -> (host, site)
    "thales": ("thales.wd3.myworkdayjobs.com", "Careers"),
    "airbus": ("ag.wd3.myworkdayjobs.com", "Airbus"),
    "valeo": ("valeo.wd3.myworkdayjobs.com", "valeo_jobs"),
}
WORKDAY_ALIASES = {"airbushelicopters": "airbus", "airbus-helicopters": "airbus", "airbusprotect": "airbus",
                   "thalesgroup": "thales", "valeo-group": "valeo", "valeogroup": "valeo"}
_API_ATS = ("greenhouse", "lever", "lever_eu", "ashby", "smartrecruiters", "workable", "recruitee", "teamtailor")
_CAREER_RE = re.compile(r"carri[eè]res?|careers?|recrut|rejoin|nous-rejoindre|join[- ]?us|work[- ]with[- ]us|\bjobs?\b|emplois?|offres?[- ]d|postuler", re.I)
_CAREER_PATHS = ("/careers", "/carrieres", "/recrutement", "/nous-rejoindre", "/jobs", "/fr/carrieres", "/en/careers")


_FETCH_ISSUE: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("origin_fetch_issue", default=None)
_REQUEST_POSTING: contextvars.ContextVar[JobPosting | None] = contextvars.ContextVar("origin_request_posting", default=None)
REDIRECT_LIMIT = 8
REQUEST_DEADLINE = 20.0


def _retry_after(value: str) -> float:
    try:
        return max(0.0, int(value))
    except ValueError:
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


class Resolver:
    def __init__(self, ctx: SourceContext, *, cache: bool = True, search: bool = True, budget: SearchBudget | None = None):
        self.ctx = ctx
        self.cache = DiskCache(ctx.settings.cache_dir / "origin") if cache else None
        # The search cache stays on with cache=False: re-running the ladder must not buy the same searches again.
        self.search_cache = SearchCache(ctx.settings.cache_dir / "search", ctx.settings.search_cache_days)
        self.search_enabled = search
        self.budget = budget or SearchBudget.for_settings(ctx.settings)
        self.pacer = Pacer(0.5)
        self.client = ctx.http(timeout=20, follow_redirects=False, event_hooks={"request": [require_http_request]})
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._deferred_until: dict[str, float] = {}
        self._boards: dict[str, asyncio.Future] = {}
        self.sem = asyncio.Semaphore(CONCURRENCY)
        self.ddg_lock = asyncio.Lock()
        self.ddg_blocked = False
        self.redirect_sem = asyncio.Semaphore(SEARCH_REDIRECTS_IN_FLIGHT)
        self.redirects_blocked = False
        self.fc_lock = asyncio.Lock()
        self.fc_last = 0.0
        self._domains: dict[str, asyncio.Future] = {}

    async def aclose(self):
        await self.client.aclose()

    # ---- http ----
    async def _request(self, method: str, url: str, *, gap: float | None = None,
                       posting: JobPosting | None = None, deadline: float | None = None, **kw) -> httpx.Response | None:
        _FETCH_ISSUE.set(None)
        posting = posting or _REQUEST_POSTING.get()
        history = []
        visited = set()
        loop = asyncio.get_running_loop()
        deadline = deadline if deadline is not None else loop.time() + REQUEST_DEADLINE
        for _ in range(REDIRECT_LIMIT + 1):
            host = _host(url)
            if not _safe_origin_url(url) or url in visited:
                _FETCH_ISSUE.set(("unsafe_url" if not _safe_origin_url(url) else "redirect_loop", host))
                return None
            visited.add(url)
            try:
                if loop.time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    async with self._host_locks.setdefault(host, asyncio.Lock()):
                        if self._deferred_until.get(host, 0) > time.monotonic():
                            _FETCH_ISSUE.set(("host_cooldown", host))
                            return None
                        self._deferred_until.pop(host, None)
                        await self.pacer.wait(url, gap)
                        response = await self.client.request(method, url, follow_redirects=False, **kw)
                        if response.status_code == 429:
                            self._deferred_until[host] = time.monotonic() + max(60.0, _retry_after(response.headers.get("retry-after", "")))
            except (httpx.HTTPError, ValueError, TimeoutError) as error:
                _FETCH_ISSUE.set(("timeout" if isinstance(error, (httpx.TimeoutException, TimeoutError)) else "network_error", host))
                return None
            if not response.is_redirect or not response.headers.get("location") or method not in ("GET", "HEAD"):
                response.history = history
                return response
            try:
                target = urljoin(url, response.headers["location"])
            except ValueError:
                _FETCH_ISSUE.set(("unsafe_url", host))
                return None
            if reason := _redirect_rejection(url, target, posting):
                _FETCH_ISSUE.set((reason, _host(target)))
                return None
            for previous in history:
                if reason := _continuity_rejection(str(previous.url), target):
                    _FETCH_ISSUE.set((reason, _host(target)))
                    return None
            history.append(response)
            url = target
            kw.pop("params", None)
        _FETCH_ISSUE.set(("redirect_limit", _host(url)))
        return None

    async def _get(self, url: str, *, gap: float | None = None, **kw) -> httpx.Response | None:
        return await self._request("GET", url, gap=gap, **kw)

    async def _head(self, url: str, *, gap: float | None = None, **kw) -> httpx.Response | None:
        return await self._request("HEAD", url, gap=gap, **kw)

    async def _json(self, url: str, **kw):
        r = await self._get(url, headers={"Accept": "application/json"}, **kw)
        if r is None or r.status_code != 200:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    # ---- board fetch (memoized per run, negative-cached on disk) ----
    async def board_jobs(self, ref: BoardRef) -> list[Candidate] | None:
        if ref.key not in self._boards:
            self._boards[ref.key] = asyncio.ensure_future(self._fetch_board(ref))
        return await self._boards[ref.key]

    async def _fetch_board(self, ref: BoardRef) -> list[Candidate] | None:
        if self.cache and self.cache.board_known_missing(ref.key):
            return None
        s = ref.slug
        jobs: list[Candidate] | None = None
        try:
            if ref.ats == "greenhouse":
                d = await self._json(f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs?content=true")
                jobs = parse_greenhouse(d, s) if isinstance(d, dict) and "jobs" in d else None
                if jobs:
                    metadata = await self._json(f"https://boards-api.greenhouse.io/v1/boards/{s}")
                    for candidate in jobs:
                        candidate.employer = metadata.get("name") if isinstance(metadata, dict) else None
            elif ref.ats in ("lever", "lever_eu"):
                eu = ref.ats == "lever_eu" or ref.host == "eu"
                d = await self._json(f"https://api{'.eu' if eu else ''}.lever.co/v0/postings/{s}?mode=json")
                jobs = parse_lever(d, s) if isinstance(d, list) and d else None
            elif ref.ats == "ashby":
                d = await self._json(f"https://api.ashbyhq.com/posting-api/job-board/{s}")
                jobs = parse_ashby(d, s) if isinstance(d, dict) and d.get("jobs") else None
            elif ref.ats == "smartrecruiters":
                jobs = await self._fetch_smartrecruiters(s)
            elif ref.ats == "workable":
                d = await self._json(f"https://apply.workable.com/api/v1/widget/accounts/{s}")
                jobs = parse_workable(d, s) if isinstance(d, dict) and d.get("jobs") else None
            elif ref.ats == "recruitee":
                d = await self._json(f"https://{s}.recruitee.com/api/offers/")
                jobs = parse_recruitee(d, s) if isinstance(d, dict) and d.get("offers") else None
            elif ref.ats == "teamtailor":
                host = ref.host or f"{s}.teamtailor.com"
                r = await self._get(f"https://{host}/jobs")
                if r is not None and r.status_code == 200 and _host(str(r.url)) == host:
                    jobs = parse_teamtailor(r.text, host) or None
        except Exception as e:  # never let one board break the run
            log.debug("board %s failed: %s", ref.key, e)
            return None
        if self.cache:
            self.cache.board_result(ref.key, jobs is not None)
        return jobs

    async def _fetch_smartrecruiters(self, slug: str) -> list[Candidate] | None:
        out: list[Candidate] = []
        offset = 0
        while offset < 600:  # cap: huge boards (Bosch: 5000) are searched via q= instead
            d = await self._json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}")
            if not isinstance(d, dict) or not d.get("content"):
                break
            out += parse_smartrecruiters(d, slug)
            offset += 100
            if offset >= d.get("totalFound", 0):
                break
        return out or None

    async def search_smartrecruiters(self, slug: str, title: str) -> list[Candidate]:
        q = " ".join(normalize_title(title).split()[:6])
        d = await self._json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50&q={q}")
        return parse_smartrecruiters(d, slug) if isinstance(d, dict) else []

    async def search_workday(self, ref: BoardRef, title: str) -> list[Candidate]:
        assert ref.host and ref.site
        q = " ".join(normalize_title(title).split()[:6])
        d = None
        delay = 4.0
        for attempt in range(3):
            try:
                r = await self._request(
                    "POST", f"https://{ref.host}/wday/cxs/{ref.slug}/{ref.site}/jobs", gap=1.2,
                    json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": q},
                )
                if r is None or r.status_code == 429:
                    break
                if r.status_code == 200:
                    d = r.json()
                    break
                if r.status_code not in (500, 502, 503):
                    break
                ra = r.headers.get("retry-after", "")
                delay = min(float(ra), 30) if ra.replace(".", "").isdigit() else 4 * 2**attempt
            except (httpx.HTTPError, ValueError):
                delay = 2
            log.debug("workday %s throttled; sleeping %.0fs", ref.host, delay)
            await asyncio.sleep(delay)
        out = []
        for j in (d or {}).get("jobPostings", []):
            if not j.get("externalPath"):
                continue
            out.append(Candidate(
                url=f"https://{ref.host}/{ref.site}{j['externalPath']}", title=j.get("title", ""), ats="workday",
                location=j.get("locationsText"), posted_at=_workday_posted(j.get("postedOn")),
            ))
        return out

    # ---- matching ----
    def best_match(self, p: JobPosting, cands: list[Candidate], via: str, scale: float = 1.0) -> Match | None:
        best: Match | None = None
        for c in cands:
            if not is_http_url(c.url) or is_aggregator(c.url) or not c.title:
                continue
            sc = title_score(p.title, c.title)
            if sc < 85:
                if sc >= 60:
                    tcand(via, c.url, c.title, sc, None, None, "titre trop différent")
                continue
            loc = None if p.remote == "full" else location_match(p.location, c.location)
            if loc is False:
                tcand(via, c.url, c.title, sc, False, None, "lieu différent")
                continue
            conf = round(score_to_confidence(sc, loc) * scale, 3)
            if via != "ats_api" and host_corroborated(c.url, p.company, p.company_website):
                # the candidate sits on the employer's own domain: the discount for "might be someone else's page" is moot
                conf = max(conf, round(min(0.62 + (sc - 85) * 0.02, 0.9) - (0.0 if loc is not None else 0.02), 3))
            if via == "ats_api" and not employer_verified(p.company, c):
                conf = min(conf, 0.59)
            tcand(via, c.url, c.title, sc, loc, conf, "accepté" if conf >= MIN_CONFIDENCE else "confiance sous le seuil"
                  + (" (employeur non vérifié)" if via == "ats_api" and not employer_verified(p.company, c) else ""))
            if best is None or conf > best.conf:
                best = Match(c, sc, conf, via)
        return best

    # ---- step 3 ----
    async def probe_company(self, p: JobPosting, extra_slugs: list[str] = ()) -> Match | None:
        slugs = list(dict.fromkeys([*extra_slugs, *slug_candidates(p.company, p.company_website)]))
        if not slugs:
            return None
        best: Match | None = None
        for slug in slugs:
            refs = [BoardRef(a, slug) for a in _API_ATS]
            seed = WORKDAY_ALIASES.get(slug, slug)
            if seed in WORKDAY_SEEDS:
                host, site = WORKDAY_SEEDS[seed]
                tenant = host.split(".")[0]
                refs.append(BoardRef("workday", tenant, host, site))
            results = await asyncio.gather(*(self._search_ref(r, p) for r in refs))
            hit_board = False
            for found, cands in results:
                hit_board |= found and any(employer_verified(p.company, candidate) for candidate in cands)
                if cands and (m := self.best_match(p, cands, "ats_api")):
                    if best is None or m.conf > best.conf:
                        best = m
            if best and best.conf >= 0.85:
                break
            if hit_board:
                break  # the company's board exists under this slug: don't try sloppier slugs
        return best

    async def _search_ref(self, ref: BoardRef, p: JobPosting) -> tuple[bool, list[Candidate]]:
        if ref.ats == "workday":
            c = await self.search_workday(ref, search_title(p.title) or p.title)
            for cand in c:  # reached only through a curated seed derived from the company name: the tenant IS the employer
                cand.employer = cand.employer or p.company
            return bool(c), c
        jobs = await self.board_jobs(ref)
        if ref.ats == "smartrecruiters" and jobs is None:
            # board may be too large to list or q-only: try a targeted search
            c = await self.search_smartrecruiters(ref.slug, p.title)
            return bool(c), c
        if ref.ats == "smartrecruiters" and jobs and len(jobs) >= 600:
            jobs = await self.search_smartrecruiters(ref.slug, p.title)
        return jobs is not None, jobs or []

    # ---- step 4 ----
    async def discover_careers(self, p: JobPosting) -> Match | None:
        site = p.company_website
        if site and is_aggregator(site):
            site = None
        if not site:
            site = await self._guess_site(p)
        if not site:
            note("careers_not_found", "site de l'entreprise inconnu et introuvable par déduction")
            return None
        if "//" not in site:
            site = "https://" + site
        if not is_http_url(site):
            return None
        pages = await self._careers_pages(site, p.company, website=p.company_website)
        if not pages:
            note("careers_not_found", _host(site))
        tlog(f"  page carrières : {_host(site)} -> {len(pages)} page(s)")
        refs: list[BoardRef] = []
        best: Match | None = None
        for url in pages[:3]:
            if (ref := board_ref(url)) and not is_aggregator(url):
                if ref not in refs:
                    refs.append(ref)
            r = await self._get(url)
            if r is None or r.status_code >= 400:
                continue
            html = r.text
            if is_aggregator(str(r.url)) or not (host_matches_company(_host(str(r.url)), p.company) or host_matches_website(_host(str(r.url)), p.company_website)
                                                  or company_in_text(p.company, _host(str(r.url)) + " " + html_to_text(html), loose=True)):
                continue
            for u in _ats_urls(html, str(r.url)):
                if (ref := board_ref(u)) and ref not in refs:
                    refs.append(ref)
            if ld := jsonld_jobposting(html):  # the page itself is the posting
                if title_score(p.title, ld.get("title", "")) >= 90 and (p.remote == "full" or location_match(p.location, _ld_location(ld)) is not False):
                    return Match(Candidate(str(r.url), ld["title"], ats_or_site(str(r.url), html), location=_ld_location(ld),
                                           posted_at=_parse_date(ld.get("datePosted")), description=html_to_text(ld.get("description"))), 90, 0.8, "careers_page")
            m = self.best_match(p, _anchor_candidates(html, str(r.url)), "careers_anchor", 0.85)
            if m and (best is None or m.conf > best.conf):
                best = m
        for ref in refs[:3]:
            _, cands = await self._search_ref(ref, p)
            if cands and (m := self.best_match(p, cands, "careers_ats", 0.95)):
                if best is None or m.conf > best.conf:
                    best = m
        if best:
            best.cand.ats = classify_ats(best.cand.url) or "careers_site"
        return best

    async def _guess_site(self, p: JobPosting) -> str | None:
        for slug in slug_candidates(p.company)[:2]:
            for tld in ("com", "fr"):
                url = f"https://www.{slug}.{tld}"
                r = await self._get(url, gap=1.0, timeout=8)
                if r is not None and r.status_code < 400 and not is_aggregator(str(r.url)):
                    title = (HTMLParser(r.text[:100_000]).css_first("title") or None)
                    if title is not None and company_in_text(p.company, title.text() or "", loose=True):
                        return f"{r.url.scheme}://{r.url.host}"
        return None

    async def _careers_pages(self, site: str, company: str | None = None, website: str | None = None) -> list[str]:
        r = await self._get(site)
        if r is None or r.status_code >= 400 or is_aggregator(str(r.url)):
            if r is None or r.status_code in (401, 403, 429, 999):
                note("http_blocked", _host(site))
            return []
        if not (host_matches_company(_host(str(r.url)), company) or host_matches_website(_host(str(r.url)), website)
                or company_in_text(company, _host(str(r.url)) + " " + html_to_text(r.text), loose=True)):
            return []
        found: list[str] = []
        if r is not None and r.status_code < 400:
            base = str(r.url)
            for a in HTMLParser(r.text).css("a[href]"):
                href = a.attributes.get("href") or ""
                txt = (a.text() or "").strip()
                if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue
                u = urljoin(base, href)
                if is_aggregator(u):
                    continue
                if _CAREER_RE.search(urlparse(u).path) or (len(txt) < 40 and _CAREER_RE.search(txt)):
                    same = _host(u).split(".")[-2:] == _host(base).split(".")[-2:]
                    if same or classify_ats(u):
                        found.append(u.split("#")[0])
        if not found:
            root = f"{urlparse(site).scheme}://{urlparse(site).netloc}"
            for path in _CAREER_PATHS:
                rr = await self._get(root + path, gap=1.0)
                if rr is not None and rr.status_code < 400:
                    found.append(str(rr.url))
                    break
        # prefer ATS hosts, then shortest path
        found = list(dict.fromkeys(found))
        found.sort(key=lambda u: (0 if classify_ats(u) else 1, len(urlparse(u).path)))
        return found

    # ---- step 5 ----
    @staticmethod
    def _significant_words(title: str, n: int = 6) -> str:
        stop = {"de", "du", "la", "le", "les", "des", "et", "en", "d", "l", "pour", "au", "aux", "a", "un", "une", "of", "the", "and", "for"}
        words = [w for w in re.split(r"\s+", title) if w and re.sub(r"\W", "", w.lower()) not in stop]
        return " ".join(words[:n])

    def search_queries(self, p: JobPosting, domain: str | None = None) -> list[str]:
        """Most specific first: employer + short title (+ contract word), the employer's own domain (known or just found),
        known ATS hosts, a shortened unquoted variant (long quoted titles often return nothing), then the broad careers
        query. At most 5."""
        company = main_company_name(p.company)
        short = search_title(p.title)
        if not short:
            return []
        shorter = self._significant_words(short, 6)
        word = ""
        blob = f"{p.title} {p.contract_type.value if p.contract_type else ''}".lower()
        if "stage" in blob or "intern" in blob:
            word = "stage"
        elif "alternan" in blob or "apprenti" in blob:
            word = "alternance"
        queries: list[str] = []
        if company:
            queries.append(f'"{company}" "{short}"' + (f" {word}" if word else ""))
        if not domain and p.company_website and not is_aggregator(p.company_website):
            domain = registrable_domain(_host(p.company_website))
        if domain:
            queries.append(f'site:{domain} "{short}"')
            if shorter != short:
                queries.append(f"site:{domain} {shorter}")
        if company:
            queries.append(f'"{company}" "{short}" (site:myworkdayjobs.com OR site:smartrecruiters.com OR site:lever.co OR '
                           f'site:greenhouse.io OR site:welcomekit.co OR site:teamtailor.com OR site:recruitee.com OR site:successfactors.eu)')
            if shorter != short or not domain:
                queries.append(f"{company} {shorter}" + (f" {word}" if word else ""))
            queries.append(f'"{short}" "{company}" (carrieres OR careers OR jobs)')
        else:
            queries.append(f'"{short}" careers')
        return list(dict.fromkeys(queries))[:5]

    async def find_careers_domain(self, p: JobPosting) -> tuple[str | None, list[SearchHit]]:
        """Registrable domain of the employer's own site: `company_website` when known, else the first search result whose
        host is corroborated by the brand name."""
        if p.company_website and not is_aggregator(p.company_website):
            return registrable_domain(_host(p.company_website if "//" in p.company_website else "//" + p.company_website)), []
        brand = main_company_name(p.company)
        if not brand:
            return None, []
        if brand.lower() not in self._domains:
            self._domains[brand.lower()] = asyncio.ensure_future(self._find_domain(p, brand))
        return await self._domains[brand.lower()]

    async def _find_domain(self, p: JobPosting, brand: str) -> tuple[str | None, list[SearchHit]]:
        hits = await self._search_hits(f"{brand} carrières recrutement offres stage")
        for h in hits:
            host = _host(h.url)
            if host and not is_aggregator(h.url) and host_matches_company(host, p.company):
                return registrable_domain(host), hits
        return None, hits

    def evaluate_hit(self, p: JobPosting, hit: SearchHit) -> Match | None:
        """Accept a search result from its URL + title/snippet alone when the host is the employer's own domain or an ATS
        tenant that is the employer's, the URL points at one posting and the title matches. JS-only careers sites (Workday,
        SuccessFactors, Phenom...) return an empty shell to a plain fetch, so page validation can never work there."""
        url = clean_url(hit.url)
        step = "résultats web"
        if not is_http_url(url) or is_aggregator(url):
            return None
        ats = classify_ats(url)
        if ats and tenant_matches_company(url, p.company):
            kind, cap = "ats_tenant", 0.85
        elif host_corroborated(url, p.company, p.company_website):
            kind, cap = "host", 0.8
        else:
            tcand(step, url, hit.title, None, None, None, "hôte non relié à l'entreprise")
            return None
        if not looks_like_posting(url):
            tcand(step, url, hit.title, None, None, None, "pas une annonce précise")
            return None
        variants = [hit.title]
        variants += [x.strip() for x in re.split(r"\s+[|•·–—-]\s+|\s+:\s+", hit.title) if x.strip()]
        slug = [x for x in urlparse(url).path.split("/") if x]
        slug_text = re.sub(r"[-_]+", " ", re.sub(r"[_-](?:r|req|jr)?\d{3,}[a-z0-9-]*$", "", slug[-1], flags=re.I)) if slug else ""
        score = max((title_score(p.title, v) for v in variants if v), default=0.0)
        if slug_text:
            sl = core_title(normalize_title(slug_text))
            pt = core_title(normalize_title(p.title))
            if len(sl.split()) >= 3 and pt.startswith(sl):  # truncated slug of the same title
                score = max(score, 92.0)
            score = max(score, title_score(p.title, slug_text))
        if score < 85 and (refs := job_refs(p)):
            blob = f"{url} {hit.title} {hit.snippet}".lower()
            if any(ref in blob for ref in refs) and score >= 55:
                score = 90.0
        if score < 85:
            tcand(step, url, hit.title, score, None, None, "titre non concordant")
            return None
        loc_text = None
        if ats == "workday":
            segs = [x for x in urlparse(url).path.split("/") if x]
            if "job" in segs and segs.index("job") + 1 < len(segs) - 1:
                loc_text = re.sub(r"[-_]+", " ", segs[segs.index("job") + 1])
        loc = None if p.remote == "full" else location_match(p.location, loc_text)
        if loc is False:
            tcand(step, url, hit.title, score, False, None, "lieu différent")
            note("location_mismatch", _host(url))
            return None
        conf = round(min(0.62 + (score - 85) * 0.02, cap), 3)
        tcand(step, url, hit.title, score, loc, conf, f"accepté ({'tenant ATS' if kind == 'ats_tenant' else 'domaine employeur'})")
        return Match(Candidate(url, hit.title or p.title, ats or ats_or_site(url, None), location=loc_text), score, conf, "web_search")

    async def confirm_workday(self, p: JobPosting, m: Match) -> Match:
        """A Workday result: ask the tenant's public JSON API for the exact posting (canonical URL, posted date)."""
        ref = board_ref(m.cand.url)
        if not ref or ref.ats != "workday":
            return m
        try:
            cands = await self.search_workday(ref, search_title(p.title) or p.title)
        except Exception as e:  # noqa: BLE001
            tlog(f"  Workday API : erreur {type(e).__name__}")
            return m
        for c in cands:
            c.employer = p.company
        best = self.best_match(p, cands, "workday_api")
        tlog(f"  Workday API {ref.host}: {len(cands)} offre(s), " + (f"confirmé ({best.conf:.2f})" if best else "aucune concordance"))
        if best:
            return Match(best.cand, best.score, max(m.conf, best.conf), "web_search")
        return m

    async def web_search(self, p: JobPosting) -> Match | None:
        domain, discovery_hits = await self.find_careers_domain(p)
        if domain:
            tlog(f"  domaine de l'entreprise : {domain}")
        elif not p.company_website:
            note("careers_not_found", "aucun site de l'entreprise parmi les résultats de recherche")
        best: Match | None = None
        checked: set[str] = set()
        total_hits = 0
        validated_any = False

        async def consider(hit: SearchHit) -> Match | None:
            nonlocal best, validated_any
            u = clean_url(hit.url)
            if is_aggregator(u) or u in checked:
                return None
            checked.add(u)
            m = self.evaluate_hit(p, hit)
            if m:
                m = await self.confirm_workday(p, m)
            elif len(checked) <= 10:
                m = await self._validate_candidate(p, u)
                if m:
                    tcand("pages validées", u, m.cand.title, m.score, None, m.conf, "accepté" if m.conf >= MIN_CONFIDENCE else "confiance sous le seuil")
            if m:
                validated_any = True
                note_best(m.cand.url, m.conf)
                if best is None or m.conf > best.conf:
                    best = m
            return m

        for hit in discovery_hits:
            total_hits += 1
            await consider(hit)
            if best and best.conf >= 0.75:
                return best
        for q in self.search_queries(p, domain):
            hits = await self._search_hits(q)
            total_hits += len(hits)
            for hit in hits[:8]:
                await consider(hit)
                if best and best.conf >= 0.75:
                    return best
        if best is None or best.conf < MIN_CONFIDENCE:
            if total_hits == 0:
                if not any(c == "search_failed" for c, _ in (_TRACE.get().notes if _TRACE.get() else [])):
                    note("search_no_results", "aucun résultat sur toutes les requêtes")
            else:
                t = _TRACE.get()
                top = max((it for items in (t.cands.values() if t else []) for it in items), default=None, key=lambda x: x[0])
                note("search_none_validated", f"{total_hits} résultat(s)" + (f", meilleur : {top[1].split(' | ')[0]}" if top else ""))
        return best

    async def _search_urls(self, query: str) -> list[str]:
        return [h.url for h in await self._search_hits(query)]

    async def _unwrap_hits(self, hits: list[SearchHit]) -> tuple[list[SearchHit], bool]:
        """(results, every link was read). The providers give most results below the first ones as the search engine's
        own redirect link (`is_search_redirect`). Such a link is asked once where it leads (its Location, never followed
        further) and the result then stands for that page like any other: job boards are recognised as such, an
        employer's posting can be accepted from its address. A link that does not answer with a usable address names no
        page and is dropped. Once the search engine refuses (429 / 403), the remaining links of the run are dropped
        without being asked."""
        async def target(hit: SearchHit) -> SearchHit | None:
            if not is_search_redirect(hit.url):
                return hit
            if self.redirects_blocked:
                return None
            try:
                async with self.redirect_sem:
                    response = await self.client.get(hit.url, follow_redirects=False)
            except (httpx.HTTPError, ValueError):
                return None
            if response.status_code in (403, 429):
                self.redirects_blocked = True
                log.info("search redirect links refused (HTTP %s): dropped for the rest of this run", response.status_code)
                return None
            location = response.headers.get("location") or ""
            if not response.is_redirect or not _safe_origin_url(location) or is_search_redirect(location):
                return None
            return SearchHit(location, hit.title, hit.snippet, hit.provider)

        if not any(is_search_redirect(hit.url) for hit in hits):
            return hits, True
        read = await asyncio.gather(*(target(hit) for hit in hits))
        out: list[SearchHit] = []
        seen: set[str] = set()
        for hit in read:
            if hit is not None and hit.url not in seen:
                seen.add(hit.url)
                out.append(hit)
        tlog(f"    liens de redirection du moteur de recherche : {len(out)} page(s) sur {len(hits)} résultat(s)")
        return out, None not in read

    async def _search_hits(self, query: str) -> list[SearchHit]:
        """Cached paid answer, else ONE paid provider (Serper, Firecrawl when Serper is absent or errors) within the
        posting's share and the run budget, else DuckDuckGo. An empty paid answer falls through to DuckDuckGo without
        paying a second provider. The trace says which provider answered. Results given as the search engine's redirect
        link are replaced by the page they lead to (`_unwrap_hits`); the cache keeps the pages."""
        failures: list[str] = []
        answered = False
        cached = self.search_cache.get(query)
        if cached is not None:
            self.budget.cached += 1
            cached, _ = await self._unwrap_hits(cached)  # an answer stored before its links could be read
            tlog(f"  recherche [cache] {query[:90]!r} -> {len(cached)} résultat(s)")
            if cached:
                return cached
            answered = True
        providers = [(name, fn) for name, key, fn in (("serper", self.ctx.settings.serper_api_key, self._serper),
                                                      ("firecrawl", self.ctx.settings.firecrawl_api_key, self._firecrawl))
                     if key] if cached is None else []
        left = _PAID_LEFT.get()
        if providers and left is not None and left[0] <= 0:
            self.budget.over_job_cap += 1
            tlog("  recherche payante : part de l'offre épuisée, DuckDuckGo seulement")
            providers = []
        elif providers and not self.budget.available():
            self.budget.over_budget += 1
            failures.append(f"budget de recherche payante épuisé ({self.budget.limit} requêtes)")
            tlog(f"  recherche payante : budget du lancement épuisé ({self.budget.limit}), DuckDuckGo seulement")
            providers = []
        for name, fn in providers:
            try:
                hits = await fn(query)
            except Exception as e:  # noqa: BLE001
                failures.append(f"{name} : {type(e).__name__}")
                tlog(f"  recherche [{name}] erreur {type(e).__name__} : repli sur le fournisseur suivant")
                log.info("%s search failed (%s); falling back", name, e)
                continue
            answered = True
            if left is not None:
                left[0] -= 1
            self.budget.record(name, len(hits))
            received = hits
            hits, complete = await self._unwrap_hits(hits)
            # an answer whose links could not all be read is stored as received: a later run asks them again
            self.search_cache.put(query, name, hits if complete else received)
            tlog(f"  recherche [{name}] {query[:90]!r} -> {len(hits)} résultat(s)")
            if hits:
                return hits
            tlog(f"    {name} sans résultat : repli sur DuckDuckGo")
            break
        html = None
        if self.ddg_blocked:
            failures.append("duckduckgo bloqué pour ce lancement")
        else:
            async with self.ddg_lock:  # one DDG query at a time, ~3s apart
                if self.ddg_blocked:
                    failures.append("duckduckgo bloqué pour ce lancement")
                else:
                    q = query + " -site:linkedin.com -site:indeed.com -site:glassdoor.com -site:glassdoor.fr -site:indeed.fr"
                    url = "https://html.duckduckgo.com/html/?" + urlencode({"q": q, "kl": "fr-fr"})
                    r = await self._get(url, gap=3.0)
                    html = r.text if r is not None and r.status_code == 200 else None
                    if html is None and r is not None and r.status_code in (202, 403, 429):
                        html = await self._ddg_via_browser(url)
                        if html is None:
                            log.info("DuckDuckGo is challenging us (HTTP %s); web-search fallback disabled for this run", r.status_code)
                            self.ddg_blocked = True
                            failures.append(f"duckduckgo bloqué (HTTP {r.status_code})")
                    elif html is None:
                        failures.append("duckduckgo sans réponse" if r is None else f"duckduckgo HTTP {r.status_code}")
        out: list[SearchHit] = []
        if html:
            answered = True
            tree = HTMLParser(html)
            blocks = tree.css("div.result") or tree.css("a.result__a")
            for blk in blocks:
                a = blk if blk.tag == "a" else blk.css_first("a.result__a")
                if a is None:
                    continue
                href = a.attributes.get("href") or ""
                if "uddg=" in href:
                    href = dict(parse_qsl(urlparse(href).query)).get("uddg", "")
                if href.startswith("http"):
                    sn = None if blk.tag == "a" else blk.css_first(".result__snippet")
                    out.append(SearchHit(href, (a.text() or "").strip(), (sn.text() or "").strip() if sn else "", "duckduckgo"))
            self.budget.calls["duckduckgo"] += 1
            tlog(f"  recherche [duckduckgo] {query[:90]!r} -> {len(out)} résultat(s)")
        if not answered and failures:
            note("search_failed", "; ".join(failures))
            tlog("  recherche en échec : " + "; ".join(failures))
        return out

    async def _serper(self, query: str) -> list[SearchHit]:
        r = await self.client.post(SERPER_URL, json={"q": query + SEARCH_EXCLUDES, "gl": "fr", "hl": "fr", "num": 10},
                                   headers={"X-API-KEY": self.ctx.settings.serper_api_key or "", "Content-Type": "application/json"})
        r.raise_for_status()
        out = []
        for o in (r.json() or {}).get("organic") or []:
            if isinstance(o, dict) and o.get("link"):
                out.append(SearchHit(o["link"], o.get("title") or "", o.get("snippet") or "", "serper"))
        return out[:8]

    async def _firecrawl(self, query: str) -> list[SearchHit]:
        key = self.ctx.settings.firecrawl_api_key
        from firecrawl import Firecrawl

        def run():
            res = Firecrawl(api_key=key).search(
                query + SEARCH_EXCLUDES,
                limit=8, country="FR", exclude_domains=["linkedin.com", "indeed.com", "indeed.fr", "glassdoor.com", "glassdoor.fr"],
            )
            web = getattr(res, "web", None) or []
            out = []
            for w in web:
                get = (lambda k, w=w: w.get(k) if isinstance(w, dict) else getattr(w, k, None))
                if get("url"):
                    out.append(SearchHit(get("url"), get("title") or "", get("description") or get("snippet") or "", "firecrawl"))
            return out

        # One Firecrawl search at a time, spaced out, and a rate-limit answer is waited out instead of giving up:
        # a burst of parallel postings used to exhaust the per-minute quota and lose the whole search step.
        for attempt in range(FIRECRAWL_RETRIES + 1):
            async with self.fc_lock:
                wait = FIRECRAWL_GAP_S - (time.monotonic() - self.fc_last)
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    return await asyncio.to_thread(run)
                except Exception as e:  # noqa: BLE001
                    if "ratelimit" not in type(e).__name__.lower() or attempt == FIRECRAWL_RETRIES:
                        raise
                    tlog(f"  recherche [firecrawl] limite de débit : nouvelle tentative dans {FIRECRAWL_BACKOFF_S * (attempt + 1):.0f} s")
                    self.fc_last = time.monotonic()
                    await asyncio.sleep(FIRECRAWL_BACKOFF_S * (attempt + 1))
                finally:
                    self.fc_last = time.monotonic()
        return []

    async def _ddg_via_browser(self, url: str) -> str | None:
        if self.ctx.browser is None or not is_http_url(url):
            return None
        try:
            async with self.ctx.browser.page(self.ctx.profile_id, "origin") as page:
                await self.ctx.browser.goto(page, url)
                html = await page.content()
                return html if "result__a" in html else None
        except Exception as e:
            log.debug("ddg browser failed: %s", e)
            return None

    async def _validate_candidate(self, p: JobPosting, url: str) -> Match | None:
        r = await self._get(url, gap=1.0, posting=p)
        if r is None or r.status_code >= 400:
            note("http_blocked", _host(url))
            return None
        html, final = r.text, clean_url(str(r.url))
        if is_aggregator(final):
            note("redirect_aggregator", _host(final))
            return None
        ld = jsonld_jobposting(html)
        tree = HTMLParser(html[:600_000])
        titles = [ld["title"]] if ld and ld.get("title") else []
        titles += [(n.text() or "").strip() for n in tree.css("h1")[:2]]
        if t := tree.css_first("title"):
            titles.append((t.text() or "").strip())
        score = max((title_score(p.title, t) for t in titles if t), default=0)
        page_text = html_to_text(html)
        if score < 85 and (refs := job_refs(p)):
            haystack = (final + " " + html[:300_000]).lower()
            if any(ref in haystack for ref in refs) and score >= 55:
                score = 90.0  # same job reference number on the page: the title only differs by wording
        if score < 85:
            return None
        body = " ".join(titles) + " " + (ld.get("hiringOrganization", {}).get("name", "") if ld and isinstance(ld.get("hiringOrganization"), dict) else "") + " " + _host(final) + " " + page_text[:3000]
        corroborated = host_corroborated(final, p.company, p.company_website)
        if not (corroborated or company_in_text(p.company, body, loose=True)):
            note("employer_not_corroborated", _host(final))
            return None
        evidence = _page_evidence(final, html, posting=p)
        if evidence.state != "resolved" and not (titles and evidence.state == "unresolved" and not evidence.frontend):
            return None
        ats = evidence.ats or "careers_site"
        if not evidence.ats:
            evidence = OriginEvidence("resolved", 0.75, ats, posting_url=final)
        loc = None if p.remote == "full" else location_match(p.location, _ld_location(ld) if ld else None)
        if loc is False:
            note("location_mismatch", _host(final))
            return None
        conf = round(score_to_confidence(score, None if loc is None else loc) * (0.85 if ats != "careers_site" else 0.78), 3)
        if corroborated:
            conf = max(conf, round(min(0.62 + (score - 85) * 0.02, 0.88), 3))
        return Match(Candidate(final, titles[0] or p.title, ats, posted_at=_parse_date(ld.get("datePosted")) if ld else None,
                               description=html_to_text(ld.get("description")) if ld else None, evidence=evidence), score, conf, "web_search")

    # ---- step 1 ----
    async def direct(self, p: JobPosting) -> tuple[str, str] | None:
        """Returns (final_url, via) when an apply/posting URL leads off-aggregator.

        An URL on the employer's own domain (same registrable domain as `company_website`, or company name tokens in
        the domain) is accepted by its HOST alone ("direct_host"): careers sites that block plain HTTP must not make us
        lose a perfectly good apply link. Other unknown hosts still need the page to name the employer.

        An apply URL that LinkedIn gave as the "apply on company website" target (`raw["apply_source"] == "linkedin_offsite"`)
        is the employer's own choice of destination: after following trackers it is taken as is ("linkedin_offsite"),
        whatever its host (ATS tenants rarely carry the company name). Aggregators, trackers that cannot be followed,
        LinkedIn itself and bare homepages are still refused."""
        if (p.raw or {}).get("apply_source") == "linkedin_offsite" and _safe_origin_url(p.apply_url):
            final = p.apply_url
            if is_aggregator(final):
                embedded = embedded_target(final)
                final = embedded if embedded and not _redirect_rejection(final, embedded, p) else await self.follow(final, posting=p)
                if final and is_aggregator(final):
                    final = None
            if final and _safe_origin_url(final) and not is_aggregator(final):
                parsed = urlparse(final)
                if parsed.path.strip("/") or parsed.query:
                    return clean_url(final), "linkedin_offsite"
            note("redirect_aggregator", _host(p.apply_url))
        for u in (p.apply_url, p.url):
            if _safe_origin_url(u) and not is_aggregator(u):
                if classify_ats(u):
                    return clean_url(u), "direct"
                if host_corroborated(u, p.company, p.company_website):
                    return clean_url(u), "direct_host"
                if match := await self._validate_candidate(p, u):
                    return match.cand.url, "direct"
                note("employer_not_corroborated", _host(u))
        for u in (p.apply_url, p.url):
            if _safe_origin_url(u) and is_aggregator(u) and (t := embedded_target(u)) and not _redirect_rejection(u, t, p):
                if classify_ats(t):
                    return clean_url(t), "direct_param"
                if host_corroborated(t, p.company, p.company_website):
                    return clean_url(t), "direct_host"
                if match := await self._validate_candidate(p, t):
                    return match.cand.url, "direct_param"
        for u in dict.fromkeys((p.apply_url, p.url if _under(_host(p.url), "equest.com", "grnh.se") else None)):
            if not _safe_origin_url(u) or p.apply_method in ("easy_apply", "platform") and not is_redirector(u):
                continue
            if final := await self.follow(u, posting=p):
                if classify_ats(final):
                    return clean_url(final), "direct_redirect"
                if host_corroborated(final, p.company, p.company_website):
                    return clean_url(final), "direct_host"
                if match := await self._validate_candidate(p, final):
                    return match.cand.url, "direct_redirect"
                note("employer_not_corroborated", _host(final))
        return None

    _BLOCKED = (401, 403, 405, 429, 999)
    _APPLY_ANCHOR = re.compile(r"postuler|apply|voir l.?offre|consulter l.?(?:offre|annonce)|continuer|acc[eé]der|site de l.?entreprise", re.I)

    def _interstitial_target(self, response: httpx.Response, posting: JobPosting | None) -> str | None:
        if response.status_code != 200 or not is_aggregator(str(response.url)):
            return None
        final, body = str(response.url), response.text[:200_000]
        match = (re.search(r"http-equiv=[\"']refresh[\"'][^>]*url=([^\"'>]+)", body, re.I)
                 or re.search(r"location(?:\.href)?\s*=\s*[\"'](https?://[^\"']+)", body)
                 or re.search(r"location\.replace\(\s*[\"'](https?://[^\"']+)", body))
        targets = [match[1].strip()] if match else [node.attributes.get("href") or ""
                    for node in HTMLParser(body).css("a[href]") if self._APPLY_ANCHOR.search(node.text() or "")]
        for value in targets:
            try:
                target = urljoin(final, value)
            except ValueError:
                continue
            if target != final and not _redirect_rejection(final, target, posting):
                return target
        return None

    async def follow(self, url: str, *, posting: JobPosting | None = None) -> str | None:
        """Resolve a tracker without browser navigation or unvalidated hops."""
        for fetch in (self._head, self._get):
            response = await fetch(url, gap=1.5, posting=posting)
            if response is None:
                if issue := _FETCH_ISSUE.get():
                    reason, host = issue
                    note("redirect_aggregator" if reason == "intermediate_board" else "redirect_failed", host)
                    if reason not in ("timeout", "network_error"):
                        return None
                continue
            final = str(response.url)
            if not is_aggregator(final):
                return final
            if fetch == self._get and (target := self._interstitial_target(response, posting)):
                return target if not is_aggregator(target) else None
            if response.status_code == 429:
                break
        note("redirect_aggregator", _host(url))
        return None

    async def enrich_from_page(self, url: str) -> Candidate | None:
        """Cheap: fetch origin page for JSON-LD date/description (Workday: its public cxs detail JSON)."""
        if not is_http_url(url):
            return None
        if (ref := board_ref(url)) and ref.ats == "workday":
            m = re.match(rf"https://{re.escape(ref.host)}/{re.escape(ref.site)}(/job/.+)$", url.split("?")[0])
            if not m:
                return None
            d = await self._json(f"https://{ref.host}/wday/cxs/{ref.slug}/{ref.site}{m.group(1)}")
            info = (d or {}).get("jobPostingInfo") or {}
            if not info:
                return None
            return Candidate(url, info.get("title", ""), "workday", location=info.get("location"),
                             posted_at=_parse_date(info.get("startDate")), description=html_to_text(info.get("jobDescription")) or None)
        r = await self._get(url, gap=1.0)
        if r is None or r.status_code >= 400:
            return None
        ld = jsonld_jobposting(r.text)
        if not ld:
            return None
        return Candidate(url, ld.get("title", ""), ats_or_site(url, r.text), location=_ld_location(ld),
                         posted_at=_parse_date(ld.get("datePosted")), description=html_to_text(ld.get("description")) or None)

    async def inspect_posting(self, p: JobPosting, url: str) -> Candidate:
        try:
            return await self._inspect_posting(p, url)
        except Exception:
            return Candidate(url, "", "", evidence=OriginEvidence(posting_url=url, reason="candidate_error"))

    async def _inspect_posting(self, p: JobPosting, url: str) -> Candidate:
        """Classify a landing page using GET only; do not visit application forms."""
        _FETCH_ISSUE.set(None)
        deadline = asyncio.get_running_loop().time() + REQUEST_DEADLINE
        response = await self._get(url, gap=1.0, posting=p, deadline=deadline)
        if response is not None and (target := self._interstitial_target(response, p)):
            first = response
            response = await self._get(target, gap=1.0, posting=p, deadline=deadline)
            if response is not None:
                response.history = [*first.history, first, *response.history]
        if response is None:
            reason, host = _FETCH_ISSUE.get() or ("network_error", _host(url))
            state = {"host_cooldown": "deferred", "intermediate_board": "intermediate_board"}.get(reason, "unresolved")
            location = clean_url(url) if _safe_origin_url(url) and host == _host(url) else (f"https://{host}/" if host else None)
            return Candidate(url, "", "", evidence=OriginEvidence(state=state, posting_url=location, reason=reason))
        final = clean_url(str(response.url))
        if not _safe_origin_url(final):
            return Candidate(url, "", "", evidence=OriginEvidence(reason="unsafe_url"))
        evidence = _page_evidence(final, response.text, response.status_code, posting=p)
        ld = jsonld_jobposting(response.text) or {}
        title = ld.get("title") or ""
        if response.status_code == 200 and (evidence.state == "unresolved" or evidence.ats == "careers_site") and not evidence.frontend:
            redirect_chain = [url, *(str(hop.url) for hop in response.history)]
            gh_id = dict(parse_qsl(urlparse(final).query)).get("gh_jid", "")
            if any(_under(_host(hop), "grnh.se") for hop in redirect_chain) and re.fullmatch(r"\d+", gh_id):
                tenant = registrable_domain(_host(final)).split(".")[0]
                if re.fullmatch(r"[a-z0-9-]+", tenant):
                    board = await self._json(f"https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs/{gh_id}")
                    if isinstance(board, dict) and str(board.get("id")) == gh_id and isinstance(board.get("title"), str) and title_score(p.title, board["title"]) >= 85:
                        evidence = OriginEvidence("resolved", 0.98, "greenhouse", posting_url=final, tenant=tenant, requisition_id=gh_id)
                        title = title or board["title"]
        if evidence.state == "resolved":
            if not title:
                tree = HTMLParser(response.text[:600_000])
                heading = tree.css_first("main h1, article h1, h1")
                title = heading.text().strip() if heading else ""
            initial_ats = classify_ats(url)
            initial_req = _identity(initial_ats, url)[1] if initial_ats else None
            final_req = _identity(initial_ats, final)[1] if initial_ats else None
            if (initial_ats == evidence.ats and initial_req and final_req and initial_req.lower() != final_req.lower() or
                    title and title_score(p.title, title) < 85 or
                    _host(final) != _host(url) and not (_same_vendor_alias(url, final) or host_corroborated(final, p.company, p.company_website) or
                    tenant_matches_company(final, p.company) or title and
                    company_in_text(p.company, html_to_text(response.text)[:3000], loose=True))):
                evidence = OriginEvidence(posting_url=final, frontend=evidence.frontend, reason="posting_mismatch")
        return Candidate(final, title, evidence.ats or "", location=_ld_location(ld),
                         posted_at=_parse_date(ld.get("datePosted")), description=html_to_text(ld.get("description")) or None,
                         evidence=evidence)


def _ats_urls(html: str, base: str) -> list[str]:
    urls = []
    try:
        tree = HTMLParser(html)
    except Exception:
        return urls
    for sel, attr in (("a[href]", "href"), ("iframe[src]", "src"), ("script[src]", "src"), ("link[href]", "href")):
        for n in tree.css(sel):
            v = n.attributes.get(attr)
            if v:
                u = urljoin(base, v)
                if classify_ats(u):
                    urls.append(u)
    for m in re.finditer(r"https?://[\w.-]+\.(?:greenhouse\.io|lever\.co|ashbyhq\.com|smartrecruiters\.com|workable\.com|recruitee\.com|teamtailor\.com|myworkdayjobs\.com)/[^\s\"'<>\\)]*", html):
        urls.append(m.group(0))
    return list(dict.fromkeys(urls))


def _anchor_candidates(html: str, base: str) -> list[Candidate]:
    out = []
    for a in HTMLParser(html).css("a[href]"):
        txt = re.sub(r"\s+", " ", a.text() or "").strip()
        if 8 <= len(txt) <= 160:
            u = clean_url(urljoin(base, a.attributes.get("href") or ""))
            if u.startswith("http") and not is_aggregator(u):
                out.append(Candidate(u, txt, ats_or_site(u)))
    return out


# --------------------------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------------------------

def _apply(p: JobPosting, url: str | None, ats: str | None, conf: float, extra: Candidate | None) -> JobPosting:
    upd: dict = {}
    if _safe_origin_url(url) and not is_aggregator(url) and conf >= MIN_CONFIDENCE:
        upd.update(origin_url=url, origin_ats=ats, origin_confidence=conf)
    if extra:
        published = extra.posted_at.replace(tzinfo=extra.posted_at.tzinfo or timezone.utc).astimezone(timezone.utc) if extra.posted_at else None
        if published and "origin_url" in upd:
            upd["origin_posted_at"] = published
        if not p.description and extra.description:
            upd["description"] = extra.description
        if extra.evidence:
            upd["origin_resolution"] = _resolution_data(extra.evidence)
    if "origin_url" in upd and "origin_resolution" not in upd and ats:
        tenant, req, site = _identity(ats, url)
        if ats == "successfactors" and not _employer_destination(p, url):
            tenant = None
        upd["origin_resolution"] = _resolution_data(OriginEvidence("resolved", conf, ats, posting_url=url, tenant=tenant,
                                                                  requisition_id=req, site=site))
    return p.model_copy(update=upd)


def _same_posting_address(asked: str, reached: str) -> bool:
    """The address reached is the one asked for, or a redirect that kept the posting: every number of the address asked
    for (its posting number) is still in the address reached. A redirect that drops them leads to another page."""
    if clean_url(asked).rstrip("/") == clean_url(reached).rstrip("/"):
        return True
    parsed = urlparse(asked)
    numbers = re.findall(r"\d{2,}", f"{parsed.path}?{parsed.query}")
    return bool(numbers) and all(number in reached for number in numbers)


def _employer_page_unread(p: JobPosting, asked: str, page: Candidate) -> bool:
    """The apply link a job board gave (`asked`) landed on the employer's own site (its host carries the employer's name,
    or is the site the board names for it), at an address that points at one posting, and the page answered but shows
    nothing to a plain fetch: such career sites draw the posting in the browser. The application's browser reads what
    this fetch cannot, and the data can only go to the employer: the link is kept rather than thrown away. A page that
    says the posting is closed, a redirect to another site or to another posting, a refusal or an anti-robot wall are
    still not accepted."""
    evidence = page.evidence
    return bool(evidence and evidence.state == "unresolved" and evidence.reason in ("no_posting_evidence", "no_verified_apply_target")
                and _safe_origin_url(page.url) and not is_aggregator(page.url) and looks_like_posting(page.url)
                and _same_posting_address(asked, page.url)
                and host_corroborated(page.url, p.company, p.company_website))


async def _resolve_one(r: Resolver, p: JobPosting, *, use_cache: bool = True) -> JobPosting:
    return (await _resolve_traced(r, p, use_cache=use_cache)).posting


async def _resolve_traced(r: Resolver, p: JobPosting, *, use_cache: bool = True) -> Resolution:
    p = p.model_copy(update={"origin_url": None, "origin_ats": None, "origin_confidence": None, "origin_resolution": None})
    key = DiskCache.key(p.company, p.title, p.location, json.dumps([p.url, p.apply_url, p.company_website, p.remote]))
    if use_cache and r.cache and (hit := r.cache.get(key)):
        cached_resolution = {key: value for key, value in (hit.get("origin_resolution") or {}).items()
                             if key not in {"submit_ats", "requisition", "canonical_ok"}}
        evidence = OriginEvidence(**cached_resolution) if cached_resolution else None
        extra = Candidate(hit.get("origin_url") or "", p.title, hit["origin_ats"] or "", posted_at=_parse_date(hit.get("posted_at")),
                          description=hit.get("description"), evidence=evidence) if hit.get("origin_url") or evidence else None
        out = _apply(p, hit.get("origin_url"), hit.get("origin_ats"), hit.get("origin_confidence") or 0.0, extra)
        if hit.get("origin_lead"):
            out = out.model_copy(update={"origin_lead": hit["origin_lead"]})
        res = Resolution(out, via=hit.get("via") or "", cached=True)
        if not out.origin_url:
            res.reason, res.detail = Trace().main_reason(p)
            if evidence:
                res.reason = evidence.state
        return res

    trace = Trace()
    token = _TRACE.set(trace)
    request_token = _REQUEST_POSTING.set(p)
    paid_token = _PAID_LEFT.set([max(0, r.ctx.settings.search_paid_per_job)])
    search_deferred = False
    url = ats = None
    conf, extra, via = 0.0, None, ""
    lead = ({"url": clean_url(p.apply_url), "state": "unverified", "reason": "linkedin_offsite"}
            if (p.raw or {}).get("apply_source") == "linkedin_offsite" and _safe_origin_url(p.apply_url) else None)

    def take(u: str, a: str, c: float, e: Candidate | None, v: str):
        nonlocal url, ats, conf, extra, via
        if not _safe_origin_url(u) or is_aggregator(u):
            return
        if e and p.remote != "full" and location_match(p.location, e.location) is False:
            note("location_mismatch", _host(u))
            return
        url, ats, conf, extra, via = u, a, c, e, v

    def below(m: Match) -> None:
        note_best(m.cand.url, m.conf)
        log.info("origin guess below threshold for %r @ %r: %s (%.2f)", p.title, p.company, m.cand.url, m.conf)

    tlog(f"{p.company or '?'} | {p.title[:70]} | apply_url : {_host(p.apply_url) if p.apply_url else 'aucun'}"
         f"{' (site entreprise connu : ' + _host(p.company_website) + ')' if p.company_website else ''}")
    try:
        d = await r.direct(p)
        tlog("étape 1-2 (lien direct) : " + (f"{_host(d[0])} [{d[1]}]" if d else "rien"))
        if d:  # steps 1-2
            u, v = d
            tracker = next((link for link in (p.apply_url, p.url) if link and _under(_host(link), "grnh.se", "equest.com")), None)
            page = await r.inspect_posting(p, tracker or u)
            if _employer_page_unread(p, tracker or u, page):
                tlog(f"  page du site de l'entreprise illisible sans navigateur : lien conservé ({_host(page.url)})")
                page.ats = "careers_site"
                page.evidence = OriginEvidence("resolved", MIN_CONFIDENCE, "careers_site", frontend=page.evidence.frontend,
                                               posting_url=page.url)
                take(page.url, page.ats, MIN_CONFIDENCE, page, v)
            elif page.evidence.state != "resolved":
                extra = page
                if v == "linkedin_offsite":
                    lead_url = clean_url(page.url) if _safe_origin_url(page.url) and not is_aggregator(page.url) else u
                    lead = {"url": lead_url, "state": "unverified", "reason": page.evidence.reason or page.evidence.state}
            else:
                take(page.url, page.ats, 0.9 if v == "linkedin_offsite" else page.evidence.confidence, page, v)
        elif _under(_host(p.apply_url or p.url), "equest.com", "grnh.se"):
            page = await r.inspect_posting(p, p.apply_url or p.url)
            if page.evidence.state != "resolved":
                extra = page
                if lead:
                    lead["reason"] = page.evidence.reason or page.evidence.state
            elif host_corroborated(page.url, p.company, p.company_website) or tenant_matches_company(page.url, p.company):
                take(page.url, page.ats, page.evidence.confidence, page, "direct_redirect")
        if url is None and (extra is None or lead):  # step 3
            m = await r.probe_company(p)
            tlog("étape 3 (sondes ATS, slugs " + ", ".join(slug_candidates(p.company, p.company_website)[:4]) + ") : "
                 + (f"{_host(m.cand.url)} {m.conf:.2f}" if m else "rien"))
            if m and m.conf >= MIN_CONFIDENCE:
                take(m.cand.url, m.cand.ats, m.conf, m.cand, m.via)
            elif m:
                below(m)
        if url is None and (extra is None or lead):  # step 4
            m = await r.discover_careers(p)
            tlog("étape 4 (page carrières) : " + (f"{_host(m.cand.url)} {m.conf:.2f}" if m else "rien"))
            if m and m.conf >= MIN_CONFIDENCE:
                take(m.cand.url, m.cand.ats, m.conf, m.cand, m.via)
            elif m:
                below(m)
        if url is None and (extra is None or lead) and not r.search_enabled:  # step 5 waits for the score
            search_deferred = True
            tlog("étape 5 (recherche web) : reportée (seulement pour les offres au score suffisant)")
        elif url is None and (extra is None or lead):  # step 5
            m = await r.web_search(p)
            tlog("étape 5 (recherche web) : " + (f"{_host(m.cand.url)} {m.conf:.2f}" if m else "rien"))
            if m and m.conf >= MIN_CONFIDENCE:
                take(m.cand.url, m.cand.ats, m.conf, m.cand, m.via)
            elif m:
                below(m)
        if url and (not p.description and not (extra and extra.description) or ats == "workday" and not (extra and extra.posted_at)):
            if page := await r.enrich_from_page(url):
                extra = Candidate(url, page.title, ats or "", page.location or (extra.location if extra else None),
                                  (extra.posted_at if extra and extra.posted_at else page.posted_at), page.description,
                                  evidence=extra.evidence if extra else None)
        if extra and p.remote != "full" and location_match(p.location, extra.location) is False:
            note("location_mismatch", _host(url or ""))
            url, ats, conf, extra = None, None, 0.0, None
    except Exception as e:  # one posting must never kill the batch
        log.warning("origin resolution failed for %s: %s", p.url, e, exc_info=log.isEnabledFor(logging.DEBUG))
        if lead:
            out = _apply(p, None, None, 0.0, extra).model_copy(update={"origin_lead": lead})
            return Resolution(out, reason=extra.evidence.state if extra and extra.evidence else "redirect_failed")
        return Resolution(p, reason="redirect_failed", detail=type(e).__name__)
    finally:
        _TRACE.reset(token)
        _REQUEST_POSTING.reset(request_token)
        _PAID_LEFT.reset(paid_token)
    log.info("origin %s -> %s [%s %s %.2f]", p.url, url, ats, via, conf)
    out = _apply(p, url, ats, conf, extra)
    if not out.origin_resolution:
        if not out.origin_url:
            intermediate = p.apply_url if is_aggregator(p.apply_url) and not is_redirector(p.apply_url) else None
            evidence = OriginEvidence(state="intermediate_board", posting_url=clean_url(intermediate)) if intermediate else OriginEvidence()
            out = out.model_copy(update={"origin_resolution": _resolution_data(evidence)})
    if lead and not out.origin_url:
        out = out.model_copy(update={"origin_lead": lead})
    # A miss whose web search was deferred is not a verdict: caching it would hide the job from the post-score search pass.
    if r.cache and (out.origin_resolution or {}).get("state") != "deferred" and not (search_deferred and not out.origin_url):
        r.cache.put(key, {
            "origin_url": out.origin_url, "origin_ats": out.origin_ats, "origin_confidence": out.origin_confidence,
            "posted_at": extra.posted_at.isoformat() if extra and extra.posted_at else None,
            "description": (extra.description[:20000] if extra and extra.description and not p.description else None),
            "via": via,
            "origin_resolution": out.origin_resolution,
            "origin_lead": out.origin_lead,
        })
    res = Resolution(out, via=via if out.origin_url else "", best_url=trace.best_url, best_conf=trace.best_conf, trace=trace.render())
    if not out.origin_url:
        res.reason, res.detail = trace.main_reason(p)
        if extra and extra.evidence:
            res.reason = extra.evidence.state
    return res


ATTEMPT_LIMIT = 10


async def reresolve_stored(profile_id: int | None, *, dry_run: bool = False, explain: int = 0,
                           explanations: dict | None = None, stored_counts: Counter | None = None,
                           stored_explanations: dict | None = None, max_downgrades: int = 0) -> Counter[tuple[str, str]]:
    """Reclassify stored URLs only; no discovery, application traffic or cache writes."""
    from jobhunt import db
    from jobhunt.config import Settings, configured_data_dir

    counts: Counter[tuple[str, str]] = Counter()
    path = (db.DB_PATH_OVERRIDE or Settings(data_dir=configured_data_dir()).db_path).absolute()
    if not path.is_file():
        return counts
    with db.origin_connection(path) as conn:
        if not dry_run:
            db.require_current_schema(conn)
        rows = conn.execute(
            "SELECT * FROM jobs WHERE (? IS NULL OR profile_id=?) ORDER BY id", (profile_id, profile_id)).fetchall()
        sightings: dict[int, list[str]] = {}
        for item in conn.execute("SELECT job_id, sightings.url, sightings.apply_url FROM sightings JOIN jobs ON jobs.id=sightings.job_id"
                                 " WHERE (? IS NULL OR profile_id=?) ORDER BY sightings.id", (profile_id, profile_id)):
            sightings.setdefault(item["job_id"], []).extend((item["url"], item["apply_url"]))
    if not rows:
        return counts
    resolver = Resolver(SourceContext(profile_id=rows[0]["profile_id"], settings=Settings(data_dir=path.parent)), cache=False)
    async def classify(row):
        before = db._origin_job_from_row(row)
        job = deepcopy(before)
        extra = job.extra
        posting = JobPosting(source="stored", source_id=str(row["id"]), url="",
                             title=row["title"], company=row["company"], location=row["location"], remote=row["remote"],
                             company_website=extra.get("company_website"))
        urls = list(dict.fromkeys(url for url in (row["origin_url"], row["apply_url"], extra.get("linkedin_apply_url"),
                                                *sightings.get(row["id"], ())) if isinstance(url, str) and url))
        attempts = []
        omitted = 0
        results = []
        for url in urls:
            host = _host(url)
            tracker = _under(host, *_TRACKER_HOSTS, "equest.com", "grnh.se")
            offsite = extra.get("apply_source") == "linkedin_offsite" and url == extra.get("linkedin_apply_url")
            if not _safe_origin_url(url):
                result = OriginEvidence(reason="unsafe_url")
            elif is_aggregator(url) and not tracker:
                result = OriginEvidence(state="intermediate_board", posting_url=clean_url(url))
            elif not (url == row["origin_url"] or tracker or offsite or _employer_destination(posting, url)):
                result = OriginEvidence(posting_url=clean_url(url), reason="unverified_employer")
            else:
                try:
                    async with resolver.sem:
                        candidate = await resolver.inspect_posting(posting, url)
                    result = candidate.evidence
                    if result.state == "resolved" and posting.remote != "full" and location_match(posting.location, candidate.location) is False:
                        result = OriginEvidence(posting_url=result.posting_url, reason="location_mismatch")
                except Exception:
                    result = OriginEvidence(posting_url=url, reason="candidate_error")
            if offsite and _safe_origin_url(url) and result.state != "resolved":
                extra["origin_lead"] = {"url": clean_url(url), "state": "unverified", "reason": result.reason or result.state}
            reason = result.reason or result.state
            if result.ats and result.ats != "careers_site":
                proposed = _apply(posting, result.posting_url, result.ats, result.confidence, Candidate(
                    result.posting_url, posting.title, result.ats, evidence=result))
                if store_origin(job, proposed):
                    break
                reason = job.extra["origin_observation"]["reason"]
                result = OriginEvidence(posting_url=result.posting_url, reason=reason)
            elif result.ats == "careers_site":
                reason = "no_vendor_evidence"
            entry = {"host": host if re.fullmatch(r"[a-z0-9.-]+", host) else "", "reason": reason}
            if entry in attempts or len(attempts) >= ATTEMPT_LIMIT:
                omitted += 1
            else:
                attempts.append(entry)
            results.append(result)
        else:
            priority = {"expired": 5, "deferred": 4, "challenge": 3, "unresolved": 2, "intermediate_board": 1}
            generic = next((item for item in results if item.ats == "careers_site"), None)
            result = generic if generic and job.origin_ats in (None, "careers_site", "phenom") else max(
                (item for item in results if not item.ats), key=lambda item: priority.get(item.state, 0),
                default=OriginEvidence(reason="no_vendor_evidence" if generic else "no_candidate"))
            store_origin(job, _apply(posting, result.posting_url if result.ats else None, result.ats, result.confidence,
                                    Candidate(result.posting_url or "", posting.title, result.ats or "", evidence=result)))
        job.extra["origin_observation"]["attempts"] = attempts
        job.extra["origin_observation"]["attempts_omitted"] = omitted
        previous = row["origin_ats"] or "unresolved"
        bucket = (previous, result.ats or result.state)
        if row["origin_url"] != job.origin_url:
            for key in ("origin_posted_at", "origin_date_checked", "origin_via", "origin_fingerprint"):
                extra.pop(key, None)
        return before, job, bucket, attempts

    def remember(table, bucket, attempts):
        if explain and table is not None:
            entries = table.setdefault(bucket, [])
            if len(entries) < explain:
                entries.append(attempts)

    classified = []
    try:
        for start in range(0, len(rows), 100):
            batch = rows[start:start + 100]
            for row, entry in zip(batch, await asyncio.gather(*(classify(row) for row in batch), return_exceptions=True)):
                if isinstance(entry, BaseException):
                    if not isinstance(entry, Exception):
                        raise entry
                    before = db._origin_job_from_row(row)
                    job = deepcopy(before)
                    job.extra["origin_observation"] = _observation({"state": "unresolved"}, reason="row_error")
                    entry = (before, job, (before.origin_ats or "unresolved", "unresolved"),
                             [{"host": "", "reason": "row_error"}])
                before, job, bucket, attempts = entry
                counts[bucket] += 1
                remember(explanations, bucket, attempts)
                classified.append((before, job, attempts))
    finally:
        await resolver.aclose()
    transitions = db.save_origin_updates([(before, after) for before, after, _ in classified],
                                         path=path, dry_run=dry_run, max_downgrades=max_downgrades)
    for (old, new, reason), (_, _, attempts) in zip(transitions, classified):
        if reason == "row_missing":
            continue
        bucket = (old, new)
        if stored_counts is not None:
            stored_counts[bucket] += 1
        if reason:
            attempts = [{"host": "", "reason": reason}, *attempts]
        remember(stored_explanations, bucket, attempts)
    return counts


def is_wttj(url: str) -> bool:
    return "welcometothejungle.com" in url


async def resolve_origins_detailed(postings: list[JobPosting], ctx: SourceContext, *, use_cache: bool = True,
                                   on_done=None, search: bool = True, budget: SearchBudget | None = None) -> list[Resolution]:
    """Like `resolve_origins` but returns, per posting, the ladder step that hit or the reason for the miss.
    `use_cache=False` ignores the disk cache (hits AND the 3-day miss back-off) and re-runs the whole ladder; paid search
    answers still come from `SearchCache`. `search=False` stops before the web search (step 5). `budget` is the run's paid
    search budget (a fresh one per call when None)."""
    if not postings:
        return []
    r = Resolver(ctx, cache=use_cache, search=search, budget=budget)

    async def guarded(p: JobPosting) -> Resolution:
        async with r.sem:
            res = await _resolve_traced(r, p, use_cache=use_cache)
        if on_done is not None:
            on_done(res)
        return res

    try:
        return list(await asyncio.gather(*(guarded(p) for p in postings)))
    finally:
        await r.aclose()


async def resolve_origins(postings: list[JobPosting], ctx: SourceContext, *, search: bool = True,
                          budget: SearchBudget | None = None) -> list[JobPosting]:
    """Fill origin_url / origin_ats / origin_confidence (and posted_at / description when the origin has better).

    Returns new JobPosting objects in the same order; never raises for a single posting.
    """
    return [res.posting for res in await resolve_origins_detailed(postings, ctx, search=search, budget=budget)]
