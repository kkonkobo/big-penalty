"""Guard mode "core" (the default): autonomous runs browse like a normal browser; only two rules are enforced.

Rule 1: candidate data goes only to the employer, a recognized ATS or a site the run reached from those.
Rule 2: nothing is sent twice (reservations, submit-click records, receipt detection).

Every page, host, employer and candidate here is fictional. Hosts under the reserved `.test` TLD are mapped to the loopback
fixture server at the browser's transport boundary (the browser itself "sends" them: `continue_` is answered from the
fixture), so nothing resolves or contacts a real site.
"""

from __future__ import annotations

import json
from urllib.parse import urljoin, urlsplit

import pytest
from apply_fakes import ScriptedPlanner, act, fast, server  # noqa: F401
from test_apply_autonomous_policy import approved, form_page, synthetic_ats  # noqa: F401

from jobhunt.apply import service, store
from jobhunt.apply.autonomous import Audience
from jobhunt.apply.types import StepPlan

CAREERS = "https://careers.example.test"
ATS = "https://exampleco.ats-fixture.test"
HOSTS = {"careers.example.test": "/site", "exampleco.ats-fixture.test": "/ats", "cdn.thirdparty.test": "/cdn",
         "tracker.thirdparty.test": "/track", "forms.untrusted.test": "/untrusted"}


# (a box some careers sites keep on every page: it says nothing about the form)
WARNING_BOX = ('<div class="alert alert-warning" id="fraud"><p>Attention aux faux recruteurs et aux offres frauduleuses ! '
               'Nos recruteurs ne demandent jamais de paiement.</p></div>')


@pytest.fixture
def core(server, monkeypatch, synthetic_ats):  # noqa: F811
    from patchright.async_api import Route

    settings = service.get_settings()
    monkeypatch.setattr(settings, "apply_guard_mode", "core")
    monkeypatch.setattr(settings, "apply_autonomous", True)
    original_fetch, original_continue = Route.fetch, Route.continue_

    async def loopback_fetch(route, **kwargs):
        parts = urlsplit(route.request.url)
        prefix = HOSTS.get(parts.hostname or "")
        if prefix is None:
            assert parts.hostname in {"127.0.0.1", "localhost"}, parts.hostname  # never a real host
            return await original_fetch(route, **kwargs)
        query = f"?{parts.query}" if parts.query else ""
        return await original_fetch(route, url=server.base + prefix + parts.path + query, **kwargs)

    async def loopback_continue(route, **kwargs):
        if urlsplit(route.request.url).hostname not in HOSTS:
            return await original_continue(route, **kwargs)
        response = await loopback_fetch(route, max_redirects=0, max_retries=0)  # what the network would answer the browser
        location = response.headers.get("location")
        if 300 <= response.status < 400 and location and route.request.is_navigation_request():
            # A fulfilled redirect is not followed through the route by the browser: answer it as the page that moves on.
            target = json.dumps(urljoin(route.request.url, location))
            await route.fulfill(status=200, content_type="text/html",
                                body=f"<title>Redirection</title><script>location.replace({target});</script>")
            return
        await route.fulfill(response=response)

    monkeypatch.setattr(Route, "fetch", loopback_fetch)
    monkeypatch.setattr(Route, "continue_", loopback_continue)
    return server


def entry_form(snapshot):
    if not any(field.kind == "file" for field in snapshot.fields):
        return StepPlan(page_kind="job_page", actions=[act(snapshot, "Postuler", "click", role="open_form")])
    return StepPlan(page_kind="form", actions=[
        act(snapshot, "Prénom", "fill", "first_name"),
        act(snapshot, "CV", "upload_cv", kind="file"),
        act(snapshot, "Envoyer", "click", role="submit"),
    ])


async def send(app):
    return await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(entry_form))


def modal_page(action, extra=""):
    return ('<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>'
            '<button type="button" onclick="document.getElementById(\'apply\').hidden = false">Postuler</button>'
            f'<div id="apply" hidden><form action="{action}" method="post">'
            '<label for="name">Prénom</label><input id="name" name="first_name">'
            '<label for="cv">CV</label><input id="cv" type="file" name="cv"><button>Envoyer</button></form></div></main>' + extra)


def paths(server, prefix):
    return [post["path"] for post in server.posts if post["path"].startswith(prefix)]


async def test_third_party_scripts_locale_redirect_and_in_page_modal_submit_once(core, profile, tmp_path, fast):
    core.redirects["/site/jobs/100"] = f"{CAREERS}/fr/offres/emploi-ingenieur"
    core.html["/site/fr/offres/emploi-ingenieur"] = modal_page("/fr/offres/emploi-ingenieur/postuler", extra="""
        <script src="https://cdn.thirdparty.test/lib.js"></script>
        <script>fetch('https://tracker.thirdparty.test/visit', {method: 'POST', body: 'visit'}).catch(() => {});</script>""")
    core.html["/cdn/lib.js"] = "window.__cdn = true;"
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert "/cdn/lib.js" in core.requests  # the third-party script was read by the browser, not aborted
    assert paths(core, "/site") == ["/site/fr/offres/emploi-ingenieur/postuler"]  # submitted exactly once
    assert b"first_name=" in core.posts_to("/site/fr/offres/emploi-ingenieur/postuler")[0]["body"]
    assert store.outstanding_attempt(app.id) is None


async def test_apply_flow_crossing_to_a_recognized_ats_submits_once(core, profile, tmp_path, fast):
    core.html["/site/jobs/100"] = (f'<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                   f'<a href="{ATS}/jobs/4567-ingenieur/apply">Postuler</a></main>')
    core.html["/ats/jobs/4567-ingenieur/apply"] = form_page("/jobs/4567-ingenieur/apply")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert [post["path"] for post in core.posts] == ["/ats/jobs/4567-ingenieur/apply"]


TRACKER_PAGE = """<script>
        const input = document.querySelector('#name');
        input.addEventListener('input', () => {
          fetch('https://tracker.thirdparty.test/collect', {method: 'POST', body: input.value}).catch(() => {});
        });</script>"""


async def test_third_party_writes_are_not_filtered_by_default_and_the_run_submits_once(core, profile, tmp_path, fast):
    # (a bot check, a consent service or an upload store a submit depends on is such a write)
    core.html["/site/jobs/100"] = form_page("/jobs/100", TRACKER_PAGE)
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert paths(core, "/track")
    assert paths(core, "/site") == ["/site/jobs/100"]
    assert not result.result.dispatch_diagnostics.aborted_hosts


async def test_write_to_a_tracker_after_data_entry_is_aborted_and_the_run_still_submits(core, profile, tmp_path, fast, monkeypatch):
    monkeypatch.setattr(service.get_settings(), "apply_network_filter", True)
    core.html["/site/jobs/100"] = form_page("/jobs/100", f"""<script>
        const input = document.querySelector('#name');
        input.addEventListener('input', () => {{
          fetch('https://tracker.thirdparty.test/collect', {{method: 'POST', body: input.value}}).catch(() => {{}});
          navigator.sendBeacon('https://tracker.thirdparty.test/beacon', input.value);
          new Image().src = 'https://tracker.thirdparty.test/px?e=' + encodeURIComponent(input.value);
        }});</script>""")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert not paths(core, "/track") and not [path for path in core.requests if path.startswith("/track")]
    assert paths(core, "/site") == ["/site/jobs/100"]
    assert "tracker.thirdparty.test" in result.result.dispatch_diagnostics.aborted_hosts


async def test_a_form_on_an_untrusted_host_never_receives_typed_data(core, profile, tmp_path, fast):
    core.html["/site/jobs/100"] = ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                   '<iframe src="https://forms.untrusted.test/apply"></iframe></main>')
    core.html["/untrusted/apply"] = form_page("/apply")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "blocked" and result.result.untrusted_host == "forms.untrusted.test"
    assert not core.posts and not core.sent
    assert not [path for path in core.requests if path.startswith("/untrusted") and "?" in path]
    assert store.outstanding_attempt(app.id) is None


