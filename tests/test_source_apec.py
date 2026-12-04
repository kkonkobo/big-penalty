import json
from pathlib import Path

from jobhunt.models import ContractType, SearchQuery
from jobhunt.sources.apec import ApecSource, _dept_from_lieu
from jobhunt.sources.base import SourceContext

FIX = Path(__file__).parent / "fixtures"


def test_results_mapping():
    src, ctx = ApecSource(), SourceContext(profile_id=1)
    data = json.loads((FIX / "apec_search.json").read_text())
    out: list = []
    src._collect(data, SearchQuery(keywords="x", posted_within_days=None), ctx, out, set())
    assert [p.source_id for p in out] == ["170000001W", "170000002W"]
    a, b = out
    assert a.url.endswith("/detail-offre/170000001W") and a.company == "ACME Aero"
    assert (a.salary_min_eur, a.salary_max_eur) == (45000, 55000)
    assert a.department == "31" and "- Concevoir" in a.description
    assert b.contract_type == ContractType.STAGE and b.salary_text is None and b.department == "75"


def test_contract_filter_and_dept():
    src, ctx = ApecSource(), SourceContext(profile_id=1)
    data = json.loads((FIX / "apec_search.json").read_text())
    out: list = []
    src._collect(data, SearchQuery(keywords="x", posted_within_days=None, contract_types=[ContractType.STAGE]), ctx, out, set())
    # unknown contract is kept (the board often omits it); explicit mismatches are dropped
    assert [p.source_id for p in out] == ["170000001W", "170000002W"]
    out = []
    src._collect(data, SearchQuery(keywords="x", posted_within_days=None, contract_types=[ContractType.CDI]), ctx, out, set())
    assert [p.source_id for p in out] == ["170000001W"]
    assert _dept_from_lieu("Paris 08 - 75") == "75"


# ------------------------------------------------------------------ how a posting takes applications
def test_apply_target_reads_where_the_application_goes():
    from jobhunt.sources.apec import apply_target

    outside = {"typeCandidature": "URL_ONLY", "adresseUrlCandidature": " https://careers.acme-aero.example/job/12 "}
    assert apply_target(200, outside) == {"type": "URL_ONLY", "url": "https://careers.acme-aero.example/job/12", "closed": False}
    assert apply_target(200, {"typeCandidature": "EMAIL_ONLY"}) == {"type": "EMAIL_ONLY", "url": None, "closed": False}
    both = apply_target(200, {"typeCandidature": "email_url", "adresseUrlCandidature": "https://jobs.acme-aero.example/1"})
    assert both == {"type": "EMAIL_URL", "url": "https://jobs.acme-aero.example/1", "closed": False}
    assert apply_target(200, {"typeCandidature": "URL_ONLY", "adresseUrlCandidature": "javascript:alert(1)"})["url"] is None
    assert apply_target(404, None) == {"type": None, "url": None, "closed": True}
    assert apply_target(200, {"intitule": "Sans indication"}) is None and apply_target(500, {}) is None
    assert apply_target(200, "<html>") is None


def apec_job(num, score, company, **extra):
    from jobhunt.dedupe import MergedJob
    from pipeline_fakes import posting

    url = f"https://www.apec.fr/candidat/recherche-emploi.html/emploi/detail-offre/{num}"
    job = MergedJob.from_posting(posting("apec", num, title=f"Poste {num}", company=company).model_copy(
        update={"url": url, "apply_url": url, "apply_method": "platform"}))
    job.score = score
    job.extra.update(extra)
    return job


