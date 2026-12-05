"""Paid web search of the origin resolver: Serper first, Firecrawl fallback, on-disk answer cache, per-posting share,
per-run budget, and the daily run deferring search until the score is known. All data is fictional; HTTP goes through
httpx mock transports."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx

from jobhunt import origin, pipeline
from jobhunt.dedupe import MergedJob
from jobhunt.models import JobPosting
from jobhunt.sources.base import SourceContext

CAREERS = "https://careers.orbitex-aerospace.example/job/1"


def posting(**updates):
    base = dict(source="linkedin", source_id="9", url="https://www.linkedin.com/jobs/view/9", title="Stage ingénieur systèmes embarqués",
                company="Orbitex Aerospace", location="Toulouse")
    return JobPosting(**{**base, **updates})


class Serper:
    """Mock transport: counts Serper calls, answers `organic`; any other host (DuckDuckGo) gets a 403."""

    def __init__(self, organic=None, status=200):
        self.calls = []
        self.organic = [{"link": CAREERS, "title": "Stage ingénieur | Orbitex", "snippet": "Orbitex recrute"}] if organic is None else organic
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "google.serper.dev":
            self.calls.append(json.loads(request.content))
            return httpx.Response(self.status, json={"organic": self.organic})
        return httpx.Response(403)


def resolver(handler, *, serper=True, firecrawl=False, budget=None, **kw):
    ctx = SourceContext(profile_id=1)
    ctx.settings.serper_api_key = "serper-test" if serper else None
    ctx.settings.firecrawl_api_key = "fc-test" if firecrawl else None
    r = origin.Resolver(ctx, budget=budget, **kw)
    r.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    r.pacer.wait = AsyncMock()
    r.ddg_blocked = True  # free fallback out of the way: only paid providers answer
    return r


async def test_serper_answer_is_cached_on_disk_and_reused_by_a_cacheless_resolver():
    serper = Serper()
    r = resolver(serper)
    try:
        hits = await r._search_hits('"Orbitex" "Stage ingénieur"')
        assert [(h.url, h.provider) for h in hits] == [(CAREERS, "serper")]
        assert serper.calls[0]["gl"] == "fr" and "-site:linkedin.com" in serper.calls[0]["q"]
        assert r.budget.summary()["serper"] == 1 and r.budget.credits == 1
    finally:
        await r.aclose()
    again = resolver(serper, cache=False)  # `use_cache=False` re-runs: the search answer still comes from disk
    try:
        hits = await again._search_hits('"Orbitex" "Stage ingénieur"')
        assert [h.url for h in hits] == [CAREERS] and len(serper.calls) == 1
        assert again.budget.cached == 1 and again.budget.paid == 0
    finally:
        await again.aclose()


async def test_usage_log_records_paid_calls_without_the_query(tmp_path):
    serper = Serper()
    budget = origin.SearchBudget(10, tmp_path / "search-usage.jsonl")
    r = resolver(serper, budget=budget)
    try:
        await r._search_hits("Orbitex secret query")
    finally:
        await r.aclose()
    line = json.loads((tmp_path / "search-usage.jsonl").read_text())
    assert line["provider"] == "serper" and line["credits"] == 1 and "Orbitex" not in json.dumps(line)


async def test_serper_error_falls_back_to_firecrawl_and_empty_answer_pays_once(monkeypatch):
    import firecrawl

    fc_calls = []

    class FakeFirecrawl:
        def __init__(self, api_key=None):
            pass

        def search(self, *a, **k):
            fc_calls.append(a)
            return type("R", (), {"web": [{"url": CAREERS, "title": "Stage", "description": ""}]})()

    monkeypatch.setattr(firecrawl, "Firecrawl", FakeFirecrawl)
    r = resolver(Serper(status=500), firecrawl=True)
    try:
        hits = await r._search_hits("q1")
        assert [h.provider for h in hits] == ["firecrawl"] and len(fc_calls) == 1
        assert r.budget.summary()["firecrawl"] == 1 and r.budget.summary()["serper"] == 0  # a failed call is not counted
    finally:
        await r.aclose()
    empty = Serper(organic=[])
    r = resolver(empty, firecrawl=True)
    try:
        assert await r._search_hits("q2") == []
        assert len(empty.calls) == 1 and len(fc_calls) == 1  # Serper said "nothing": Firecrawl is not paid as well
        assert await r._search_hits("q2") == [] and len(empty.calls) == 1  # empty answer cached too
    finally:
        await r.aclose()


async def test_per_posting_share_and_run_budget_stop_paid_queries():
    serper = Serper()
    r = resolver(serper)
    token = origin._PAID_LEFT.set([2])
    try:
        for q in ("a", "b", "c"):
            await r._search_hits(q)
        assert len(serper.calls) == 2 and r.budget.over_job_cap == 1
    finally:
        origin._PAID_LEFT.reset(token)
        await r.aclose()

    r = resolver(serper, budget=origin.SearchBudget(1))
    trace = origin.Trace()
    trace_token = origin._TRACE.set(trace)
    try:
        await r._search_hits("d")
        assert await r._search_hits("e") == []
        assert r.budget.paid == 1 and r.budget.over_budget == 1
        assert trace.notes and trace.notes[-1][0] == "search_failed" and "budget" in trace.notes[-1][1]
    finally:
        origin._TRACE.reset(trace_token)
        await r.aclose()


async def test_ladder_spends_at_most_the_posting_share(tmp_path):
    serper = Serper(organic=[])
    r = resolver(serper)
    r.cache = origin.DiskCache(tmp_path)
    for step in ("probe_company", "discover_careers"):
        setattr(r, step, AsyncMock(return_value=None))
    try:
        await origin._resolve_traced(r, posting(company_website="https://www.orbitex-aerospace.example"), use_cache=False)
        assert len(serper.calls) == r.ctx.settings.search_paid_per_job == 2
        assert r.budget.over_job_cap >= 1
    finally:
        await r.aclose()


async def test_search_disabled_defers_step_5_and_does_not_cache_the_miss(tmp_path):
    r = resolver(Serper(), search=False)
    r.cache = origin.DiskCache(tmp_path)
    for step in ("probe_company", "discover_careers", "web_search"):
        setattr(r, step, AsyncMock(return_value=None))
    try:
        res = await origin._resolve_traced(r, posting())
        assert not res.found and any("reportée" in line for line in res.trace)
        r.web_search.assert_not_called()
        assert not list(tmp_path.glob("*.json"))  # the post-score pass must not find a cached miss
        r.search_enabled = True
        await origin._resolve_traced(r, posting())
        r.web_search.assert_called_once()
        assert list(tmp_path.glob("*.json"))
    finally:
        await r.aclose()


def job(score, *, origin_url=None, title="Stage ingénieur", status="new"):
    j = MergedJob.from_posting(posting(title=title, source_id=title))
    j.score, j.origin_url, j.status = score, origin_url, status
    return j


async def test_search_pass_only_takes_jobs_worth_applying_to(monkeypatch):
    seen = {}

    async def resolve(postings, ctx, *, search=True, budget=None):
        seen.setdefault("titles", []).extend(p.title for p in postings)
        seen["search"], seen["budget"] = search, budget
        return [p.model_copy(update={"origin_url": CAREERS, "origin_ats": "careers_site", "origin_confidence": 0.8})
                if p.title == "Bon" else p for p in postings]

    monkeypatch.setattr(origin, "resolve_origins", resolve)
    jobs = [job(80, title="Bon"), job(65, title="Moyen"), job(40, title="Faible"), job(90, title="Résolu", origin_url=CAREERS),
            job(95, title="Postulé", status="applied")]
    result = pipeline.RunResult(run_id=1, profile_id=1)
    budget = origin.SearchBudget(10)
    await pipeline._search_origins(jobs, SourceContext(profile_id=1), result, budget)
    assert seen["titles"] == ["Bon", "Moyen"] and seen["search"] is True and seen["budget"] is budget
    assert (result.origin_searched, result.origin_search_found) == (2, 1)
    assert jobs[0].origin_url == CAREERS and jobs[1].extra["origin_searched_at"]

    seen.clear()  # searched with the same inputs: not again before SEARCH_RETRY_AFTER
    await pipeline._search_origins(jobs, SourceContext(profile_id=1), result, budget)
    assert "titles" not in seen


async def test_search_pass_stops_when_the_run_budget_is_spent(monkeypatch):
    async def resolve(postings, ctx, *, search=True, budget=None):
        raise AssertionError("budget already spent")

    monkeypatch.setattr(origin, "resolve_origins", resolve)
    budget = origin.SearchBudget(0)
    result = pipeline.RunResult(run_id=1, profile_id=1)
    await pipeline._search_origins([job(80)], SourceContext(profile_id=1), result, budget)
    assert result.origin_searched == 0 and any("budget" in e for e in result.errors)


async def test_old_style_resolver_never_gets_a_search_pass(monkeypatch):
    calls = []

    async def resolve(postings, ctx):
        calls.append(postings)
        return postings

    monkeypatch.setattr(origin, "resolve_origins", resolve)
    await pipeline._search_origins([job(80)], SourceContext(profile_id=1), pipeline.RunResult(run_id=1, profile_id=1), origin.SearchBudget(5))
    assert calls == []


def employer_job(score, title, company, *, origin_url=None):
    j = MergedJob.from_posting(posting(title=title, source_id=title, company=company))
    j.score, j.origin_url = score, origin_url
    return j


async def test_search_pass_goes_where_an_application_can_follow(monkeypatch):
    """Employers that already have their share of applications get no paid search; the others go round by round: nothing
    sent and nothing ready to send first, one posting each, best score first inside a round."""
    seen = []

    async def resolve(postings, ctx, *, search=True, budget=None):
        seen.extend(p.title for p in postings)
        return postings

    monkeypatch.setattr(origin, "resolve_origins", resolve)
    monkeypatch.setattr("jobhunt.apply.store.sent_employers",
                        lambda profile_id, since: [(900 + n, "Servie") for n in range(3)] + [(950, "Entamée")])

    def jobs():
        return [employer_job(99, "Servie encore", "Servie"), employer_job(98, "Filiale servie", "Servie Défense"),
                employer_job(97, "Prête 1", "Prête", origin_url=CAREERS), employer_job(95, "Prête 2", "Prête"),
                employer_job(94, "Entamée 2", "Entamée"), employer_job(90, "Grande 1", "Grande"),
                employer_job(89, "Grande 2", "Grande"), employer_job(70, "Neuve", "Neuve")]

    result = pipeline.RunResult(run_id=1, profile_id=1)
    await pipeline._search_origins(jobs(), SourceContext(profile_id=1), result, origin.SearchBudget(50))
    assert seen == ["Grande 1", "Neuve", "Prête 2", "Entamée 2", "Grande 2"] and result.origin_searched == 5

    seen.clear()
    monkeypatch.setattr(pipeline.get_settings(), "apply_company_cap", 0)  # no cap: best score first, as before
    await pipeline._search_origins(jobs(), SourceContext(profile_id=1), result, origin.SearchBudget(50))
    assert seen == ["Servie encore", "Filiale servie", "Prête 2", "Entamée 2", "Grande 1", "Grande 2", "Neuve"]


async def test_free_resolution_keeps_served_employers_for_the_end(monkeypatch, profile):
    seen = []

    async def resolve(postings, ctx):
        seen.extend(p.title for p in postings)
        return postings

    monkeypatch.setattr(origin, "resolve_origins", resolve)
    monkeypatch.setattr("jobhunt.apply.store.sent_employers", lambda profile_id, since: [(900 + n, "Servie") for n in range(3)])
    best = employer_job(None, "Stage systèmes embarqués programmation bas niveau C STM32", "Servie")
    plain = employer_job(None, "Stage ingénieur", "Neuve")
    context, result = SourceContext(profile_id=profile.id), pipeline.RunResult(run_id=1, profile_id=profile.id)
    await pipeline._resolve_origins([best, plain], context, result, profile=profile)
    assert seen == ["Stage ingénieur", "Stage systèmes embarqués programmation bas niveau C STM32"]

    seen.clear()
    monkeypatch.setattr(pipeline.get_settings(), "apply_company_cap", 0)  # most promising first, as before
    for j in (best, plain):
        j.extra.clear()
    await pipeline._resolve_origins([best, plain], context, result, profile=profile)
    assert seen == ["Stage systèmes embarqués programmation bas niveau C STM32", "Stage ingénieur"]


async def test_search_pass_leaves_out_postings_no_source_shows_any_more(monkeypatch):
    """A posting not seen for a week by sources that were checked since is refused by the automatic send: no paid search."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 20, tzinfo=UTC)
    monkeypatch.setattr(pipeline.db, "now", lambda: now)
    monkeypatch.setattr(pipeline.db, "recent_ok_runs", lambda profile_id, as_of=None: [(now - timedelta(hours=3), {"linkedin"})])
    seen = []

    async def resolve(postings, ctx, *, search=True, budget=None):
        seen.extend(p.title for p in postings)
        return postings

    monkeypatch.setattr(origin, "resolve_origins", resolve)
    gone, shown = employer_job(95, "Disparue", "Ancienne"), employer_job(70, "Visible", "Actuelle")
    gone.last_seen, shown.last_seen = now - timedelta(days=8), now - timedelta(hours=2)
    await pipeline._search_origins([gone, shown], SourceContext(profile_id=1), pipeline.RunResult(run_id=1, profile_id=1),
                                   origin.SearchBudget(50))
    assert seen == ["Visible"] and "origin_searched_at" not in gone.extra