async def test_the_same_posting_run_twice_is_not_sent_twice(core, profile, tmp_path, fast):
    core.html["/site/jobs/100"] = form_page("/jobs/100")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    first = await send(app)
    assert first.status == "submitted", (first.message, first.result.diagnostic_code)
    second = await send(app)
    assert second.status != "submitted"
    assert paths(core, "/site") == ["/site/jobs/100"]


async def test_a_submit_click_without_receipt_is_never_retried(core, profile, tmp_path, fast):
    core.html["/site/jobs/100"] = form_page("/jobs/100")
    core.post_pages["/site/jobs/100"] = "form.html"  # the answer is the form again: no receipt
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    first = await send(app)
    assert first.status != "submitted"
    assert first.result.submit_clicked
    second = await send(app)
    assert second.status != "submitted"
    assert paths(core, "/site") == ["/site/jobs/100"]  # one send, whatever the outcome


def test_trusted_sites_are_the_employer_recognized_ats_and_the_navigation_chain(synthetic_ats):  # noqa: F811
    audience = Audience(f"{CAREERS}/jobs/100", (), lambda: None)
    assert audience.core is False  # the suite pins strict; the trust helpers do not depend on the mode
    assert audience.trusted(f"{CAREERS}/apply")
    registrable = Audience("https://careers.example.com/jobs/100", (), lambda: None)  # (".test" has no registrable domain)
    assert registrable.trusted("https://jobs.example.com/x") and not registrable.trusted("https://example.org/x")
    assert audience.trusted(f"{ATS}/jobs/4567")
    assert not audience.trusted("https://tracker.thirdparty.test/c") and not audience.trusted("ftp://careers.example.test/x")
    audience.extend_chain("https://hr.partner-ats.test/apply")
    assert audience.trusted("https://hr.partner-ats.test/submit")
    audience.extend_chain("https://www.linkedin.com/jobs/view/1")  # a job board is never part of the employer's flow
    assert not audience.trusted("https://www.linkedin.com/jobs/view/2")
    audience.note_value("Camille Durand")
    assert audience.carries_data("https://tracker.thirdparty.test/px?e=camille%20durand")
    assert not audience.carries_data("https://tracker.thirdparty.test/px?v=3")


def test_guard_mode_defaults_to_core_and_reads_the_environment(monkeypatch, tmp_path):
    from jobhunt import config

    monkeypatch.setenv("JOBHUNT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("JOBHUNT_APPLY_GUARD_MODE", raising=False)
    fresh = config.get_settings.__wrapped__  # uncached: the shared settings object stays as the suite pinned it
    assert fresh().apply_guard_mode == "core"
    for value, expected in (("Strict", "strict"), ("strict", "strict"), ("core", "core"), ("anything-else", "core")):
        monkeypatch.setenv("JOBHUNT_APPLY_GUARD_MODE", value)
        assert fresh().apply_guard_mode == expected


def basic_fields_page(action, extra=""):
    return ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
            f'<form action="{action}" method="post">'
            '<label for="n">Votre nom *</label><input id="n" name="field_surname" required>'
            '<label for="p">Votre prénom *</label><input id="p" name="field_name" required>'
            '<label for="e">Votre email *</label><input id="e" type="email" name="field_email" required>'
            '<label for="cv">CV</label><input id="cv" type="file" name="cv">'
            '<label><input type="checkbox" name="field_accept" required> Validation</label>'
            '<button>Envoyer</button></form></main>' + extra)


async def test_basic_identity_fields_are_filled_by_code_even_when_the_plan_leaves_them_alone(core, profile, tmp_path, fast):
    core.html["/site/jobs/100"] = basic_fields_page("/jobs/100")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")

    def plan(snapshot):  # a low-effort plan: only the CV and the click
        if not any(field.kind == "file" for field in snapshot.fields):
            return StepPlan(page_kind="job_page")
        return StepPlan(page_kind="form", actions=[act(snapshot, "CV", "upload_cv", kind="file"),
                                                   act(snapshot, "Envoyer", "click", role="submit")])

    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code, result.result.questions)
    body = core.posts_to("/site/jobs/100")[0]["body"]
    for name in (b"field_surname=", b"field_name=", b"field_email=", b"field_accept="):
        assert name in body
    assert b"field_surname=&" not in body and b"field_name=&" not in body and b"field_email=&" not in body


async def test_a_job_alert_box_of_the_ad_is_not_a_question_of_the_application(core, profile, tmp_path, fast):
    core.html["/site/jobs/100"] = ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                   '<aside><h2>Get notified for similar jobs</h2>'
                                   '<input type="email" required aria-label="Enter Email address"></aside></main>')
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True,
                               planner=ScriptedPlanner(lambda snapshot: StepPlan(page_kind="job_page")))
    assert not any("mail" in question.label for question in result.result.questions)
    assert not core.posts


@pytest.mark.parametrize(("answer", "sent"), [(None, True), ("form.html", False)])
async def test_a_send_click_the_page_interrupts_is_judged_by_the_page_that_follows(core, profile, tmp_path, fast, monkeypatch, answer, sent):
    """The receipt page loading under the send click makes the click itself fail: the page that follows says whether the
    application was received. Nothing is clicked again either way."""
    from jobhunt.apply import engine

    original = engine._Run._click

    async def interrupted(self, target, *, recheck=None):
        final = self.final_awaiting
        await original(self, target, recheck=recheck)
        if final:
            raise engine._Dispatched("TimeoutError")

    monkeypatch.setattr(engine._Run, "_click", interrupted)
    core.html["/site/jobs/100"] = form_page("/jobs/100")
    if answer:
        core.post_pages["/site/jobs/100"] = answer  # the answer is the form again: no receipt
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert (result.status == "submitted") is sent, (result.message, result.result.diagnostic_code)
    assert result.result.submit_clicked or sent
    assert paths(core, "/site") == ["/site/jobs/100"]  # one send, whatever the outcome


