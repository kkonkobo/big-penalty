"""Runtime settings. Everything on disk lives under JOBHUNT_DATA_DIR (on the SSD)."""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator


class Settings(BaseModel):
    data_dir: Path
    anthropic_api_key: str | None = Field(default=None, repr=False, exclude=True)
    openai_api_key: str | None = Field(default=None, repr=False, exclude=True)
    llm_providers: list[str] = Field(default_factory=lambda: ["anthropic", "openai"])
    openai_planner_model: str = "gpt-6-luna"
    openai_scoring_model: str = "gpt-6.1-sol"
    planner_effort: str = "medium"
    scoring_effort: str = "medium"
    openai_planner_effort: str = "low"
    openai_scoring_effort: str = "low"
    firecrawl_api_key: str | None = None
    # Web search of the origin resolver (step 5). Serper (SERPER_API_KEY, Google results, ~1 credit a query) is tried first,
    # Firecrawl (2 credits a search) when Serper is absent or errors, DuckDuckGo (free, often blocked) last.
    serper_api_key: str | None = Field(default=None, repr=False, exclude=True)
    search_paid_per_job: int = 2  # JOBHUNT_SEARCH_PAID_PER_JOB: paid queries per posting; the rest go to DuckDuckGo
    search_paid_budget_per_run: int = 300  # JOBHUNT_SEARCH_PAID_BUDGET: paid queries per run, then free search only
    search_cache_days: float = 14  # JOBHUNT_SEARCH_CACHE_DAYS: paid results reused this long (empty answers: 3 days)
    # External command returning a LinkedIn job as JSON (JOBHUNT_LINKEDIN_DETAIL_CMD): "auto" = treg when installed,
    # "off" = disabled, else a template with {id} (split with shlex, never run through a shell).
    linkedin_detail_cmd: str = "auto"
    linkedin_detail_max_per_run: int = 150  # JOBHUNT_LINKEDIN_DETAIL_MAX_PER_RUN: detail calls of one search run
    france_travail_client_id: str | None = None
    france_travail_client_secret: str | None = None
    labonnealternance_api_key: str | None = None
    # Claude models. Default is Opus 5.5 everywhere; set JOBHUNT_SCORING_MODEL=claude-haiku-5-5
    # to make bulk scoring ~40x cheaper.
    planner_model: str = "claude-opus-5-5"
    scoring_model: str = "claude-opus-5-5"
    writer_model: str = "claude-opus-5-5"
    # CV import + tailoring + cover letters (JOBHUNT_CV_MODEL, else JOBHUNT_PLANNER_MODEL, else Sonnet 5.5: half the Opus price)
    cv_model: str = "claude-sonnet-5-5"
    cv_effort: str = "medium"
    # Apply-form planner, one call per form step (JOBHUNT_APPLY_PLANNER_MODEL / _EFFORT). Sonnet 5.5 costs about half of
    # Opus 5.5 per step; the engine still validates every action and the answer verifier re-checks every deduction.
    apply_planner_model: str = "claude-sonnet-5-5"
    apply_planner_effort: str = "medium"
    # Rehearsals (dry runs) reuse the plan of an identical inspection prompt for this many days (0 = never).
    # Inspection prompts hold field labels and fact keys only; a change of page, facts, rules or model is a new prompt.
    apply_plan_cache_days: float = 7
    # CV data (master CV, job ad, tailored text) may be sent to the next provider when the first one fails.
    # JOBHUNT_CV_ALLOW_FAILOVER=0 keeps it with the FIRST enabled provider only (the verifier then uses it too).
    cv_allow_failover: bool = True
    # Overall deadline of ONE structured() call (all retries + provider failover), seconds (JOBHUNT_LLM_DEADLINE_S).
    llm_deadline_s: float = 180.0
    # One JSON line per LLM call (tokens, model, call site, estimated cost) in <data_dir>/logs/llm-usage.jsonl
    # (JOBHUNT_LLM_USAGE_LOG=0 disables it). Counts only, never prompt text: `jobhunt llm-usage` sums it up.
    llm_usage_log: bool = True
    # Subscription CLIs (src/jobhunt/llm_cli.py). Each task runs "cli" (Codex CLI first, then Claude Code, then the API as a
    # backup) or "api"; the per-task choice is made in the UI (page "IA", <data_dir>/llm-routing.json). JOBHUNT_LLM_ROUTE is
    # the default for tasks never set there. JOBHUNT_LLM_CLI=0 removes the CLIs entirely (API only, e.g. on a machine
    # without them).
    llm_cli_enabled: bool = True
    llm_route_default: str = "cli"
    codex_cli_model: str = "gpt-6.2-sol"
    codex_cli_effort: str = "low"  # forms, scoring, search planning, verifications (benchmarked: low = medium)
    codex_cli_cv_effort: str = "medium"  # CV import, tailoring, cover letters
    codex_cli_bin: str | None = None  # None = `codex` on PATH, else the ChatGPT app's bundled CLI
    claude_cli_bin: str | None = None  # None = `claude` on PATH
    # Optional dedicated Codex home (its own `codex login`): nothing at all is written to ~/.codex then.
    codex_home: Path | None = None
    cli_max_parallel: int = 3  # concurrent CLI processes per provider (Codex fails transiently above ~10)
    cli_timeout_s: float = 120.0  # one CLI call; the API backup still fits in llm_deadline_s
    # Milestone 2b: apply on the company's own ATS. apply_auto is the master switch of AUTOMATIC sending (off by default).
    apply_auto: bool = False  # JOBHUNT_APPLY_AUTO
    apply_daily: bool = False  # JOBHUNT_APPLY_DAILY: the daily run prepares CVs (and sends, if apply_auto) after the search
    apply_auto_min_score: float = 60  # JOBHUNT_APPLY_AUTO_MIN_SCORE
    apply_daily_cap: int = 40
    apply_autonomous: bool = True
    apply_guard_mode: str = "core"  # JOBHUNT_APPLY_GUARD_MODE: core (browser-like, two core rules) | strict (every posting/entry proof)
    apply_network_filter: bool = False  # JOBHUNT_APPLY_NETWORK_FILTER=1: core mode aborts third-party writes after data entry
    apply_fill_mode: str = "planner"  # JOBHUNT_APPLY_FILL_MODE: planner (core mode fills what the planner maps) | strict (every validation layer)
    # JOBHUNT_APPLY_RETRY_VERIFIED_NOT_SENT=1: an application whose uncertain send was settled "not sent" may be sent again by
    # the automatic pass (default: only by hand, in supervised mode)
    apply_retry_verified_not_sent: bool = False
    # JOBHUNT_APPLY_SEND_FLAGGED_CV=1: what the CV checks say about the CONTENT (a term or a claim not found in the master CV,
    # the AI verifier's "hard fact" / failed verdict) no longer keeps a revision from automatic approval and sending; the
    # technical conditions stay (verifier ran, one-page PDF intact, master confirmed and unchanged, revision approved)
    apply_send_flagged_cv: bool = False
    # JOBHUNT_APPLY_RETRY_PAUSES=1: a "needs a human" pause older than the retry epoch that never reached the send click is
    # tried again by the automatic pass (default: it waits for the candidate). A CAPTCHA pause always waits.
    apply_retry_stale_pauses: bool = False
    # JOBHUNT_APPLY_HOST_PAUSE=1: after two failed or unconfirmed autonomous attempts in a row on a site, the automatic pass
    # leaves that site's other applications to the supervised mode (default: it keeps sending; each application still stops
    # after its own two failures and is never sent twice)
    apply_host_pause: bool = False
    # JOBHUNT_APPLY_HOLD_SIMILAR_ROLES=1: an application whose title is close to one already sent to the same employer waits
    # for "ce n'est pas un doublon", even when both postings have their own link on the same career site (default: two
    # links on one site are two openings and both are sent; the same posting is still never sent twice)
    apply_hold_similar_roles: bool = False
    # Owner (2026-12-04): job boards recognised as application platforms. A posting that takes the application on the
    # board's own form (APEC: `typeCandidature` EMAIL_ONLY / EMAIL_URL, see `pipeline._apec_second_pass`) gets its page on
    # the board as its link, and the automatic pass applies there with one account per profile, like on an employer's
    # site. Hellowork's form stands on every posting page (it takes the application, or hands the candidate over to the
    # recruiter's site): a Hellowork posting without an employer link gets its Hellowork page as its link
    # (`pipeline._board_form_links`). JOBHUNT_APPLY_PLATFORMS: comma-separated names (known: apec, hellowork); empty = none,
    # such postings stay without a link.
    apply_platforms: tuple[str, ...] = ("apec", "hellowork")
    # Owner (2026-12-04): applying again and again to the same company makes no sense, even for another role.
    # JOBHUNT_APPLY_COMPANY_CAP: applications the automatic pass sends to one employer (a group and its divisions count
    # together, see `jobhunt.employers`) within JOBHUNT_APPLY_COMPANY_WINDOW_DAYS rolling days. The pass also goes round by
    # round (every employer gets a first application before any employer gets a second one; score x freshness inside a
    # round) and the web search for employer links leaves out the employers that already have their share. 0 = no cap and
    # no rounds: score x freshness alone, as before. A send made by hand is never capped.
    apply_company_cap: int = 3
    apply_company_window_days: int = 30
    # JOBHUNT_APPLY_MAX_AGE_DAYS: oldest job (effective posting date) an application may still be sent to. The search and
    # the shortlist keep their own 14-day freshness window; this one only governs sending.
    apply_max_age_days: int = 14
    apply_prepare_min_score: float = 60  # JOBHUNT_APPLY_PREPARE_MIN_SCORE: the daily run prepares a CV for jobs at/above it
    apply_prepare_daily_cap: int = 15  # JOBHUNT_APPLY_PREPARE_DAILY_CAP
    apply_max_steps: int = 12  # JOBHUNT_APPLY_MAX_STEPS: pages per run
    apply_cv_retries: int = 2  # JOBHUNT_APPLY_CV_RETRIES: automatic CV regenerations per application when the revision has blocking errors
    apply_captcha_wait_s: float = 180  # JOBHUNT_APPLY_CAPTCHA_WAIT_S: a VISIBLE browser keeps the page open this long for a CAPTCHA
    headless: bool = False  # headful by default: lets a human solve CAPTCHAs and looks like a real user
    min_delay_s: float = 2.0  # per-domain minimum delay between requests
    max_delay_s: float = 6.0

    @field_validator("llm_providers", mode="before")
    @classmethod
    def validate_providers(cls, value):
        names = value.split(",") if isinstance(value, str) else value
        names = list(dict.fromkeys(name.strip().lower() for name in names if name.strip()))
        if any(name not in {"anthropic", "openai"} for name in names):
            raise ValueError("JOBHUNT_LLM_PROVIDERS accepts only anthropic,openai")
        return names

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobhunt.sqlite3"

    @property
    def browser_profiles_dir(self) -> Path:
        return self.data_dir / "browser-profiles"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def applications_dir(self) -> Path:
        return self.data_dir / "applications"


