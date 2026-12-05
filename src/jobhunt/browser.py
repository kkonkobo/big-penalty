"""Real-browser access for boards that block plain HTTP.

Design (personal, low-volume use):
- patchright (Playwright fork that removes common automation tells) driving the installed Google Chrome.
- One persistent user-data dir per (profile, site) under data/browser-profiles/, so cookies, logins and
  bot-protection clearance tokens persist like a normal person's browser.
- Headful by default. When a CAPTCHA / challenge page shows up we do NOT solve it automatically: we
  wait for the human to solve it in the window (up to `challenge_timeout_s`), then continue.
- Per-domain pacing with jitter, gentle scrolling, small randomized pauses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import urlparse

from patchright.async_api import BrowserContext, Page, Playwright, async_playwright

from jobhunt.config import Settings, get_settings
from jobhunt.sources.base import ChallengeRequired

log = logging.getLogger("jobhunt.browser")

CHALLENGE_AUTO_CLEAR_S = 15.0  # how long an automatic (non-interactive) bot check gets before a human is needed

CHALLENGE_MARKERS = (
    "captcha-delivery.com",  # DataDome
    "geo.captcha-delivery",
    "challenges.cloudflare.com",
    "cf-chl",
    "Just a moment...",
    "Vérification que vous êtes humain",
    "Verify you are human",
    "px-captcha",  # PerimeterX / HUMAN
    # NOTE: no generic "recaptcha/api" / "hcaptcha.com" markers: many normal pages embed those
    # widgets in forms (e.g. Cadremploi), which caused false challenge detection.
    "/checkpoint/challenge",  # LinkedIn
    "authwall",  # LinkedIn logged-out wall
)


_BUILTIN_JXA = """ObjC.import('AppKit'); ObjC.import('CoreGraphics');
var screens = $.NSScreen.screens, out = '';
if (screens.count > 0) {
  var primary = screens.objectAtIndex(0).frame;
  for (var i = 0; i < screens.count; i++) {
    var screen = screens.objectAtIndex(i), frame = screen.visibleFrame;
    var id = screen.deviceDescription.objectForKey('NSScreenNumber').unsignedIntValue;
    if ($.CGDisplayIsBuiltin(id) && !$.CGDisplayIsInMirrorSet(id)) {
      out = [frame.origin.x, primary.origin.y + primary.size.height - frame.origin.y - frame.size.height,
             frame.size.width, frame.size.height].join(',');
      break;
    }
  }
}
out"""


# Gives the keyboard back to the application that was in front when a window opened by a pass takes its place. Such a
# window is a Chrome started directly (it has no launch date, unlike the person's own Chrome); only its first seconds in
# front are undone, so a person who clicks on that window later keeps it.
_KEEP_FOCUS_JXA = """ObjC.import('AppKit');
function run(argv) {
  var seconds = parseFloat(argv[0]) || 8, ws = $.NSWorkspace.sharedWorkspace, real = null, seen = {};
  var end = Date.now() + seconds * 1000;
  while (Date.now() < end) {
    $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));
    var front = ws.frontmostApplication;
    if (front.isNil()) continue;
    var pid = front.processIdentifier, id = String(ObjC.unwrap(front.bundleIdentifier) || '');
    if (!(/chrome|chromium/i.test(id) && front.launchDate.isNil())) { real = front; continue; }
    if (!(pid in seen)) seen[pid] = Date.now();
    if (real && !real.terminated && Date.now() - seen[pid] < 3000)
      real.activateWithOptions($.NSApplicationActivateIgnoringOtherApps);
  }
}"""


def keep_focus(seconds: float = 8.0) -> None:
    """macOS: for the next `seconds`, a browser window opened by the program does not keep the foreground - the
    application the person was working in gets it back at once. The window stays visible where it was placed.
    JOBHUNT_WINDOW_FOCUS=1 lets windows take the foreground as before. Never raises, never waits."""
    if (sys.platform != "darwin" or os.environ.get("JOBHUNT_WINDOW_FOCUS", "").strip() == "1"
            or os.environ.get("JOBHUNT_FORCE_HEADLESS", "").strip() == "1"):
        return
    with contextlib.suppress(Exception):
        subprocess.Popen(["/usr/bin/osascript", "-l", "JavaScript", "-e", _KEEP_FOCUS_JXA, str(seconds)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


class BuiltinDisplayUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Impossible de placer la fenêtre sur l’écran intégré du Mac. "
                         "Vérifiez que l’écran est actif et que la recopie vidéo est désactivée.")


def _builtin_display() -> tuple[int, int, int, int] | None:
    try:
        out = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", _BUILTIN_JXA], capture_output=True, text=True,
                             check=True, timeout=10).stdout.strip()
        left, top, width, height = (int(float(value)) for value in out.split(","))
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None
    return (left, top, width, height) if width > 40 and height > 80 else None


def _display_args(display: tuple[int, int, int, int]) -> tuple[str, str]:
    left, top, width, height = display
    return (f"--window-position={left + 20},{top + 40}",
            f"--window-size={min(1280, width - 40)},{min(1000, height - 80)}")


async def _verify_builtin_window(ctx: BrowserContext, display: tuple[int, int, int, int]) -> None:
    left, top, width, height = display
    try:
        session = await ctx.new_cdp_session(ctx.pages[0])
        try:
            bounds = (await session.send("Browser.getWindowForTarget"))["bounds"]
        finally:
            await session.detach()
        if (bounds.get("windowState") == "normal" and bounds["width"] > 0 and bounds["height"] > 0
                and left <= bounds["left"] and bounds["left"] + bounds["width"] <= left + width
                and top <= bounds["top"] and bounds["top"] + bounds["height"] <= top + height):
            return
    except Exception as exc:
        raise BuiltinDisplayUnavailable() from exc
    raise BuiltinDisplayUnavailable()


def window_args() -> tuple[str, ...]:
    """Best-effort placement for non-application windows, with environment overrides."""
    pos = os.environ.get("JOBHUNT_WINDOW_POSITION", "").strip()
    if re.fullmatch(r"-?\d+,-?\d+", pos):
        return (f"--window-position={pos}",)
    if sys.platform != "darwin" or os.environ.get("JOBHUNT_WINDOW_SCREEN", "builtin").strip().lower() != "builtin":
        return ()
    display = _builtin_display()
    return _display_args(display) if display else ()


class DomainPacer:
    """Ensures at least a random [min,max] delay between two hits on the same domain."""

    def __init__(self, min_s: float, max_s: float):
        self.min_s, self.max_s = min_s, max_s
        self._last: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, url: str) -> None:
        dom = urlparse(url).netloc
        lock = self._locks.setdefault(dom, asyncio.Lock())
        async with lock:
            gap = random.uniform(self.min_s, self.max_s)
            elapsed = time.monotonic() - self._last.get(dom, 0)
            if elapsed < gap:
                await asyncio.sleep(gap - elapsed)
            self._last[dom] = time.monotonic()


PLATFORM_SITE_PREFIX = "apply-platform-"  # applications on a job board itself: a lasting profile, see `seed_platform_profile`


def apply_site(host: str) -> str:
    """Browser profile of an automatic application on `host`: a fresh one per application (`apply-auto-<host>`), except on
    a job board recognised as an application platform, where the candidate's lasting profile for that board is used."""
    from jobhunt.origin import platform_of_host  # noqa: PLC0415

    board = platform_of_host(host)
    return f"{PLATFORM_SITE_PREFIX}{board}" if board else f"apply-auto-{host}"