def test_a_posting_link_keeps_the_parameters_the_cleaner_does_not_know_in_core_mode_only(monkeypatch):
    from jobhunt.apply.destination import clean_url, posting_url

    url = "https://careers.example.test/offre/detail.aspx?idOffre=100&utm_source=annonce&LCID=1036"
    settings = service.get_settings()
    monkeypatch.setattr(settings, "apply_guard_mode", "strict")
    assert posting_url(url) == ""
    monkeypatch.setattr(settings, "apply_guard_mode", "core")
    assert posting_url(url) == "https://careers.example.test/offre/detail.aspx?idOffre=100"  # (tracking is still dropped)
    assert posting_url(url + "&token=" + "a" * 301) == ""
    assert clean_url(url, navigation=True) == ""  # any other link (a landing, a redirect) is judged as before


async def test_two_postings_told_apart_by_a_parameter_the_cleaner_does_not_know_are_each_sent_once(core, profile, tmp_path, fast):
    """`detail.aspx?idOffre=100` and `?idOffre=200` are two postings of one site: neither is left to the supervised mode,
    each is opened with its own parameter, and the second is not taken for the first one sent again."""
    from apply_cv_helpers import make_app, make_job
    from cv_fakes import save_confirmed

    from jobhunt.cv import service as cvs

    core.html["/site/offre/detail.aspx"] = form_page("/offre/postuler")
    master, apps = save_confirmed(profile.id), []
    for ref, title in (("100", "Ingénieur systèmes embarqués"), ("200", "Technicienne d'essais mécaniques")):
        job = make_job(profile, url=f"{CAREERS}/offre/detail.aspx?idOffre={ref}&utm_source=annonce", title=title,
                       company="Société Exemple")
        assert service._generic_enabled(job)
        (tmp_path / ref).mkdir()
        app = make_app(profile, job, tmp_path / ref, master_hash=master.content_hash)
        cvs.approve(app.id, app.current_rev)
        apps.append(app)
    for app in apps:
        result = await send(app)
        assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    opened = [path for path in core.requests if path.startswith("/site/offre/detail.aspx")]
    assert opened == ["/site/offre/detail.aspx?idOffre=100", "/site/offre/detail.aspx?idOffre=200"]
    assert paths(core, "/site") == ["/site/offre/postuler"] * 2
    again = await send(apps[0])
    assert again.status != "submitted" and len(core.posts) == 2