async def test_second_pass_asks_apec_where_to_apply_and_follows_the_outside_link(monkeypatch):
    from types import SimpleNamespace

    from jobhunt import origin, pipeline
    from jobhunt.sources.apec import ApecSource

    asked = []

    async def fake_targets(self, numbers, ctx):
        asked.extend(numbers)
        return {"1W": {"type": "URL_ONLY", "url": "https://careers.acme-aero.example/job/1", "closed": False},
                "2W": {"type": "EMAIL_ONLY", "url": None, "closed": False},
                "3W": {"type": None, "url": None, "closed": True},
                "4W": {"type": "EMAIL_URL", "url": "https://www.hellowork.com/fr-fr/emplois/4.html", "closed": False}}

    followed = []

    async def fake_resolve(postings, ctx, *, search=True):
        followed.extend((p.apply_url, p.apply_method, search) for p in postings)
        return [p.model_copy(update={"origin_url": p.apply_url, "origin_ats": "careers_site", "origin_confidence": 0.9})
                if "acme-aero" in p.apply_url else p for p in postings]

    monkeypatch.setattr(ApecSource, "apply_targets", fake_targets)
    monkeypatch.setattr(origin, "resolve_origins", fake_resolve)
    monkeypatch.setattr(pipeline.get_settings(), "apply_prepare_min_score", 60)
    monkeypatch.setattr(pipeline.get_settings(), "apply_auto_min_score", 60)
    monkeypatch.setattr(pipeline.get_settings(), "apply_platforms", ())  # applying on APEC itself has its own test below
    outside, on_apec, gone, board = (apec_job("1W", 90, "ACME Aero"), apec_job("2W", 85, "Beta"), apec_job("3W", 80, "Gamma"),
                                     apec_job("4W", 75, "Delta"))
    low, known = apec_job("5W", 40, "Epsilon"), apec_job("6W", 95, "Zeta", apec_apply="EMAIL_ONLY")
    linked = apec_job("7W", 95, "Eta")
    linked.origin_url = "https://jobs.eta.example/1"
    unanswered = apec_job("8W", 70, "Theta")
    jobs = [outside, on_apec, gone, board, low, known, linked, unanswered]
    result = pipeline.RunResult(run_id=0, profile_id=1)
    result.sources_ok = ["apec"]
    ctx = SimpleNamespace(browser=object(), profile_id=1)
    assert await pipeline._apec_second_pass(jobs, ctx, result)
    assert asked == ["1W", "2W", "3W", "4W", "8W"]  # worth applying to, no link, never asked: best score first
    assert outside.origin_url == "https://careers.acme-aero.example/job/1" and outside.extra["apply_method"] == "external"
    assert outside.sightings[0].apply_url == outside.apply_url == "https://careers.acme-aero.example/job/1"
    assert on_apec.extra["apec_apply"] == "EMAIL_ONLY" and on_apec.extra.get("apply_method") != "external" and not on_apec.origin_url
    assert gone.extra["apec_apply"] == "closed" and gone.extra["closed_at_source"] is True
    assert board.extra["apec_apply"] == "EMAIL_URL" and board.sightings[0].apply_url.startswith("https://www.hellowork.com/")
    assert board.origin_url is None  # the outside link is another job board: no employer link, the answer is kept
    assert [f[0] for f in followed] == ["https://careers.acme-aero.example/job/1", "https://www.hellowork.com/fr-fr/emplois/4.html"]
    assert all(method == "external" and search is False for _, method, search in followed)
    assert "apec_apply" not in unanswered.extra and (result.apec_apply_checked, result.apec_apply_links) == (4, 2)

    asked.clear()
    assert await pipeline._apec_second_pass(jobs, ctx, result) is False and asked == ["8W"]  # answers are kept: asked once


async def test_second_pass_needs_a_run_where_apec_answered(monkeypatch):
    from types import SimpleNamespace

    from jobhunt import pipeline
    from jobhunt.sources.apec import ApecSource

    async def never(self, numbers, ctx):
        raise AssertionError("APEC must not be asked")

    monkeypatch.setattr(ApecSource, "apply_targets", never)
    monkeypatch.setattr(pipeline.get_settings(), "apply_platforms", ())
    result = pipeline.RunResult(run_id=0, profile_id=1)
    assert await pipeline._apec_second_pass([apec_job("1W", 90, "ACME Aero")], SimpleNamespace(browser=object(), profile_id=1), result) is False
    result.sources_ok = ["apec"]
    assert await pipeline._apec_second_pass([apec_job("1W", 90, "ACME Aero")], SimpleNamespace(browser=None, profile_id=1), result) is False


# ------------------------------------------------------------------ applying on APEC itself
APEC_PAGE = "https://www.apec.fr/candidat/recherche-emploi.html/emploi/detail-offre/{num}"


def test_only_a_posting_page_of_a_switched_on_board_is_an_application_platform(monkeypatch):
    from jobhunt import origin
    from jobhunt.config import get_settings

    page = APEC_PAGE.format(num="170000001W")
    assert origin.apply_platform(page) == "apec" and origin.is_aggregator(page)  # still a job board for everything else
    assert origin.apply_platform("https://www.apec.fr/candidat/recherche-emploi.html/emploi") is None
    assert origin.apply_platform(page + "/../../autre") is None and origin.apply_platform(page.replace("https", "http")) is None
    assert origin.apply_platform("https://www.hellowork.com/fr-fr/emplois/1.html") == "hellowork"
    assert origin.apply_platform("https://www.cadremploi.fr/emploi/detail_offre?offreId=1") is None and origin.apply_platform(None) is None
    assert origin.platform_of_host("www.apec.fr") == "apec" and origin.platform_of_host("careers.acme-aero.example") is None
    assert origin.platform_evidence(page)["state"] == "resolved" and origin.platform_evidence(page)["ats"] == "apec"
    monkeypatch.setattr(get_settings(), "apply_platforms", ())  # the owner's switch
    assert origin.apply_platform(page) is None and origin.platform_of_host("www.apec.fr") is None
    assert origin.platform_evidence(page) is None