class BrowserPool:
    def __init__(self, settings: Settings | None = None, *, headless: bool | None = None):
        self.settings = settings or get_settings()
        self.headless_override = headless  # per-run override (daily run): never mutates the shared settings
        self.pacer = DomainPacer(self.settings.min_delay_s, self.settings.max_delay_s)
        self._pw: Playwright | None = None
        self._contexts: dict[tuple[int, str], BrowserContext] = {}
        self._lock = asyncio.Lock()

    @property
    def headless(self) -> bool:
        if os.environ.get("JOBHUNT_FORCE_HEADLESS", "").strip() == "1":
            return True
        return self.settings.headless if self.headless_override is None else self.headless_override

    def has_session(self, profile_id: int, site: str) -> bool:
        if (profile_id, site) in self._contexts:
            return True
        root = self.settings.browser_profiles_dir / str(profile_id) / site / "Default"
        return any((root / path).is_file() for path in ("Cookies", "Network/Cookies"))

    def profile_dir(self, profile_id: int, site: str) -> Path:
        d = self.settings.browser_profiles_dir / str(profile_id) / site
        d.mkdir(parents=True, exist_ok=True)
        return d

    def seed_platform_profile(self, profile_id: int, site: str) -> bool:
        """`apply-platform-<board>`: applications made on a job board itself keep ONE lasting browser profile per candidate
        (the board's account stays signed in, and its anti-robot clearance stays valid), separate from the profile the
        search uses there so that a search and a pass never fight over one folder. On first use it starts as a copy of the
        search's profile for that board (`<board>`), which already holds the clearance. True when a copy was made."""
        board = site.removeprefix(PLATFORM_SITE_PREFIX)
        source = self.settings.browser_profiles_dir / str(profile_id) / board
        target = self.settings.browser_profiles_dir / str(profile_id) / site
        cookies = ("Default/Cookies", "Default/Network/Cookies")
        if not site.startswith(PLATFORM_SITE_PREFIX) or any((target / path).is_file() for path in cookies) \
                or not any((source / path).is_file() for path in cookies):
            return False
        try:
            shutil.copytree(source, target, dirs_exist_ok=True, symlinks=False,
                            ignore=shutil.ignore_patterns("Singleton*", "LOCK", "lockfile", "*.lock", "RunningChromeVersion"))
        except (OSError, shutil.Error) as error:  # a file the search's browser holds: the profile starts with what was copied
            log.info("platform profile %s copied in part: %s", site, type(error).__name__)
        return True

    async def context(self, profile_id: int, site: str, headless: bool | None = None) -> BrowserContext:
        async with self._lock:
            key = (profile_id, site)
            if key in self._contexts:
                return self._contexts[key]
            if site.startswith(PLATFORM_SITE_PREFIX):
                await asyncio.to_thread(self.seed_platform_profile, profile_id, site)
            if self._pw is None:
                self._pw = await async_playwright().start()
            headless = True if os.environ.get("JOBHUNT_FORCE_HEADLESS", "").strip() == "1" else (
                self.headless if headless is None else headless)
            kwargs = dict(
                user_data_dir="" if site.startswith(("applydry-", "apply-supervised-", "apply-auto-")) else str(self.profile_dir(profile_id, site)),
                headless=headless,
                no_viewport=True,  # real window size, like a human
                locale="fr-FR",
                timezone_id="Europe/Paris",
            )
            if site.startswith(("apply-", "applydry-")):  # a service worker could answer / fetch around the apply request guard
                kwargs["service_workers"] = "block"
            # French UI everywhere: without these, some ATS (Talentsoft, Workday) rendered in Italian or German from the
            # system language, and their buttons / field labels were not recognised.
            kwargs["extra_http_headers"] = {"Accept-Language": "fr-FR,fr;q=0.9,en;q=0.6"}
            kwargs["args"] = ["--lang=fr-FR", "--accept-lang=fr-FR,fr,en"]
            display = None
            if not headless:
                if sys.platform == "darwin" and site.startswith(("apply-", "applydry-")):
                    display = await asyncio.to_thread(_builtin_display)
                    if display is None:
                        raise BuiltinDisplayUnavailable()
                    kwargs["args"] += _display_args(display)
                    keep_focus()  # (started before the window exists: it knows which application was in front)
                else:
                    kwargs["args"] += await asyncio.to_thread(window_args)
                # Keep Chrome's own sandbox: without this the driver adds --no-sandbox and every window shows the yellow
                # "unsupported command-line flag" banner (and runs less safely).
                kwargs["chromium_sandbox"] = True
            try:
                ctx = await self._pw.chromium.launch_persistent_context(channel="chrome", **kwargs)
            except Exception as e:  # Chrome not installed -> bundled Chromium
                log.info("Chrome channel unavailable (%s); using bundled Chromium", e)
                ctx = await self._pw.chromium.launch_persistent_context(**kwargs)
            if display is not None:
                try:
                    await _verify_builtin_window(ctx, display)
                except (BuiltinDisplayUnavailable, asyncio.CancelledError):
                    with contextlib.suppress(Exception):
                        await ctx.close()
                    raise
            self._contexts[key] = ctx
            return ctx

    @asynccontextmanager
    async def page(self, profile_id: int, site: str, headless: bool | None = None) -> AsyncIterator[Page]:
        ctx = await self.context(profile_id, site, headless)
        # A persistent context starts with one blank tab: use it instead of leaving it behind as an empty window.
        blank = [p for p in ctx.pages if p.url in ("about:blank", "chrome://newtab/", "chrome://new-tab-page/")]
        page = blank[0] if blank else await ctx.new_page()
        try:
            yield page
        finally:
            with contextlib.suppress(Exception):
                await page.close()
            if site.startswith(("apply-", "applydry-")):
                # One application = one window: close the site's browser as soon as its run is over, so a long pass
                # never piles up windows (cookies and logins stay in the profile folder on disk).
                await self.close_site(profile_id, site)

    async def close_site(self, profile_id: int, site: str) -> None:
        """Close the browser window of one (profile, site) and forget it; the next use reopens it from its profile dir."""
        async with self._lock:
            ctx = self._contexts.pop((profile_id, site), None)
        if ctx is not None:
            with contextlib.suppress(Exception):
                await ctx.close()

    async def goto(self, page: Page, url: str, *, challenge_timeout_s: float = 180, wait_until: str = "domcontentloaded") -> None:
        """Paced navigation + challenge handling. Raises ChallengeRequired if a human didn't clear it."""
        await self.pacer.wait(url)
        await page.goto(url, wait_until=wait_until, timeout=60_000)
        await human_pause(0.6, 1.8)
        if await is_challenge(page):
            # A non-interactive check ("Just a moment...") clears by itself within seconds in a real browser.
            deadline = time.monotonic() + CHALLENGE_AUTO_CLEAR_S
            while time.monotonic() < deadline:
                await asyncio.sleep(1)
                if not await is_challenge(page):
                    await human_pause(1, 2)
                    return
            if self.headless:
                raise ChallengeRequired(f"bot challenge on {url}; rerun with JOBHUNT_HEADLESS=0 and solve it")
            log.warning("Challenge on %s — solve it in the browser window (waiting %ss)", url, challenge_timeout_s)
            deadline = time.monotonic() + challenge_timeout_s
            while time.monotonic() < deadline:
                await asyncio.sleep(2)
                if not await is_challenge(page):
                    await human_pause(1, 2)
                    return
            raise ChallengeRequired(f"challenge on {url} not solved within {challenge_timeout_s}s")

    async def close(self) -> None:
        # Snapshot: a task still opening a window can add a context while we await each close.
        for ctx in list(self._contexts.values()):
            try:
                await ctx.close()
            except Exception:
                pass
        self._contexts.clear()
        if self._pw:
            await self._pw.stop()
            self._pw = None