async def test_a_receipt_shown_on_the_same_page_inside_its_page_wide_form_is_read(core, profile, tmp_path, fast):
    """A one-click application (the account holds the CV): nothing is typed, one form wraps the whole page (its search box
    included) and the answer keeps the address. The "form of the click" is still there, yet the page says the application
    was sent; a screen reader's "page is loaded" alert is not an error banner."""
    core.html["/site/jobs/100"] = (
        '<title>Ingénieur systèmes embarqués</title><form action="/jobs/100" method="post">'
        '<label for="keywords">Mots-clés</label><input id="keywords" name="keywords">'
        '<label for="place">Lieu</label><select id="place" name="place"><option value="">Tous</option><option>Lyon</option></select>'
        '<main><h1>Ingénieur systèmes embarqués</h1><p>Votre CV enregistré sera joint à la candidature.</p>'
        '<button name="apply" value="1">Envoyer ma candidature</button></main></form>')
    core.post_pages["/site/jobs/100"] = "receipt_one_form.html"

    def one_click(snapshot):
        if not any(field.label == "Envoyer ma candidature" for field in snapshot.fields):
            return StepPlan(page_kind="other")
        return StepPlan(page_kind="form", actions=[act(snapshot, "Envoyer ma candidature", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(one_click))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert paths(core, "/site") == ["/site/jobs/100"] and store.outstanding_attempt(app.id) is None


async def test_what_an_error_banner_says_reaches_the_planner_even_far_down_the_page(core, profile, tmp_path, fast):
    """The site refuses the form and names the missing list in a banner that stands below the part of the page the planner
    reads; the list itself is not marked required and shows its "nothing chosen" option. The planner is told what the
    banner says, picks the option, and the form is sent."""
    core.html["/site/jobs/100"] = (
        '<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>'
        '<form action="/jobs/100" method="post" enctype="multipart/form-data"><label for="name">Prénom</label>'
        '<input id="name" name="first_name"><label for="level">Niveau d\'études</label><select id="level" name="level">'
        '<option value="0">Selezionare un valore</option><option value="5">Bac+5</option></select>'
        '<label for="cv">CV</label><input id="cv" type="file" name="cv"><button>Envoyer</button></form></main>')
    core.post_pages["/site/jobs/100"] = "refused_banner_far_below.html"
    seen = []

    def plan(snapshot):
        told = "THE PAGE SHOWS THIS MESSAGE" in snapshot.text and "Niveau d'études" in snapshot.text[:600]
        seen.append(told)
        level = [act(snapshot, "Niveau", "select", value="Bac+5")] if told else []
        return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"),
                                                   act(snapshot, "CV", "upload_cv", kind="file"), *level,
                                                   act(snapshot, "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code, seen)
    assert seen[0] is False and True in seen
    assert paths(core, "/site") == ["/site/jobs/100", "/site/jobs/100/retry"]
    assert b'name="level"\r\n\r\n5' in core.posts_to("/site/jobs/100/retry")[0]["body"]


async def test_what_a_floating_notice_says_about_a_refused_form_reaches_the_planner(core, profile, tmp_path, fast):
    """The site sends the form back under an "error" title and names the missing list in a notice floating over the page (a
    bare block with a close button, nothing marking it as an error). The planner is told what it says."""
    core.html["/site/jobs/100"] = (
        '<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>'
        '<form action="/jobs/100" method="post" enctype="multipart/form-data"><label for="name">Prénom</label>'
        '<input id="name" name="first_name"><label for="level">Niveau d\'études</label><select id="level" name="level">'
        '<option value="0">Selezionare un valore</option><option value="5">Bac+5</option></select>'
        '<label for="cv">CV</label><input id="cv" type="file" name="cv"><button>Envoyer</button></form></main>')
    core.post_pages["/site/jobs/100"] = "refused_floating_notice.html"
    seen = []

    def plan(snapshot):
        told = "THE PAGE SHOWS THIS MESSAGE" in snapshot.text and "Niveau d'études" in snapshot.text[:600]
        seen.append(told)
        level = [act(snapshot, "Niveau", "select", value="Bac+5")] if told else []
        return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"),
                                                   act(snapshot, "CV", "upload_cv", kind="file"), *level,
                                                   act(snapshot, "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code, seen)
    assert seen[0] is False and True in seen
    assert paths(core, "/site") == ["/site/jobs/100", "/site/jobs/100/retry"]
    assert b'name="level"\r\n\r\n5' in core.posts_to("/site/jobs/100/retry")[0]["body"]


STEPPED_FORM = """<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>
<form action="/jobs/100" method="post" enctype="multipart/form-data">
  <section id="s1"><label for="name">Prénom</label><input id="name" name="first_name">
    <label for="cv">CV</label><input id="cv" type="file" name="cv"></section>
  <section id="s2" hidden><fieldset><legend>Dans quelles régions êtes-vous mobile ?</legend>
    <label><input type="checkbox" name="r" value="0" aria-required="true"> Aucune</label>
    <label><input type="checkbox" name="r" value="1" aria-required="true"> Bretagne</label>
    <label><input type="checkbox" name="r" value="2" aria-required="true"> Occitanie</label>
    <label><input type="checkbox" name="r" value="3" aria-required="true"> Grand Est</label></fieldset>
    <label for="more">Remarque *</label><input id="more" name="more"></section>
  <button type="button" id="next">Suivant</button><button id="send" hidden>Envoyer</button></form></main>
<script>document.getElementById('next').onclick = () => {
  const first = document.getElementById('s1'), second = document.getElementById('s2');
  if (!first.hidden) { first.hidden = true; second.hidden = false; return; }
  second.hidden = true; document.getElementById('next').hidden = true; document.getElementById('send').hidden = false; };</script>"""


async def test_the_next_button_of_a_stepped_form_that_keeps_its_address_is_not_a_loop(core, profile, tmp_path, fast):
    """A multi-step form keeps one address and one "Suivant" button. Its second step holds a "tick all that apply" list
    whose every box is marked required (one is "none") and a field marked required that the site does not insist on:
    clicking "Suivant" there is the next step, not the first click made again on a page that refuses it."""
    core.html["/site/jobs/100"] = STEPPED_FORM

    def plan(snapshot):
        labels = {field.label for field in snapshot.fields}
        if "Prénom" in labels:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"),
                                                       act(snapshot, "CV", "upload_cv", kind="file"),
                                                       act(snapshot, "Suivant", "click", role="next")])
        if "Bretagne" in labels:
            ticks = [act(snapshot, region, "check") for region in ("Bretagne", "Occitanie", "Grand Est")
                     if next(field for field in snapshot.fields if field.label == region).value != "true"]
            return StepPlan(page_kind="form", actions=[*ticks, act(snapshot, "Suivant", "click", role="next")])
        return StepPlan(page_kind="form", actions=[act(snapshot, "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    body = core.posts_to("/site/jobs/100")[0]["body"]
    assert body.count(b'name="r"') == 3 and b'name="r"\r\n\r\n0' not in body


async def test_a_page_that_moves_between_the_read_and_the_typing_is_read_again(core, profile, tmp_path, fast):
    """The posting shows its form, then takes the browser to the form's own address a moment after it was read: the fields
    that were read are gone. Nothing is "to be filled by hand": the page the browser is on is read and filled."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      new MutationObserver(() => location.replace('/jobs/100/apply'))
        .observe(document.getElementById('name'), {attributes: true, attributeFilter: ['data-bp-ref']});</script>""")
    core.html["/site/jobs/100/apply"] = form_page("/jobs/100/apply")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert paths(core, "/site") == ["/site/jobs/100/apply"]


ADDED_BLOCK_FORM = """<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>
<form action="/jobs/100" method="post">
  <label for="name">Prénom</label><input id="name" name="first_name">
  <label for="cv">CV</label><input id="cv" type="file" name="cv">
  <section><h3>Formation</h3><div id="blocks"></div><button type="button" id="add">Ajouter un autre</button></section>
  <button>Envoyer</button></form></main>
<script>document.getElementById('add').onclick = () => {
  const block = document.createElement('div');
  block.innerHTML = '<label>Domaine d\\'études * <select name="field" required><option value="">Choisir</option><option>Droit</option><option>Lettres</option></select></label>'
    + '<button type="button">Supprimer</button>';
  block.querySelector('button').onclick = () => block.remove();
  document.getElementById('blocks').append(block); };</script>"""


async def test_a_block_the_run_added_and_cannot_complete_is_given_back_to_the_planner(core, profile, tmp_path, fast):
    """The run adds a second education block whose required list has no entry for the answer. That used to end the run
    ("informations manquantes"); the planner is now told which field could not be set and removes the block it added."""
    core.html["/site/jobs/100"] = ADDED_BLOCK_FORM
    told = []

    def plan(snapshot):
        labels = [field.label for field in snapshot.fields]
        told.append("could NOT set" in snapshot.text)
        if "Supprimer" in labels and told[-1]:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Supprimer", "click", role="other")])
        if "Supprimer" in labels:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Domaine", "select", value="Mécatronique"),
                                                       act(snapshot, "Envoyer", "click", role="submit")])
        if not next(field for field in snapshot.fields if field.label == "Prénom").value:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"),
                                                       act(snapshot, "CV", "upload_cv", kind="file"),
                                                       act(snapshot, "Ajouter un autre", "click", role="other")])
        return StepPlan(page_kind="form", actions=[act(snapshot, "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code, told)
    assert True in told and b"field=" not in core.posts_to("/site/jobs/100")[0]["body"]


async def test_the_submit_of_a_step_before_the_application_is_not_the_send(core, profile, tmp_path, fast):
    """A site first has a short profile created ("Submit"), then shows the application form itself. The first click was
    recorded as the send and the run ended "unconfirmed" in front of the untouched form; it is a step like any other: the
    form that follows (a CV field, new required fields still empty, no word of a receipt) is filled and sent."""
    core.html["/site/jobs/100"] = (
        '<title>Ingénieur systèmes embarqués</title><main><h1>Créer votre profil</h1>'
        '<form action="/jobs/100/profile" method="post"><label for="name">Prénom</label><input id="name" name="first_name">'
        '<button>Submit</button></form></main>')
    core.post_pages["/site/jobs/100/profile"] = "application_after_profile.html"

    def plan(snapshot):
        labels = {field.label for field in snapshot.fields}
        if "CV" not in labels:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"),
                                                       act(snapshot, "Submit", "click", role="submit")])
        return StepPlan(page_kind="form", actions=[act(snapshot, "Nom", "fill", "last_name"),
                                                   act(snapshot, "CV", "upload_cv", kind="file"),
                                                   act(snapshot, "J'accepte", "check"),
                                                   act(snapshot, "Envoyer ma candidature", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.message, result.result.diagnostic_code)
    assert paths(core, "/site") == ["/site/jobs/100/profile", "/site/jobs/100/apply"]


async def test_a_captcha_raised_by_the_send_click_pauses_the_application_and_holds_no_send(core, profile, tmp_path, fast):
    """The send click brings up a challenge and the browser sends the site nothing: the application waits for the challenge
    (it will be tried again), it is not held as a possible send that a person must check on the employer's site."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        const wall = document.createElement('div'); wall.className = 'g-recaptcha';
        wall.style.cssText = 'width:304px;height:78px;border:1px solid #999'; wall.textContent = 'Je ne suis pas un robot';
        document.querySelector('main').append(wall); });</script>""")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "needs_human" and "anti-robot" in result.message, (result.status, result.message)
    assert store.outstanding_attempt(app.id) is None and not paths(core, "/site")


async def test_a_captcha_shown_after_the_site_received_the_send_keeps_the_send_on_record(core, profile, tmp_path, fast):
    """The other way round: the click's request reached the site and a challenge came up afterwards. Something may have been
    received, so the click stays on record and the application is not tried again by itself."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        fetch('/site/jobs/100/apply', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          const wall = document.createElement('div'); wall.className = 'g-recaptcha';
          wall.style.cssText = 'width:304px;height:78px;border:1px solid #999'; wall.textContent = 'Je ne suis pas un robot';
          document.querySelector('main').append(wall); }); });</script>""")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "failed" and "Envoi non confirmé" in result.message, (result.status, result.message)
    assert store.outstanding_attempt(app.id) is not None and len(paths(core, "/site")) == 1


@pytest.mark.parametrize("standing", ["", WARNING_BOX])
async def test_a_receipt_shown_over_the_same_page_counts_when_only_the_sites_search_box_is_left(core, profile, tmp_path, fast, standing):
    """A form the site had already filled in is sent as it stands; the page keeps its address and its site-wide search box,
    the application's fields and button are gone and a notice says the application was sent. That is a receipt: the run is
    a send, not an "unconfirmed" one that someone has to check. A warning box the site keeps on every page ("beware of
    fake recruiters") stood there before the send and is not the site's answer to it: it does not veto the receipt."""
    core.html["/site/jobs/100"] = (
        '<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>' + standing +
        '<form id="search" action="/search"><label for="words">Mots clés</label><input id="words" name="q">'
        '<label for="contract">Type contrat</label><select id="contract" name="c"><option value="">Veuillez sélectionner</option>'
        '<option>Stage</option></select><label for="place">Localisation du poste</label><input id="place" name="place"></form>'
        '<form id="application" action="/jobs/100/apply" method="post">'
        '<label for="first">Prénom</label><input id="first" name="first_name" value="Camille" required>'
        '<label for="last">Nom</label><input id="last" name="last_name" value="Exemple" required>'
        '<label for="mail">E-mail</label><input id="mail" name="email" type="email" value="camille@example.test" required>'
        '<label for="phone">Téléphone</label><input id="phone" name="phone" value="0100000000">'
        '<label for="town">Ville</label><input id="town" name="town" value="Testville">'
        '<button>Enregistrer</button></form></main>'
        """<script>document.getElementById('application').addEventListener('submit', (event) => { event.preventDefault();
          fetch('/site/jobs/100/apply', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
            event.target.remove();
            const notice = document.createElement('div');
            notice.style.cssText = 'position:fixed;top:10px;left:10px;width:600px;padding:8px;background:#fff;border:1px solid #999';
            notice.textContent = "Vos données personnelles sont correctement enregistrées. Votre candidature à l'offre REF-100 a bien été envoyée";
            document.body.append(notice);
            document.querySelector('main').insertAdjacentHTML('beforeend', '<p>Gestion des erreurs et des modes dégradés du calculateur.</p>'); }); });
        </script>""")
    plan = lambda snapshot: StepPlan(page_kind="form", actions=[act(snapshot, "Enregistrer", "click", role="submit")])  # noqa: E731
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message)
    assert len(paths(core, "/site")) == 1 and store.outstanding_attempt(app.id) is None


