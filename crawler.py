"""Single outbound-fetch layer for the wine scraper.

Every HTTP GET the project makes goes through Crawler.get(). No other
module may call `requests` directly once this exists -- that's what makes
robots.txt compliance, rate limiting, backoff, the circuit breaker, and the
disk cache apply uniformly instead of being re-implemented (or forgotten)
per shop.

Preferring JSON endpoints (Shopify /products.json, WooCommerce Store API)
over HTML is not implemented here -- it's already structural in
scraper.py's per-shop "platform" routing (shop-adapter picks the JSON
adapter first, HTML is the last-resort fallback). One JSON call already
replaces many page fetches by construction; this layer just makes whichever
call actually happens polite.
"""
import base64
import hashlib
import json
import os
import random
import re
import threading
import time
import urllib.robotparser
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse

import requests

TIMEOUT = 15
MIN_DELAY_SECONDS = 3.0
JITTER_MAX_SECONDS = 2.0
BACKOFF_SCHEDULE = [5, 15, 45]
MAX_ATTEMPTS = 3
CIRCUIT_BREAKER_THRESHOLD = 3
CACHE_TTL_SECONDS = 6 * 3600
# Some pages exist in order to change. A new-arrivals strip is the shop
# announcing what it just put on the shelf, and for an allocated grower that
# announcement is the whole race -- serving it from a 6h cache means the run
# that could have been first reads a page that predates the release. A
# catalogue's twentieth page has no such claim on us, so this is opt-in per
# call rather than a lower default: a shorter TTL everywhere would multiply
# what we cost every shop for news that only appears in one place.
FRESH_PAGE_TTL_SECONDS = 1800
# How long a fetched robots.txt stays usable on disk. RFC 9309 tells a crawler
# it may cache robots.txt for up to 24 hours, and these shops do not rewrite
# theirs hourly. It is kept on disk rather than only in memory because the
# cache is per *run*: one sweep over 18 shops spends ~18 requests re-reading
# files that did not change, which was about a quarter of the hot pass's whole
# budget and the dominant fixed cost of looking more often. A disk hit makes
# no request and counts nothing, so the budget pays for robots once a day
# instead of once a sweep. FRESH=1 bypasses it, exactly as it bypasses pages.
ROBOTS_TTL_SECONDS = 24 * 3600
# Sized to read every catalogue to its end, not to a budget. Each shop states
# its own size on page one, and one complete pass over all 23 verified shops is
# 311 requests -- vinnouveau's 118 pages being most of it. 400 leaves room for
# retries and for a shop that grows, and costs 2200s at a pessimistic 5.5s per
# request, inside scraper.MAX_RUN_SECONDS.
#
# The budget must still bind before the wall clock does: the clock is only
# checked between shops, so when it binds it drops whole shops, where the
# budget degrades one catalogue and marks the row TRUNCATED.
# tests/test_budget.py keeps that ordering true.
#
# Most runs cost far less than a full pass. A cache hit returns before the
# budget check, so with a 6h TTL the crawl is only paid four times a day.
# Separate from the read timeout. A single `timeout=` value applies to each
# socket read, so a host dribbling one byte every 14 seconds holds the
# connection indefinitely -- and MAX_RUN_SECONDS is only checked between
# shops, so one such host can run the job past the workflow timeout and lose
# the whole crawl: no hits.json, no email, a red run and no explanation.
CONNECT_TIMEOUT = 5
# Redirects are followed by re-entering get(), so each hop is checked against
# that host's robots.txt, delay, breaker and the run budget. Bounded because
# neither the cache nor the breaker can stop a loop: every hop is a new URL.
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 5
# Sized to a complete pass over every catalogue, with headroom, and capped by
# the wall clock: MAX_RUN_SECONDS / 5.5s per request is 490, and
# tests/test_budget.py fails if this passes that.
#
# It was 400, sized when a complete pass measured 311 requests, and on
# 2026-09-05 it bound for the first time: whynat truncated after page 1 and
# petitescaves was never reached at all -- a shop that finds 9 hits, skipped
# without anyone asking for it. Three things had eaten the headroom since 400
# was chosen, and only one of them is new traffic:
#   - robots.txt is now counted (about 19 per run). Those requests were always
#     being made; the budget simply could not see them.
#   - each redirect hop is now counted, for the same reason.
#   - mesbourgognes was added, and costs 67 pages for 329 products.
# So the honest cost of a complete pass today is about 410, not 311, and most
# of that gap is accounting that got more truthful rather than a crawl that
# got greedier.
#
# 450 leaves roughly one shop's worth of slack. The ceiling is 490, so this
# buys time rather than solving it: the durable fix is fewer requests per
# catalogue, not a bigger number here.
DEFAULT_MAX_REQUESTS_PER_RUN = 450
DEFAULT_CACHE_DIR = Path(__file__).parent / ".cache"