# What a page that merely EMBEDS a bot check carries too (the host of the check's script, the id of its hidden answer
# box): on their own they do not make a challenge page.
_EMBED_MARKERS = ("challenges.cloudflare.com",)
_EMBED_NOISE = ("cf-chl-widget",)


async def is_challenge(page: Page) -> bool:
    """The page is a bot-check page ("Just a moment...", a block page). A page with real content that only loads a check's
    script - an invisible check run when its form is sent - is not: a challenge page holds nothing to fill and next to no text."""
    try:
        url = page.url
        html = await page.content()
    except Exception:
        return False
    hay = url + html[:200_000]
    for noise in _EMBED_NOISE:
        hay = hay.replace(noise, "")
    found = [m for m in CHALLENGE_MARKERS if m in hay]
    if not found or any(m not in _EMBED_MARKERS for m in found):
        return bool(found)
    try:
        fields, text = await page.evaluate("() => [document.querySelectorAll('input:not([type=hidden]), select, textarea').length,"
                                           " (document.body ? document.body.innerText : '').trim().length]")
    except Exception:
        return True
    return fields == 0 and text < 1500


async def human_pause(lo: float = 0.4, hi: float = 1.4) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def human_scroll(page: Page, steps: int = 6) -> None:
    """Scroll down in uneven increments (triggers lazy-loaded lists)."""
    for _ in range(steps):
        await page.mouse.wheel(0, random.randint(350, 900))
        await human_pause(0.3, 1.1)