async def test_a_receipt_left_by_the_click_that_used_the_last_step_is_read_and_counts_as_the_send(core, profile, tmp_path, fast, monkeypatch):
    """A wizard whose last "next" click sends the application, clicked on the last step the run was allowed: the page it left
    is read once. It shows no form and says the application was taken into account, so the run is a send - it used to end
    "too many steps" with nothing on record, and the application was started again at the next pass."""
    monkeypatch.setattr(service, "TRUSTING_MIN_STEPS", 1)
    monkeypatch.setattr(service.get_settings(), "apply_max_steps", 1)
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        fetch('/site/jobs/100/apply', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          document.querySelector('main').innerHTML = '<h1>Votre candidature a été prise en compte</h1>'; }); });</script>""").replace(
        "<button>Envoyer</button>", "<button>Suivant</button>")
    plan = lambda snapshot: StepPlan(page_kind="form", actions=[  # noqa: E731
        act(snapshot, "Prénom", "fill", "first_name"), act(snapshot, "CV", "upload_cv", kind="file"),
        act(snapshot, "Suivant", "click", role="next")])
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message)
    assert len(paths(core, "/site")) == 1 and store.outstanding_attempt(app.id) is None


async def test_a_passwordless_sign_in_waits_for_the_mailed_link_and_resumes_signed_in(core, profile, tmp_path, fast, monkeypatch):
    """A site without passwords: the sign-in asks for the e-mail only and says a link is on its way. The link is read from
    the mailbox (only a sign-in link is asked for), opened, and the application is made from the posting, signed in. The
    run used to end as a possible send to check, on the page that announces the link."""
    from jobhunt.apply import mail

    signed_out = ('<title>Ingénieur systèmes embarqués</title><main><h1>Ingénieur systèmes embarqués</h1>'
                  '<button type="button" id="open">Se connecter</button>'
                  '<div role="dialog" id="box" hidden><h2>Connexion</h2><p id="said"></p><form id="login">'
                  '<label for="mail">E-mail</label><input id="mail" type="email" name="email" required><button>Valider</button></form></div></main>'
                  """<script>document.getElementById('open').onclick = () => { document.getElementById('box').hidden = false; };
                  document.getElementById('login').addEventListener('submit', (event) => { event.preventDefault();
                    fetch('/login', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
                      document.getElementById('said').textContent = 'Si un compte est associé à cet email, vous recevrez un lien pour vous connecter.'; }); });
                  </script>""")
    core.html["/site/jobs/100"] = signed_out
    asked = []

    async def poll(address, bound_url, started, *, links_only=False, sign_in=False):
        asked.append(sign_in)
        return (mail.Verification("link", f"{CAREERS}/login-link/1?signature=fixture"), None) if sign_in else (None, "email_not_found")

    async def open_link(context, bound_url, link, recheck):
        assert "/login-link/" in link and not await recheck()
        core.html["/site/jobs/100"] = form_page("/jobs/100")  # (the session is signed in from here on)
        return True

    monkeypatch.setattr(mail, "provider", lambda address: ("imap.example.test", 993))
    monkeypatch.setattr(mail, "poll", poll)
    monkeypatch.setattr(mail, "open_link", open_link)

    def plan(snapshot):
        labels = {field.label for field in snapshot.fields}
        if "CV" in labels:
            return entry_form(snapshot)
        if "Valider" in labels and any(field.kind == "email" for field in snapshot.fields):
            return StepPlan(page_kind="account_login", actions=[act(snapshot, "E-mail", "fill", "account_email"),
                                                                act(snapshot, "Valider", "click", role="login")])
        return StepPlan(page_kind="job_page", actions=[act(snapshot, "Se connecter", "click", role="open_form")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message, [(x.page_kind, x.note, x.clicked) for x in result.result.steps])
    assert asked == [True] and paths(core, "/site") == ["/site/login", "/site/jobs/100"]


async def test_a_send_left_unconfirmed_says_in_its_trace_which_check_failed(core, profile, tmp_path, fast):
    """The page that follows the send click says nothing of a receipt: the run is held as a possible send, and its last
    step notes what was looked at (form, field errors, banners, receipt wording) so the cause can be read afterwards."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        fetch('/jobs/100/apply', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          document.querySelector('main').innerHTML = '<h1>Nos offres</h1><p>Retrouvez toutes nos offres de stage.</p>'; }); });</script>""")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "failed" and "Envoi non confirmé" in result.message, (result.status, result.message)
    from pathlib import Path

    note = json.loads((Path(result.out_dir) / "failure-steps.json").read_text(encoding="utf-8"))[-1]["note"]
    assert "envoi non confirmé : " in note and "texte de réception non lu" in note and "formulaire encore présent" not in note, note