async def test_postings_applied_to_on_apec_get_their_apec_page_as_their_link(monkeypatch):
    from types import SimpleNamespace

    from jobhunt import origin, pipeline
    from jobhunt.sources.apec import ApecSource

    async def fake_targets(self, numbers, ctx):
        return {"170000001W": {"type": "EMAIL_ONLY", "url": None, "closed": False},
                "170000002W": {"type": "EMAIL_URL", "url": "https://www.hellowork.com/fr-fr/emplois/2.html", "closed": False},
                "170000003W": {"type": "EMAIL_URL", "url": "https://careers.acme-aero.example/job/3", "closed": False},
                "170000004W": {"type": "URL_ONLY", "url": "https://www.hellowork.com/fr-fr/emplois/4.html", "closed": False}}

    async def fake_resolve(postings, ctx, *, search=True):
        return [p.model_copy(update={"origin_url": p.apply_url, "origin_ats": "careers_site", "origin_confidence": 0.9})
                if "acme-aero" in p.apply_url else p for p in postings]

    monkeypatch.setattr(ApecSource, "apply_targets", fake_targets)
    monkeypatch.setattr(origin, "resolve_origins", fake_resolve)
    monkeypatch.setattr(pipeline.get_settings(), "apply_prepare_min_score", 60)
    monkeypatch.setattr(pipeline.get_settings(), "apply_auto_min_score", 60)
    form, either_board, either_site, outside = (apec_job("170000001W", 90, "Alpha"), apec_job("170000002W", 85, "Beta"),
                                                apec_job("170000003W", 80, "ACME Aero"), apec_job("170000004W", 75, "Delta"))
    earlier = apec_job("170000005W", 70, "Epsilon", apec_apply="EMAIL_ONLY")  # answered by a run before APEC was switched on
    result = pipeline.RunResult(run_id=0, profile_id=1)
    result.sources_ok = ["apec"]
    jobs = [form, either_board, either_site, outside, earlier]
    assert await pipeline._apec_second_pass(jobs, SimpleNamespace(browser=object(), profile_id=1), result)
    for job in (form, either_board, earlier):  # the APEC form is where they are applied to
        assert job.origin_url == job.sightings[0].url and job.origin_ats == "apec" and job.origin_confidence == 0.9
        assert job.extra["origin_resolution"]["state"] == "resolved" and job.extra["origin_date_checked"]
    assert either_site.origin_url == "https://careers.acme-aero.example/job/3"  # the employer's own page wins when it is found
    assert outside.origin_url is None  # only an outside board: nothing to apply to on APEC
    assert result.apec_platform_links == 3
    # ... but that outside board is Hellowork, whose form stands on the posting page: the address APEC gave is the link
    assert pipeline._board_form_links(jobs, result) and result.board_form_links == 1
    assert outside.origin_url == "https://www.hellowork.com/fr-fr/emplois/4.html" and outside.origin_ats == "hellowork"

    # the links survive the next free resolution, and no pass touches APEC when the board is switched off
    kept = [job.origin_url for job in jobs]
    await pipeline._resolve_origins(jobs, SimpleNamespace(profile_id=1), pipeline.RunResult(run_id=0, profile_id=1))
    assert [job.origin_url for job in jobs] == kept
    monkeypatch.setattr(pipeline.get_settings(), "apply_platforms", ())
    later = apec_job("170000006W", 90, "Zeta", apec_apply="EMAIL_ONLY")
    assert await pipeline._apec_second_pass([later], SimpleNamespace(browser=None, profile_id=1), result) is False
    assert later.origin_url is None


def test_a_hellowork_posting_without_an_employer_link_is_applied_to_from_its_page(monkeypatch):
    from jobhunt import origin, pipeline
    from jobhunt.dedupe import MergedJob
    from pipeline_fakes import posting

    def hw(num, score, **updates):
        job = MergedJob.from_posting(posting("hellowork", f"hw-{num}", title=f"Poste {num}", company=f"Société {num}").model_copy(
            update={"url": f"https://www.hellowork.com/fr-fr/emplois/{num}.html?utm_source=x", "apply_method": "platform"}))
        job.score = score
        for key, value in updates.items():
            setattr(job, key, value)
        return job

    monkeypatch.setattr(pipeline.get_settings(), "apply_prepare_min_score", 60)
    monkeypatch.setattr(pipeline.get_settings(), "apply_auto_min_score", 60)
    plain, low, done = hw(1, 80), hw(2, 40), hw(3, 90, status="applied")
    linked = hw(4, 90, origin_url="https://careers.acme-aero.example/job/4")
    elsewhere = MergedJob.from_posting(posting("jobijoba", "9", company="Autre"))
    elsewhere.score = 90
    result = pipeline.RunResult(run_id=0, profile_id=1)
    assert pipeline._board_form_links([plain, low, done, linked, elsewhere], result) and result.board_form_links == 1
    assert plain.origin_url == "https://www.hellowork.com/fr-fr/emplois/1.html" and plain.origin_ats == "hellowork"
    assert plain.origin_confidence == 0.9 and plain.extra["origin_resolution"]["state"] == "resolved"
    assert low.origin_url is None and done.origin_url is None and elsewhere.origin_url is None
    assert linked.origin_url == "https://careers.acme-aero.example/job/4"  # the employer's own page stays
    assert origin.apply_platform("https://www.hellowork.com/fr-fr/emplois/recherche.html") is None
    assert origin.apply_platform("https://www.hellowork.com/fr-fr/entreprises/acme-1.html") is None

    monkeypatch.setattr(pipeline.get_settings(), "apply_platforms", ("apec",))  # Hellowork switched off
    other = hw(5, 80)
    assert pipeline._board_form_links([other], result) is False and other.origin_url is None