# A search over a live index takes longer than a shop page.
API_TIMEOUT = 40


class FetchError(Exception):
    """Base class for errors Crawler.get() raises after policy checks/retries."""


class Disallowed(FetchError):
    """robots.txt disallows this URL for our user-agent."""


# What every shop sees. Deliberately says nothing about who runs it:
# no personal name, no account name, and not the word "scraper" -- which
# some shops block on sight regardless of how politely the thing behaves.
BOT_NAME = "WineTrackerBot/1.0"
# No contact by default. A repository URL was the obvious polite choice,
# but this repo's URL carries the owner's account name, which is the very
# thing being kept off the wire. Set CONTACT_URL to opt back in to a
# contact that gives nothing away.
DEFAULT_CONTACT = ""


class CircuitOpen(FetchError):
    """This host had 3+ consecutive failures this run; it's being skipped."""


class _Redirect:
    """Internal: _attempt_with_retries saw a 3xx and did not follow it."""

    __slots__ = ("url",)

    def __init__(self, url):
        self.url = url


class BudgetExceeded(FetchError):
    """MAX_REQUESTS_PER_RUN was reached; this URL was not fetched."""


class Challenged(FetchError):
    """The server answered 200 with a bot-challenge page instead of content.

    vinnaturel.fr returns "One moment, please... Please wait while your
    request is being verified"; vinopura.nl returns 221 bytes of meta-refresh
    to /.well-known/sgcaptcha/. Both are HTTP 200, so every layer below this
    read them as healthy: one shop reported "ok, 0 products" for weeks and
    the other a "parse error", and the challenge went into the 6h disk cache
    where it stayed true for six more runs.

    A challenge is not something to get past. It is a shop saying no, and the
    run's job is to say so out loud.
    """


class UpstreamError(FetchError):
    """The request ultimately failed (network error or non-2xx) after retries.

    status_code is the HTTP status when the server answered but unhappily
    (404, 500, ...), and None when the connection itself never succeeded
    (DNS failure, timeout, refused). Callers use that to tell "this path
    isn't there" apart from "this host is unreachable".
    """

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class FetchResult:
    """Uniform response shape regardless of whether it came from the network
    (fresh or after a 304) or was served straight from the disk cache."""

    def __init__(self, status_code, text, from_cache=False, content=None):
        self.status_code = status_code
        self.text = text
        self.from_cache = from_cache
        # Bytes, for the responses that are not text at all. purewijnen keeps
        # its whole wine list in a PDF, and `resp.text` of a PDF is mojibake.
        self._content = content

    @property
    def content(self):
        return self._content if self._content is not None else self.text.encode("utf-8")

    @property
    def is_binary(self):
        return self._content is not None

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise UpstreamError(f"HTTP {self.status_code}", status_code=self.status_code)