async def test_a_send_the_site_is_still_working_on_is_watched_until_its_receipt(core, profile, tmp_path, fast, monkeypatch):
    """The send button reads "Submitting..." for longer than the usual wait before the receipt shows: the run keeps watching
    while the site shows the send in progress, and ends as a send - it used to leave on "unconfirmed" and close the window
    on a send still under way."""
    from jobhunt.apply import engine

    monkeypatch.setattr(engine, "TRUSTING_OBSERVE_S", 1.0)
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        const button = event.target.querySelector('button'); button.disabled = true; button.textContent = 'Submitting...';
        const data = new FormData(event.target);
        setTimeout(() => fetch('/jobs/100/apply', {method: 'POST', body: data}).catch(() => {}).finally(() => {
          document.querySelector('main').innerHTML = '<h1>Merci</h1><p>Votre candidature a bien été envoyée.</p>'; }), 2600); });</script>""")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.status, result.message)
    assert len(paths(core, "/site")) == 1 and store.outstanding_attempt(app.id) is None


@pytest.mark.parametrize(("host", "status"), [("tracker.thirdparty.test", "needs_human"), ("cdn.thirdparty.test", "failed")])
async def test_a_send_held_back_by_an_invisible_bot_check_is_a_challenge_pause(core, profile, tmp_path, fast, monkeypatch, host, status):
    """The click only starts an invisible bot check: the button stays on "Submitting...", the browser talks to the check's
    host and sends the site nothing. Nothing was sent: the application waits like one stopped by a challenge, it is not
    held as a possible send. The same silence with a write to any OTHER third party stays a possible send."""
    from jobhunt.apply import destination, engine

    monkeypatch.setattr(engine, "TRUSTING_OBSERVE_S", 0.6)
    monkeypatch.setattr(destination, "BOT_CHECK_HOSTS", (*destination.BOT_CHECK_HOSTS, "tracker.thirdparty.test"))
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        const button = event.target.querySelector('button'); button.disabled = true; button.textContent = 'Submitting...';
        fetch('https://%s/check', {method: 'POST', body: 'token', mode: 'no-cors'}).catch(() => {}); });</script>""" % host)
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == status, (result.status, result.message)
    assert not paths(core, "/site") and (store.outstanding_attempt(app.id) is None) is (status == "needs_human")


@pytest.mark.parametrize("standing", ["", WARNING_BOX])
async def test_a_form_that_comes_back_under_an_error_banner_was_refused_whatever_its_button_now_says(core, profile, tmp_path, fast, standing):
    """The site answers the send with the same form under "there is a problem, check and try again", and its send button
    now reads otherwise: nothing was received. The send record is withdrawn and the form is corrected and sent again - the
    run used to be held as a possible send because the button's words had changed."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      let tries = 0;
      document.querySelector('form').addEventListener('submit', (event) => { tries += 1;
        if (tries > 1) return;   // (the second send goes through)
        event.preventDefault();
        fetch('/jobs/100/check', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          const banner = document.createElement('div'); banner.setAttribute('role', 'alert');
          banner.textContent = 'Oups, il y a un problème. Veuillez vérifier toutes les informations avant de réessayer.';
          document.querySelector('main').prepend(banner);
          event.target.querySelector('button').textContent = 'Envoyer de nouveau'; }); });</script>""" + standing)

    def plan(snapshot):
        again = any(field.kind == "button" and field.label == "Envoyer de nouveau" for field in snapshot.fields)
        return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"), act(snapshot, "CV", "upload_cv", kind="file"),
                                                   act(snapshot, "Envoyer de nouveau" if again else "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message)
    assert paths(core, "/site") == ["/site/jobs/100/check", "/site/jobs/100"]


async def test_a_list_that_does_not_offer_the_recorded_answer_ends_as_a_question_and_is_not_tried_again(core, profile, tmp_path, fast,
                                                                                                        monkeypatch):
    """The site requires a choice in a list that does not hold the candidate's answer and refuses the form without it.
    The run stops at that first refusal with the list as a question to the candidate (its entries offered), instead of
    sending the form three times; and the pause is not tried again by the next passes until the question is answered."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      const form = document.querySelector('form');
      form.querySelector('button').insertAdjacentHTML('beforebegin', '<label for="nat">Nationalité</label><select id="nat" name="nationality">'
        + '<option value="">Sélectionner une valeur</option><option>France</option><option>Belgique</option></select>');
      form.addEventListener('submit', (event) => { event.preventDefault();
        fetch('/jobs/100/check', {method: 'POST', body: new FormData(form)}).catch(() => {}).finally(() => {
          if (document.querySelector('[role=alert]')) return;
          const banner = document.createElement('div'); banner.setAttribute('role', 'alert');
          banner.textContent = "Veuillez renseigner le champ 'Nationalité'."; document.querySelector('main').prepend(banner); }); });</script>""")
    plan = lambda snapshot: StepPlan(page_kind="form", actions=[  # noqa: E731
        act(snapshot, "Prénom", "fill", "first_name"), act(snapshot, "CV", "upload_cv", kind="file"),
        act(snapshot, "Nationalité", "select", "nationality"), act(snapshot, "Envoyer", "click", role="submit")])
    from jobhunt.apply.facts import save_answers

    save_answers(profile.id, {"nationality": "Exemplelandaise"})  # (recorded, and not in the site's list)
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "needs_input" and result.result.diagnostic_code == "answer_not_offered", (result.status, result.message)
    asked = result.result.questions
    assert [(question.label, question.options) for question in asked] == [("Nationalité", ["France", "Belgique"])]
    assert paths(core, "/site") == ["/site/jobs/100/check"] and store.outstanding_attempt(app.id) is None
    monkeypatch.setattr(service.get_settings(), "apply_retry_stale_pauses", True)
    monkeypatch.setattr(store, "ENGINE_RETRY_EPOCH", "2099-01-01T00:00:00+00:00")
    assert not store.stale_engine_pause(store.get_run(result.id))