GOTO = "https://www.google.com/goto?url=CAESopaqueToken{n}&gsessionid=abc"


def redirecting(serper, targets, status=302):
    """Mock transport: the search engine's redirect links answer with their Location; everything else goes to `serper`."""
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.google.com" and request.url.path == "/goto":
            asked.append(str(request.url))
            target = targets.get(str(request.url))
            return httpx.Response(status, headers={"location": target}) if target else httpx.Response(status if status != 302 else 404)
        return serper(request)

    handler.asked = asked
    return handler


async def test_results_given_as_search_engine_redirect_links_become_the_pages_they_lead_to():
    board = "https://www.hellowork.com/fr-fr/emplois/1.html"
    organic = [{"link": "https://orbitex-aerospace.example/", "title": "Orbitex", "snippet": ""},
               {"link": GOTO.format(n=1), "title": "Stage ingénieur | Orbitex", "snippet": "Orbitex recrute"},
               {"link": GOTO.format(n=2), "title": "Stage ingénieur - Hellowork", "snippet": ""},
               {"link": GOTO.format(n=3), "title": "Lien mort", "snippet": ""},
               {"link": GOTO.format(n=4), "title": "Doublon", "snippet": ""}]
    serper = Serper(organic=organic)
    handler = redirecting(serper, {GOTO.format(n=1): CAREERS, GOTO.format(n=2): board, GOTO.format(n=4): CAREERS})
    r = resolver(handler)
    try:
        hits = await r._search_hits('"Orbitex" "Stage ingénieur"')
        # the page behind each link, with the result's own title; a link that leads nowhere and a repeated page are dropped
        assert [(h.url, h.title) for h in hits] == [("https://orbitex-aerospace.example/", "Orbitex"),
                                                    (CAREERS, "Stage ingénieur | Orbitex"),
                                                    (board, "Stage ingénieur - Hellowork")]
        assert origin.is_aggregator(hits[2].url) and len(handler.asked) == 4
    finally:
        await r.aclose()