def configured_data_dir() -> Path:
    return Path(os.environ.get("JOBHUNT_DATA_DIR", Path(__file__).resolve().parents[2] / "data"))


@lru_cache
def get_settings() -> Settings:
    data_dir = configured_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.get
    s = Settings(
        data_dir=data_dir,
        anthropic_api_key=env("ANTHROPIC_API_KEY"),
        openai_api_key=env("OPENAI_API_KEY"),
        llm_providers=env("JOBHUNT_LLM_PROVIDERS", "anthropic,openai"),
        openai_planner_model=env("JOBHUNT_OPENAI_PLANNER_MODEL", "gpt-6-luna"),
        openai_scoring_model=env("JOBHUNT_OPENAI_SCORING_MODEL", "gpt-6.1-sol"),
        planner_effort=env("JOBHUNT_PLANNER_EFFORT", "medium"),
        scoring_effort=env("JOBHUNT_SCORING_EFFORT", "medium"),
        openai_planner_effort=env("JOBHUNT_OPENAI_PLANNER_EFFORT", "low"),
        openai_scoring_effort=env("JOBHUNT_OPENAI_SCORING_EFFORT", "low"),
        firecrawl_api_key=env("FIRECRAWL_API_KEY"),
        serper_api_key=env("SERPER_API_KEY") or None,
        search_paid_per_job=int(env("JOBHUNT_SEARCH_PAID_PER_JOB") or 2),
        search_paid_budget_per_run=int(env("JOBHUNT_SEARCH_PAID_BUDGET") or 300),
        search_cache_days=float(env("JOBHUNT_SEARCH_CACHE_DAYS") or 14),
        linkedin_detail_cmd=(env("JOBHUNT_LINKEDIN_DETAIL_CMD") or "auto").strip(),
        linkedin_detail_max_per_run=int(env("JOBHUNT_LINKEDIN_DETAIL_MAX_PER_RUN") or 150),
        france_travail_client_id=env("FRANCE_TRAVAIL_CLIENT_ID"),
        france_travail_client_secret=env("FRANCE_TRAVAIL_CLIENT_SECRET"),
        labonnealternance_api_key=env("LABONNEALTERNANCE_API_KEY"),
        planner_model=env("JOBHUNT_PLANNER_MODEL", "claude-opus-5-5"),
        scoring_model=env("JOBHUNT_SCORING_MODEL", "claude-opus-5-5"),
        writer_model=env("JOBHUNT_WRITER_MODEL", "claude-opus-5-5"),
        cv_model=env("JOBHUNT_CV_MODEL") or env("JOBHUNT_PLANNER_MODEL", "claude-sonnet-5-5"),
        apply_planner_model=env("JOBHUNT_APPLY_PLANNER_MODEL") or "claude-sonnet-5-5",
        apply_planner_effort=env("JOBHUNT_APPLY_PLANNER_EFFORT") or "medium",
        apply_plan_cache_days=float(env("JOBHUNT_APPLY_PLAN_CACHE_DAYS") or 7),
        cv_effort=env("JOBHUNT_CV_EFFORT", "medium"),
        cv_allow_failover=env("JOBHUNT_CV_ALLOW_FAILOVER", "1").strip().lower() not in ("0", "false", "no", "off"),
        llm_deadline_s=float(env("JOBHUNT_LLM_DEADLINE_S") or 180),
        llm_usage_log=env("JOBHUNT_LLM_USAGE_LOG", "1").strip().lower() not in ("0", "false", "no", "off"),
        # Off by default on Windows: the CLIs there are .cmd shims and long prompts through cmd.exe arguments are untested.
        llm_cli_enabled=(env("JOBHUNT_LLM_CLI") or ("0" if sys.platform == "win32" else "1")).strip().lower()
        not in ("0", "false", "no", "off"),
        llm_route_default="api" if (env("JOBHUNT_LLM_ROUTE") or "cli").strip().lower() == "api" else "cli",
        codex_cli_model=env("JOBHUNT_CODEX_CLI_MODEL") or "gpt-6.2-sol",
        codex_cli_effort=env("JOBHUNT_CODEX_CLI_EFFORT") or "low",
        codex_cli_cv_effort=env("JOBHUNT_CODEX_CLI_CV_EFFORT") or "medium",
        codex_cli_bin=env("JOBHUNT_CODEX_CLI_BIN") or None,
        claude_cli_bin=env("JOBHUNT_CLAUDE_CLI_BIN") or None,
        codex_home=Path(env("JOBHUNT_CODEX_HOME")) if env("JOBHUNT_CODEX_HOME") else None,
        cli_max_parallel=int(env("JOBHUNT_CLI_MAX_PARALLEL") or 3),
        cli_timeout_s=float(env("JOBHUNT_CLI_TIMEOUT_S") or 120),
        apply_auto=env("JOBHUNT_APPLY_AUTO", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_daily=env("JOBHUNT_APPLY_DAILY", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_auto_min_score=float(env("JOBHUNT_APPLY_AUTO_MIN_SCORE") or 60),
        apply_daily_cap=int(env("JOBHUNT_APPLY_DAILY_CAP") or 40),
        apply_autonomous=env("JOBHUNT_APPLY_AUTONOMOUS", "1").strip().lower() not in ("0", "false", "no", "off"),
        apply_guard_mode="strict" if env("JOBHUNT_APPLY_GUARD_MODE", "core").strip().lower() == "strict" else "core",
        apply_network_filter=env("JOBHUNT_APPLY_NETWORK_FILTER", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_fill_mode="strict" if env("JOBHUNT_APPLY_FILL_MODE", "planner").strip().lower() == "strict" else "planner",
        apply_retry_verified_not_sent=env("JOBHUNT_APPLY_RETRY_VERIFIED_NOT_SENT", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_send_flagged_cv=env("JOBHUNT_APPLY_SEND_FLAGGED_CV", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_retry_stale_pauses=env("JOBHUNT_APPLY_RETRY_PAUSES", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_host_pause=env("JOBHUNT_APPLY_HOST_PAUSE", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_hold_similar_roles=env("JOBHUNT_APPLY_HOLD_SIMILAR_ROLES", "0").strip().lower() in ("1", "true", "yes", "on"),
        apply_platforms=tuple(dict.fromkeys(name.strip().lower() for name in env("JOBHUNT_APPLY_PLATFORMS", "apec,hellowork").split(",")
                                            if name.strip())),
        apply_company_cap=max(0, int(env("JOBHUNT_APPLY_COMPANY_CAP") or 3)),
        apply_company_window_days=max(1, int(env("JOBHUNT_APPLY_COMPANY_WINDOW_DAYS") or 30)),
        apply_max_age_days=int(env("JOBHUNT_APPLY_MAX_AGE_DAYS") or 14),
        apply_prepare_min_score=float(env("JOBHUNT_APPLY_PREPARE_MIN_SCORE") or 60),
        apply_prepare_daily_cap=int(env("JOBHUNT_APPLY_PREPARE_DAILY_CAP") or 15),
        apply_max_steps=int(env("JOBHUNT_APPLY_MAX_STEPS") or 12),
        apply_captcha_wait_s=float(env("JOBHUNT_APPLY_CAPTCHA_WAIT_S") or 180),
        apply_cv_retries=int(env("JOBHUNT_APPLY_CV_RETRIES") or 2),
        headless=env("JOBHUNT_HEADLESS", "0") == "1",
    )
    for d in (s.browser_profiles_dir, s.cache_dir):
        d.mkdir(parents=True, exist_ok=True)
    return s