async def test_a_refused_form_shown_again_under_another_query_string_is_still_the_refused_form(core, profile, tmp_path, fast):
    """The platform answers the send with the same form under its error banner and rewrites its own parameters in the
    address. Same page, same form, a stated error: nothing was received, the form is corrected and sent again - it used
    to be held as a possible send because the address had "changed"."""
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      let tries = 0;
      document.querySelector('form').addEventListener('submit', (event) => { tries += 1;
        if (tries > 1) return;   // (the second send goes through)
        event.preventDefault();
        fetch('/jobs/100/check', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          history.replaceState(null, '', location.pathname + '?mobile=false&needsRedirect=false');
          const banner = document.createElement('div'); banner.setAttribute('role', 'alert');
          banner.textContent = "Erreur : données non valides. Pays de l'adresse : obligatoire."; document.querySelector('main').prepend(banner); }); });</script>""")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.status, result.message)
    assert paths(core, "/site") == ["/site/jobs/100/check", "/site/jobs/100"]


async def test_the_button_that_only_ends_the_profile_step_of_a_wizard_is_not_the_send(core, profile, tmp_path, fast):
    """A two-step application: the profile page (with the CV) ends on "Mettre à jour le profil et terminer", which the plan
    took for the send; the site then shows the job's own questions under the same address but for its last segment. That
    is the next step, not a receipt: the questions are answered and sent, and only then is the application received."""
    step = ('<title>{title}</title><main><h1>{title}</h1><form action="{action}" method="post" enctype="multipart/form-data">{fields}'
            '<button>{button}</button></form></main>')
    core.html["/site/jobs/100/candidate"] = step.format(
        title="Profil du candidat", action="/jobs/100/candidate", button="Mettre à jour le profil et terminer",
        fields='<label for="name">Prénom</label><input id="name" name="first_name"><label for="cv">CV</label><input id="cv" type="file" name="cv">')
    core.post_redirects["/site/jobs/100/candidate"] = "/jobs/100/questions"
    core.html["/site/jobs/100/questions"] = step.format(
        title="Questions spécifiques au poste", action="/jobs/100/questions", button="Envoyer ma candidature",
        fields='<label for="school">Établissement *</label><input id="school" name="school" required>')

    def plan(snapshot):
        labels = {field.label for field in snapshot.fields}
        if "CV" in labels:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"), act(snapshot, "CV", "upload_cv", kind="file"),
                                                       act(snapshot, "Mettre à jour le profil", "click", role="submit")])
        return StepPlan(page_kind="form", actions=[act(snapshot, "Établissement", "fill", "first_name"),
                                                   act(snapshot, "Envoyer ma candidature", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100/candidate")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message)
    assert paths(core, "/site") == ["/site/jobs/100/candidate", "/site/jobs/100/questions"]


@pytest.mark.parametrize("auto", [True, False, "verify"])
async def test_an_application_the_site_completes_through_a_mailed_link_is_confirmed_there(core, profile, tmp_path, fast, monkeypatch, auto):
    """After the send the site says: "click the verification link in the e-mail to complete your application". The link is
    read from the mailbox and its page shown in the application's window; the site completes the application there - by
    itself, or through the page's one "continue" button - and says so. The run is a send. It used to stop "unconfirmed"
    on the page that asks for the link, and the application stayed incomplete until someone clicked the mail."""
    from jobhunt.apply import engine, mail

    monkeypatch.setattr(engine, "TRUSTING_OBSERVE_S", 3.0)
    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        fetch('/jobs/100/apply', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          document.querySelector('main').innerHTML = '<h1>Vérifiez votre adresse e-mail</h1><p>Nous vous avons envoyé un e-mail. '
            + "Veuillez cliquer sur le lien de vérification dans l'e-mail pour compléter la candidature.</p>"; }); });</script>""")
    done = ("fetch('/jobs/100/confirm', {method: 'POST', body: 'ok'}).catch(() => {}).finally(() => { document.querySelector('main').innerHTML = "
            "'<h1>Merci !</h1><p>Votre candidature a bien été envoyée.</p>'; });")
    core.html["/site/jobs/100/applications/confirm_email/fixture"] = (
        '<title>Confirmation</title><main><h1>Confirmez votre candidature</h1><p>Sans redirection automatique, merci de '
        'cliquer sur le bouton ci-dessous pour continuer.</p><button type="button" id="go">'
        # (one platform words its button "verify your e-mail address", beside the site's own skip link and menu)
        + ("Vérifiez votre adresse email" if auto == "verify" else "Continuer") + '</button></main>'
        + ('<a href="#go">Passer au contenu principal</a><button type="button">Menu carrière</button>' if auto == "verify" else "") + '<script>'
        + (done if auto is True else f"document.getElementById('go').onclick = () => {{ {done} }};") + "</script>")
    asked = []

    async def poll(address, bound_url, started, *, links_only=False, sign_in=False):
        asked.append((links_only, sign_in))
        return mail.Verification("link", f"{CAREERS}/jobs/100/applications/confirm_email/fixture"), None

    monkeypatch.setattr(mail, "provider", lambda address: ("imap.example.test", 993))
    monkeypatch.setattr(mail, "poll", poll)
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.status, result.message)
    assert asked == [(False, False)] and paths(core, "/site") == ["/site/jobs/100/apply", "/site/jobs/100/confirm"]
    assert store.outstanding_attempt(app.id) is None


async def test_a_mailed_link_that_never_comes_is_said_in_the_trace(core, profile, tmp_path, fast, monkeypatch):
    """The site asks to follow a mailed link and no such mail is found: the send stays unconfirmed, and the last step says
    why the confirmation was given up, so the next reading of the run does not have to guess."""
    from pathlib import Path

    from jobhunt.apply import mail

    core.html["/site/jobs/100"] = form_page("/jobs/100", """<script>
      document.querySelector('form').addEventListener('submit', (event) => { event.preventDefault();
        fetch('/jobs/100/apply', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          document.querySelector('main').innerHTML = '<h1>Vérifiez votre adresse e-mail</h1><p>Nous vous avons envoyé un e-mail. '
            + "Veuillez cliquer sur le lien de vérification dans l'e-mail pour compléter la candidature.</p>"; }); });</script>""")

    async def poll(address, bound_url, started, *, links_only=False, sign_in=False):
        return None, "email_not_found"

    monkeypatch.setattr(mail, "provider", lambda address: ("imap.example.test", 993))
    monkeypatch.setattr(mail, "poll", poll)
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status != "submitted"
    note = json.loads((Path(result.out_dir) / "failure-steps.json").read_text(encoding="utf-8"))[-1]["note"]
    assert "candidature à confirmer par e-mail : aucun lien reçu (email_not_found)" in note, note