# A challenge page is short, says one of a handful of things, and links
# nowhere. Each half of that matters: the phrases alone would misread a shop
# whose copy happens to say "just a moment", and a page's own link count is
# what separates an interstitial from a catalogue. Getting this wrong in the
# generous direction takes a working shop dark, so both halves are required.
CHALLENGE_PHRASES = (
    "one moment, please",
    "just a moment",
    "please wait while your request is being verified",
    "checking your browser",
    "verifying you are human",
    "enable javascript and cookies to continue",
    "attention required",
)
# Only ever matched inside a meta-refresh target, never in page text: a blog
# post about captchas is not a captcha.
CHALLENGE_REDIRECTS = ("sgcaptcha", "captcha", "/cdn-cgi/challenge", "challenge-platform")
CHALLENGE_MAX_LINKS = 2
META_REFRESH = re.compile(
    r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+content=["']([^"']+)["']""", re.I)

# A gate that states nothing at all. cuvee3000.com answers every path -- `/`,
# `/en`, `/en/wines`, `/fr`, and `/vins.php`, which cannot exist -- with the
# same ~1.3KB document: a title, one <noscript>, one <script>, and not a
# single anchor. No phrase from CHALLENGE_PHRASES appears, so it read as
# "ok, 0 products" and went into the 6h cache, which is the vinnaturel
# failure exactly.
#
# What identifies it is the absence of every non-JS way out. A framework's
# redirect body (Laravel, Symfony, Django) always publishes a meta-refresh or
# an <a href> fallback, because it wants every client to arrive; this one
# publishes neither, so the only exit is executing the script. Requiring
# *both* of those to be missing is what keeps an ordinary redirect page out,
# and it must stay a hard requirement rather than a score -- a false positive
# here takes a working shop dark.
#
# The bodies also differ in size per URL (1223-1463 bytes across eight paths,
# uncorrelated with path length), which is a payload regenerated per request.
# Nobody re-nonces a language redirect. Do not try to run it.
CHALLENGE_MAX_BYTES = 4_000

# Enough of a robots.txt to read its groups in a run log. These files are
# small; a host that answers with megabytes is not answering with rules.
ROBOTS_KEPT_BYTES = 4_000


def looks_like_challenge(text):
    """Why this 200 is not content, or None if it is.

    Deliberately conservative -- a false positive is a working shop reported
    as blocked, which is worse than the failure it replaces.
    """
    body = (text or "")[:20_000]
    refresh = META_REFRESH.search(body)
    if refresh:
        target = refresh.group(1).lower()
        for marker in CHALLENGE_REDIRECTS:
            if marker in target:
                return f"meta-refresh to {marker}"
    lowered = body.lower()
    if lowered.count("<a ") <= CHALLENGE_MAX_LINKS:
        for phrase in CHALLENGE_PHRASES:
            if phrase in lowered:
                return f"interstitial saying {phrase!r}"
    if (len(body) <= CHALLENGE_MAX_BYTES
            and "<script" in lowered
            and "<noscript" in lowered
            and "<a " not in lowered
            and not refresh):
        return "a script-only page with no link and no meta-refresh out of it"
    return None


# Bodies that are not text. Cached as base64 rather than through `resp.text`,
# which would store mojibake and hand the parser something it cannot read.
BINARY_CONTENT_TYPES = ("application/pdf", "application/octet-stream")


def _is_binary_response(resp):
    content_type = (resp.headers.get("Content-Type") or "").split(";")[0]
    return content_type.strip().lower() in BINARY_CONTENT_TYPES


def _result_from_cache(entry):
    blob = entry.get("content_b64")
    return FetchResult(entry["status_code"], entry["text"], from_cache=True,
                       content=base64.b64decode(blob) if blob else None)


def _build_url(url, params):
    if not params:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urlencode(params)}"


def _host_of(url):
    return urlparse(url).netloc


class Crawler:
    def __init__(self, cache_dir=None, max_requests=None, contact=None, fresh=None):
        self.cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_requests = (
            max_requests
            if max_requests is not None
            else int(os.environ.get("MAX_REQUESTS_PER_RUN", DEFAULT_MAX_REQUESTS_PER_RUN))
        )
        # A polite crawler identifies a way to be contacted, but that does
        # not have to be a person's mailbox. A repository URL reaches the
        # owner through GitHub issues and exposes nothing personal, so it
        # is what goes on the wire. An address passed here or set in
        # CONTACT_EMAIL is deliberately NOT used: it was being sent as a
        # header to every shop on every request, and echoed into public
        # Actions logs.
        self.contact = contact or os.environ.get("CONTACT_URL", "") or DEFAULT_CONTACT
        if "@" in self.contact:
            raise ValueError(
                "The crawler's contact must not be an email address -- it is sent "
                "to every shop in the User-Agent and printed in public run logs. "
                "Use a URL."
            )
        self.user_agent = f"{BOT_NAME} (+{self.contact})" if self.contact else BOT_NAME
        self.fresh = (os.environ.get("FRESH") == "1") if fresh is None else fresh
        self.request_count = 0

        self._robots_cache = {}
        self._crawl_delay = {}
        self._last_request_at = {}
        self._consecutive_failures = defaultdict(int)
        self._broken_hosts = set()
        self._host_locks = defaultdict(threading.Lock)
        self._count_lock = threading.Lock()

        # host -> (status, text) of its robots.txt, as received.
        self.robots_seen = {}
        self.skipped_disallowed = []
        self.skipped_budget = []
        self.skipped_circuit = []

    def _count(self):
        """One request spent. Shops may be read side by side, and `+= 1` from
        two threads can lose one. A run doing so can end over its budget by
        as many requests as it reads shops at once, never by more."""
        with self._count_lock:
            self.request_count += 1

    # -- robots.txt ---------------------------------------------------

    def _robots_path(self, host):
        key = hashlib.sha256(f"robots:{host}".encode("utf-8")).hexdigest()
        return self.cache_dir / f"robots-{key}.json"

    def _robots_from_disk(self, host):
        """A robots.txt fetched recently enough by an earlier run, or None.

        Returns what the host said -- (status, text) -- not a parsed object,
        so the caller stores it in `robots_seen` by exactly the route a live
        fetch does. A disk hit must be indistinguishable downstream from a
        fresh one, or diagnosing a disallow depends on which run you ask.
        """
        if self.fresh:
            return None
        path = self._robots_path(host)
        try:
            entry = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return None
        if time.time() - entry.get("fetched_at", 0) > ROBOTS_TTL_SECONDS:
            return None
        status = entry.get("status")
        return (status if status is None else int(status), entry.get("text", ""))

    def _robots_to_disk(self, host, status, text):
        try:
            self._robots_path(host).write_text(json.dumps(
                {"fetched_at": time.time(), "status": status, "text": text}))
        except OSError:
            # A cache we cannot write is a cache we do without. Never fatal:
            # the run has the file in memory and the only cost is that the
            # next run fetches it again.
            pass

    def _robots_for(self, url):
        host = _host_of(url)
        if host in self._robots_cache:
            return self._robots_cache[host]
        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{host}/robots.txt"
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(robots_url)

        stored = self._robots_from_disk(host)
        if stored is not None:
            status, text = stored
            self.robots_seen[host] = (status, text)
            # An unreachable robots.txt was recorded as allow-all and is
            # replayed that way; a 4xx likewise. Re-deriving the verdict from
            # the stored bytes rather than storing the verdict keeps one
            # parsing rule in one place.
            rp.parse([] if status is None or status >= 400 else text.splitlines())
            self._robots_cache[host] = rp
            delay = rp.crawl_delay(self.user_agent) or rp.crawl_delay("*")
            self._crawl_delay[host] = float(delay) if delay else None
            return rp

        try:
            # Counted, because it is a real request to a real host. It was
            # not, so a run made about one uncounted request per host --
            # roughly 19 against a 400 budget sized from a measured
            # 311-request pass -- and MAX_REQUESTS_PER_RUN=1 still went to
            # the network, which makes the budget untestable at its own
            # boundary. Deliberately not behind _wait_for_host: robots.txt
            # has to be readable before that host's Crawl-delay is known.
            self._count()
            resp = requests.get(robots_url, timeout=(CONNECT_TIMEOUT, TIMEOUT),
                                headers={"User-Agent": self.user_agent})
            # Keep what it said. A disallow is otherwise undiagnosable: the
            # rules that refuse a URL live behind the same refusal, so
            # `--capture https://host/robots.txt` is itself disallowed and we
            # cannot tell "Disallow: /" from a parser of ours reading the file
            # too strictly. Nothing extra goes on the wire -- RFC 9309 has us
            # fetch this on every host already; we simply stop discarding it.
            kept = resp.text[:ROBOTS_KEPT_BYTES]
            self.robots_seen[host] = (resp.status_code, kept)
            self._robots_to_disk(host, resp.status_code, kept)
            if resp.status_code >= 400:
                rp.parse([])
            else:
                rp.parse(resp.text.splitlines())
        except requests.RequestException as e:
            self.robots_seen[host] = (None, f"unreachable: {e}")
            # Deliberately not persisted. A host that did not answer may
            # answer in a minute, and caching "unreachable" for a day would
            # turn one blip into a day of crawling a shop against rules we
            # never read.
            rp.parse([])  # unreachable robots.txt -- treat as allow-all
        self._robots_cache[host] = rp
        delay = rp.crawl_delay(self.user_agent) or rp.crawl_delay("*")
        self._crawl_delay[host] = float(delay) if delay else None
        return rp

    def _allowed(self, url):
        return self._robots_for(url).can_fetch(self.user_agent, url)

    # -- rate limiting --------------------------------------------------

    def _wait_for_host(self, host):
        # A floor, not a default. `or` let a shop publishing Crawl-delay: 1
        # pull us *below* the 3s minimum this project documents as its
        # politeness floor, which is the opposite of honouring the header.
        # A longer published delay is still honoured.
        min_delay = max(self._crawl_delay.get(host) or 0, MIN_DELAY_SECONDS)
        last = self._last_request_at.get(host)
        if last is not None:
            wait = min_delay - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        time.sleep(random.uniform(0, JITTER_MAX_SECONDS))

    # -- disk cache -------------------------------------------------------

    def _cache_path(self, url):
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{key}.json"

    def _read_cache(self, url):
        path = self._cache_path(url)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return None

    def _write_cache(self, url, entry):
        self._cache_path(url).write_text(json.dumps(entry))

    # -- failure tracking / circuit breaker ------------------------------

    # A 404 is a healthy server saying "no such page". The breaker exists
    # for hosts that are down, refusing us, or rate-limiting -- counting
    # 404s toward it meant catalogue discovery, which is mostly misses,
    # tripped the breaker after three tries and never reached the page that
    # would have worked. 401/403/407 do count: those are a host actively
    # refusing, and hammering on is the rude thing to do.
    HOST_FAILURE_STATUSES = frozenset({401, 403, 407, 429})

    @classmethod
    def _is_host_failure(cls, status_code):
        if status_code is None:
            return True          # the connection itself never succeeded
        return status_code >= 500 or status_code in cls.HOST_FAILURE_STATUSES

    def _record_failure(self, host):
        self._consecutive_failures[host] += 1
        if self._consecutive_failures[host] >= CIRCUIT_BREAKER_THRESHOLD:
            self._broken_hosts.add(host)

    def _record_success(self, host):
        self._consecutive_failures[host] = 0

    def reopen(self, url):
        """Give one host a clean slate, for a deliberate second attempt.

        The breaker is meant to stop a run hammering a host that is down, and
        it does that by keeping it skipped for the *rest of the run*. That is
        right while the run is still working through its list, and wrong once
        the list is finished: a shop that failed at minute two has had twenty
        quiet minutes by then, which is exactly the gap a rate limiter wants.
        Only main()'s retry pass calls this, and only once per shop, so the
        breaker still bounds what a single sweep can do to a host.
        """
        host = _host_of(url)
        self._broken_hosts.discard(host)
        self._record_success(host)

    # -- the fetch itself -------------------------------------------------

    def get(self, url, params=None, _hops=0, max_age=None):
        """GET url through robots/rate-limit/backoff/cache/budget policy.

        Returns a FetchResult, or raises Disallowed / CircuitOpen /
        BudgetExceeded / UpstreamError.

        A redirect re-enters this method rather than being followed inside
        requests, so the destination gets its own robots check, its own
        host delay and its own budget unit. `_hops` bounds a redirect loop;
        the cache and circuit breaker cannot, because each hop is a
        different URL.
        """
        full_url = _build_url(url, params)
        host = _host_of(full_url)

        if host in self._broken_hosts:
            self.skipped_circuit.append(full_url)
            raise CircuitOpen(host)

        if not self._allowed(full_url):
            self.skipped_disallowed.append(full_url)
            raise Disallowed(full_url)

        with self._host_locks[host]:
            cached = None if self.fresh else self._read_cache(full_url)
            # A challenge cached before this check existed would otherwise
            # keep being served for its full 6h. Treat it as no cache at all
            # and go ask again -- the shop may have stopped challenging us.
            if cached and looks_like_challenge(cached.get("text")):
                cached = None
            ttl = CACHE_TTL_SECONDS if max_age is None else max_age
            if cached and (time.time() - cached["fetched_at"]) < ttl:
                return _result_from_cache(cached)

            if self.request_count >= self.max_requests:
                self.skipped_budget.append(full_url)
                raise BudgetExceeded(full_url)

            headers = {"User-Agent": self.user_agent}
            if cached:
                if cached.get("etag"):
                    headers["If-None-Match"] = cached["etag"]
                if cached.get("last_modified"):
                    headers["If-Modified-Since"] = cached["last_modified"]

            # Circuit-breaker bookkeeping counts *requests* (this get() call),
            # not individual retry attempts within it -- 3 attempts inside one
            # backoff sequence is normal politeness, not 3 host failures.
            try:
                result = self._attempt_with_retries(full_url, host, headers, cached)
            except Challenged:
                # A shop that challenges us is refusing, the same as a 403.
                # Asking again this run is the rude thing to do, so let the
                # breaker count it and skip the host after three.
                self._record_failure(host)
                raise
            except UpstreamError as e:
                if self._is_host_failure(e.status_code):
                    self._record_failure(host)
                else:
                    # The host answered, so it is up; this path just is not
                    # there. Not a strike against the host.
                    self._record_success(host)
                raise
            self._record_success(host)

        # Outside the host lock: the next hop is very often a different host,
        # and it needs that host's lock, not this one's.
        if isinstance(result, _Redirect):
            if _hops >= MAX_REDIRECTS:
                raise UpstreamError(f"more than {MAX_REDIRECTS} redirects from {url}")
            return self.get(result.url, _hops=_hops + 1, max_age=max_age)
        return result

    def api(self, url, key, payload=None):
        """One call to an API we hold a key for: a search index, or Meta's own
        Graph API. Not a page, so no robots.txt, no cache and no retry, but it
        still costs the run's budget.

        The key travels in a header and never in the URL, because URLs end up
        in error messages and these run logs are public. For the same reason a
        failure names the host and the status and nothing else: an API error
        body may quote the request back.
        """
        host = _host_of(url)
        if self.request_count >= self.max_requests:
            self.skipped_budget.append(host)
            raise BudgetExceeded(host)
        self._count()
        headers = {"User-Agent": self.user_agent, "Authorization": f"Bearer {key}"}
        try:
            resp = requests.request(
                "GET" if payload is None else "POST", url, json=payload,
                headers=headers, timeout=(CONNECT_TIMEOUT, API_TIMEOUT),
                allow_redirects=False)
        except requests.RequestException as e:
            raise UpstreamError(f"{host}: {type(e).__name__}") from None
        if resp.status_code != 200:
            raise UpstreamError(f"{host}: HTTP {resp.status_code}",
                                status_code=resp.status_code)
        return FetchResult(resp.status_code, resp.text)

    def _attempt_with_retries(self, full_url, host, headers, cached):
        last_exc = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._wait_for_host(host)
            self._count()
            try:
                resp = requests.get(full_url, headers=headers,
                                    timeout=(CONNECT_TIMEOUT, TIMEOUT),
                                    allow_redirects=False)
            except requests.RequestException as e:
                last_exc = e
                self._last_request_at[host] = time.monotonic()
                if attempt < MAX_ATTEMPTS:
                    time.sleep(BACKOFF_SCHEDULE[attempt - 1])
                    continue
                raise UpstreamError(str(e)) from e

            self._last_request_at[host] = time.monotonic()

            # A redirect is not followed here. requests would follow up to
            # 30 hops silently, and every policy this class has -- robots,
            # the per-host delay, the circuit breaker, the budget -- is keyed
            # on the host we *asked* for. caves-carriere.fr redirects to
            # www.caves-carriere.fr, so that shop has been crawled all along
            # against a robots.txt we never read. Handing the location back
            # to get() puts each hop through all of it.
            if resp.status_code in REDIRECT_STATUSES:
                location = (resp.headers.get("Location") or "").strip()
                if not location:
                    raise UpstreamError(
                        f"HTTP {resp.status_code} with no Location",
                        status_code=resp.status_code)
                return _Redirect(urljoin(full_url, location))

            if resp.status_code == 304 and cached:
                cached["fetched_at"] = time.time()
                self._write_cache(full_url, cached)
                return _result_from_cache(cached)

            if resp.status_code in (429, 503):
                if attempt < MAX_ATTEMPTS:
                    retry_after = resp.headers.get("Retry-After")
                    delay = (
                        float(retry_after)
                        if retry_after and retry_after.strip().isdigit()
                        else BACKOFF_SCHEDULE[attempt - 1]
                    )
                    time.sleep(delay)
                    continue
                raise UpstreamError(
                    f"HTTP {resp.status_code} after {MAX_ATTEMPTS} attempts",
                    status_code=resp.status_code,
                )

            if resp.status_code >= 500:
                if attempt < MAX_ATTEMPTS:
                    time.sleep(BACKOFF_SCHEDULE[attempt - 1])
                    continue
                raise UpstreamError(
                    f"HTTP {resp.status_code} after {MAX_ATTEMPTS} attempts",
                    status_code=resp.status_code,
                )

            if resp.status_code >= 400:
                raise UpstreamError(f"HTTP {resp.status_code}", status_code=resp.status_code)

            binary = _is_binary_response(resp)

            # Before the cache write, never after: a cached challenge is a
            # lie with a six-hour shelf life. Not retried either -- three
            # goes at a captcha is exactly the behaviour that earns a block.
            # Skipped for a binary body, whose decoded "text" is mojibake and
            # has no business being pattern-matched.
            if not binary:
                challenge = looks_like_challenge(resp.text)
                if challenge:
                    raise Challenged(f"{full_url}: {challenge}")

            entry = {
                "status_code": resp.status_code,
                "text": "" if binary else resp.text,
                "content_b64": (base64.b64encode(resp.content).decode("ascii")
                                if binary else None),
                "etag": resp.headers.get("ETag"),
                "last_modified": resp.headers.get("Last-Modified"),
                "fetched_at": time.time(),
            }
            self._write_cache(full_url, entry)
            return FetchResult(resp.status_code, entry["text"], from_cache=False,
                               content=resp.content if binary else None)

        raise UpstreamError(str(last_exc) if last_exc else f"exhausted {MAX_ATTEMPTS} attempts")