async def test_cached_answers_keep_the_pages_or_the_links_still_to_read():
    serper = Serper(organic=[{"link": GOTO.format(n=1), "title": "Stage ingénieur | Orbitex", "snippet": ""}])
    handler = redirecting(serper, {GOTO.format(n=1): CAREERS})
    r = resolver(handler)
    try:
        assert [h.url for h in await r._search_hits("q-pages")] == [CAREERS]
        assert [h.url for h in await r._search_hits("q-pages")] == [CAREERS]
        assert len(serper.calls) == 1 and len(handler.asked) == 1  # the cache holds the page: the link is not asked again
    finally:
        await r.aclose()

    refused = redirecting(serper, {}, status=429)
    r = resolver(refused)
    try:
        assert await r._search_hits("q-refused") == [] and r.redirects_blocked
        assert await r._search_hits("q-refused-2") == [] and len(refused.asked) == 1  # refused once: not asked again this run
    finally:
        await r.aclose()
    later = resolver(handler)  # a later run reads the links of the answer that was stored as received, without paying again
    try:
        paid = len(serper.calls)
        assert [h.url for h in await later._search_hits("q-refused")] == [CAREERS] and len(serper.calls) == paid
    finally:
        await later.aclose()


def test_only_the_search_engine_redirect_link_is_unwrapped():
    assert origin.is_search_redirect("https://www.google.com/goto?url=CAESabc&gsessionid=x")
    assert not origin.is_search_redirect("https://www.google.com/search?q=orbitex")
    assert not origin.is_search_redirect("https://careers.google.com/goto?url=x")
    assert not origin.is_search_redirect(CAREERS) and not origin.is_search_redirect(None)