async def test_a_page_read_between_two_steps_is_read_again_not_taken_for_a_question(core, profile, tmp_path, fast, monkeypatch):
    """A wizard on one address: after "Suivant" the button goes at once while the old fields stay until the next step has
    loaded. Read at that moment, the page holds no way on and the plan can only name the missing button. That is a page
    between two steps: it is read again after a pause and the next step is filled and sent. The run used to stop there
    with "informations requises" for a button nobody can answer."""
    from jobhunt.apply import engine
    from jobhunt.apply.types import Question

    monkeypatch.setattr(engine, "TRANSIT_WAIT_S", 2.0, raising=False)
    core.html["/site/jobs/100"] = """<title>Candidature</title><main><h1>Mes informations</h1><div id="step">
      <label for="name">Prénom</label><input id="name" name="first_name"><label for="cv">CV</label><input id="cv" type="file" name="cv">
      <button type="button" id="next">Suivant</button></div></main><script>
      document.getElementById('next').onclick = (event) => { event.target.remove(); setTimeout(() => {
        document.querySelector('h1').textContent = 'Mon expérience';
        document.getElementById('step').innerHTML = '<form action="/jobs/100/apply" method="post">'
          + '<label for="school">Établissement *</label><input id="school" name="school" required><button>Envoyer</button></form>';
      }, 3000); };</script>"""
    seen = []

    def plan(snapshot):
        labels = {field.label for field in snapshot.fields}
        if "CV" in labels and "Suivant" in labels:
            seen.append("first")
            return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"), act(snapshot, "CV", "upload_cv", kind="file"),
                                                       act(snapshot, "Suivant", "click", role="next")])
        if "CV" in labels:
            seen.append("between")
            return StepPlan(page_kind="form", unknown=[Question(label="Suivant", kind="button", required=True)])
        seen.append("second")
        return StepPlan(page_kind="form", actions=[act(snapshot, "Établissement", "fill", "first_name"),
                                                   act(snapshot, "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message, seen)
    assert "between" in seen and seen[-1] == "second" and paths(core, "/site") == ["/site/jobs/100/apply"]


@pytest.mark.parametrize("target", ['target="_blank" rel="noopener noreferrer"', ""])
async def test_the_employers_own_site_opened_from_the_posting_is_part_of_the_flow(core, profile, tmp_path, fast, target):
    """The posting is published on a partner's page whose "Postuler" opens the employer's own careers site, on another
    domain, in a new tab. That site was reached from the posting by a plain navigation: its "apply" button and its form are
    the employer's flow. The click on that button was refused ("site non reconnu") and the run ended "à envoyer en mode
    supervisé", because a tab opened without an opener was not counted as reached from the posting."""
    core.html["/site/jobs/100"] = ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                   f'<a href="https://forms.untrusted.test/job/100" {target}>Postuler</a></main>')
    core.html["/untrusted/job/100"] = ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                       '<a href="/job/100/apply">Postuler maintenant</a></main>')
    core.html["/untrusted/job/100/apply"] = form_page("/job/100/apply")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "submitted", (result.status, result.message)
    assert [post["path"] for post in core.posts] == ["/untrusted/job/100/apply"]


async def test_a_job_board_opened_from_the_posting_is_a_blocked_link_not_a_send_left_to_a_person(core, profile, tmp_path, fast, monkeypatch):
    """The posting's "Postuler" opens a job board in a new tab: nothing of the candidate goes there. The run says so - the
    link is unusable - instead of ending "à envoyer en mode supervisé", an ending the owner has ruled out."""
    from jobhunt.apply import autonomous

    board = autonomous.is_aggregator
    monkeypatch.setattr(autonomous, "is_aggregator", lambda url: "forms.untrusted.test" in (url or "") or board(url))
    core.html["/site/jobs/100"] = ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                   '<a href="https://forms.untrusted.test/job/100" target="_blank" rel="noopener">Postuler</a></main>')
    core.html["/untrusted/job/100"] = ('<title>Ingénieur</title><main><h1>Ingénieur systèmes embarqués</h1>'
                                       '<a href="/job/100/apply">Postuler maintenant</a></main>')
    core.html["/untrusted/job/100/apply"] = form_page("/job/100/apply")
    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await send(app)
    assert result.status == "blocked" and result.result.untrusted_host == "forms.untrusted.test", (result.status, result.message)
    assert "supervis" not in result.message and not core.posts


async def test_a_last_step_that_keeps_the_address_and_comes_answered_by_default_is_still_to_send(core, profile, tmp_path, fast):
    """Three steps under one address. The second ends on "Envoyer", which the plan clicks and the engine records as the
    send; the site then shows a third step - other required questions, answered by default, and its own "Envoyer". That
    is the application still to send, not a receipt that failed to come: the run used to stop "unconfirmed" there, twice."""
    core.html["/site/jobs/100"] = """<title>Candidature</title><main><h1>Questions pour le poste</h1>
      <form id="step" action="/jobs/100/step2" method="post" enctype="multipart/form-data">
      <label for="name">Prénom</label><input id="name" name="first_name"><label for="cv">CV</label><input id="cv" type="file" name="cv">
      <button>Envoyer</button></form></main><script>
      document.getElementById('step').addEventListener('submit', (event) => { event.preventDefault();
        fetch('/jobs/100/step2', {method: 'POST', body: new FormData(event.target)}).catch(() => {}).finally(() => {
          document.querySelector('main').innerHTML = '<h1>Questions supplémentaires requises pour le poste</h1>'
            + '<form action="/jobs/100/apply" method="post"><label for="heard">Comment avez-vous entendu parler de ce poste ? *</label>'
            + '<select id="heard" name="heard" required><option selected>Site carrières</option><option>Autre</option></select>'
            + '<label for="other">Si autre, veuillez préciser *</label><select id="other" name="other" required>'
            + '<option selected>Non applicable</option><option>Salon</option></select><button>Envoyer</button></form>'; }); });</script>"""
    seen = []

    def plan(snapshot):
        labels = {field.label for field in snapshot.fields}
        seen.append("second" if "CV" in labels else "third")
        if "CV" in labels:
            return StepPlan(page_kind="form", actions=[act(snapshot, "Prénom", "fill", "first_name"), act(snapshot, "CV", "upload_cv", kind="file"),
                                                       act(snapshot, "Envoyer", "click", role="next")])
        return StepPlan(page_kind="form", actions=[act(snapshot, "Envoyer", "click", role="submit")])

    _, app = approved(profile, tmp_path, f"{CAREERS}/jobs/100")
    result = await service.run(app.id, mode="submit", trigger="user", headless=True, planner=ScriptedPlanner(plan))
    assert result.status == "submitted", (result.status, result.message, seen)
    assert seen[-1] == "third" and paths(core, "/site") == ["/site/jobs/100/step2", "/site/jobs/100/apply"]


def test_two_links_that_carry_different_requisition_numbers_are_two_openings(monkeypatch):
    """An employer publishes two internships with close titles, one seen on its careers site and one on its platform space.
    Each link carries the employer's own requisition number and the numbers differ: two openings, not a possible double
    send. The second one used to wait for a person's "ce n'est pas un doublon", which nobody gives in an automatic pass."""
    site = "https://careers.example.test/fr/fr/job/R0342603/Stage-Ingenieur-DevOps-Cloud"
    space = "https://exampleco.wd3.myworkdayjobs.com/Careers/job/Brest/STAGE---Ingenieur-DevOps_R0345122-1"
    assert store._other_posting(site, space) and store._other_posting(space, site)
    # the same number on both sites is one opening; so may be links that carry no such number, or numbers of two kinds
    assert not store._other_posting(site, "https://exampleco.wd3.myworkdayjobs.com/Careers/job/Nice/Stage-DevOps-Cloud_R0342603-1")
    assert not store._other_posting(site, "https://www.example.test/fr-fr/jobs/560604-fr_FR/")
    assert not store._other_posting("https://careers.example.test/job/Paris-Stage-DevOps/1438348533/", "https://www.example.test/fr-fr/jobs/560604-fr_FR/")
    assert not store._other_posting(site, "https://exampleco.wd3.myworkdayjobs.com/Careers/job/Brest/Stage_JR0345122")
    monkeypatch.setattr(service.get_settings(), "apply_hold_similar_roles", True)  # (the owner's switch holds them again)
    assert not store._other_posting(site, space)
