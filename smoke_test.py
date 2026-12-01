#!/usr/bin/env python3
"""polymarket-scraper — offline smoke tests.

One file of plain functions with fixtures loaded from `fixtures_generated.json`,
no pytest required. `tests/test_smoke.py` wraps it as a single pytest test so
`pytest` works as an entry point without a second copy of the checks.

    python3 smoke_test.py

It MUST pass with no engine library installed at all: every
`import playwright_scraper` / `selenium_scraper` / `puppeteer_scraper` is
guarded and the skip is REPORTED, because "skipped, engine absent" reads
exactly like a passing run. CI's engine-smoke job installs each engine in its
own venv and fails if that skip list is non-empty.

The fixtures are cut from real captures by `make_fixtures.py`, which proves
each one parses IDENTICALLY to its untrimmed original, column for column.
Nothing in them is rewritten — see make_fixtures.py for why. Do not hand-edit
them.

WHAT THIS SUITE IS FOR, beyond the obvious
------------------------------------------
Most of these checks exist because of a specific failure, in this repo or in
a sibling. The ones worth knowing about before you change anything:

  * `test_values_on_real_fixtures` asserts VALUES, not coverage. A column can
    be 100% populated and entirely wrong. The ones that matter here are
    `price` (outcomePrices[0], index-aligned with `outcomes`, which are not
    always Yes/No) and `volume`, which is the MARKET's exact figure on an
    event page and the EVENT's on a listing — `volume_scope` says which, and
    reading the wrong one fills the column completely and wrongly.

  * `test_markers_do_not_match_a_good_page` is the family rule as a test. A
    marker that matches every page is worse than no marker, so every marker
    in every set is asserted ABSENT from every page known to be good — and
    `cf-turnstile` is kept out of the set because 2Captcha's own auto-solve
    extension injects it into a page fetched over the Scraping Browser
    (the `cdp_extension` fixture).

  * `test_engine_parity` binds every shared-module call in every engine
    against the callee's REAL signature. Two engines in a sibling repo called
    `classify(html, url=...)` where the parameter is positional, both crashed
    on their first fetch, and nothing short of a live run saw it. This repo's
    own first live run hit the same class twice — `scroll_until_settled` was
    called with a `target=` this module no longer takes, and Selenium passed
    `session.driver` to a helper that wanted `session`.
"""

import ast
import contextlib
import csv as csv_module
import inspect
import io
import json
import os
import pathlib
import re
import sys
import tempfile
from dataclasses import asdict, fields

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import captcha_solver
import env_config
from fingerprint_client import (fingerprint_user_agent,
                                playwright_context_kwargs)
import page_flow
import product_parser
from diff_runs import diff_products
from output_writer import (EXIT_FETCH_FAILED, Market, Product, save, finish_run, write_csv,
                           run_meta, dedupe_by_key, dedupe_by_sku,
                           merge_pages, is_deeper,
                           ROW_CLASS_BY_MODE, UNIQUE_BY_SKU_MODES,
                           COMPLETE_STOP_REASONS, EXIT_BLOCKED,
                           EXIT_NO_PRODUCTS, EXIT_PARTIAL, EXIT_API_ERROR,
                           LIST_CSV_SEPARATOR, SOURCE_DEFAULT)
from product_parser import (parse_markets, SELECTORS, HOSTS, LOCALES,
                            PAGE_CAP, NEXT_PAGE_SELECTOR, PAGINATES_BY_URL,
                            PAGE_URL_REASON, BOT_CHALLENGE_MARKERS,
                            category_from_url, detect_block_marker,
                            detect_bot_challenge, detect_page_state,
                            event_urls_from, is_supported_host, jsonld_blocks,
                            jsonld_prices, looks_not_found, markets_from_dom,
                            markets_from_flight, normalize_url, page_kind,
                            page_url, paginates_by_url, redirected_away,
                            served_by_polymarket, site_host, source_of,
                            strip_tracking, unsupported_reason)
from proxy_pool import ProxyPool, mask, to_playwright, split_credentials

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

# A directory holding `pyvenv.cfg` is a virtualenv, whatever it is called.
#
# Structural, not by name, and that distinction is the whole value: the name
# is what churns and the marker file is the contract (the same reasoning that
# anchors a parser on a URL pattern rather than a CSS class, applied to a
# directory). `.github/ci_checks.py` already had this; the tree-wide scanners
# in THIS file did not, and the one that skipped `.venv` and `venv` by name
# walked straight into a virtualenv called `.venv-pw` and reported that pip's
# vendored `charset_normalizer` "describes this site".
#
# Correct about the file and useless to the reader — and it is what a new
# user sees from their first `python3 smoke_test.py`, since the README tells
# them to make a virtualenv per engine and says nothing about where. A guard
# people have to argue with on their first command is one they learn to
# suppress.
_VENV_CACHE = {}


def _in_virtualenv(path):
    """Whether `path` sits inside a virtualenv anywhere under the repo."""
    for parent in pathlib.Path(path).parents:
        cached = _VENV_CACHE.get(parent)
        if cached is None:
            try:
                cached = (parent / "pyvenv.cfg").is_file()
            except OSError:
                cached = False
            _VENV_CACHE[parent] = cached
        if cached:
            return True
        if str(parent) == REPO_ROOT:
            break
    return False
ENGINES = ("playwright_scraper", "selenium_scraper", "puppeteer_scraper")
SHARED_MODULES = {"page_flow": page_flow, "product_parser": product_parser}

# Ten fixtures cut from pages Polymarket actually served — five listings
# across three routes and two locales, and five event pages including a
# sports fixture and the one whose payload ships no event object at all.
# Every marker check below asserts its markers are ABSENT from all ten.
GOOD_PAGES = ("listing", "listing_tag", "listing_search", "listing_dash",
              "listing_es", "event_multi", "event_single", "event_sports",
              "event_es", "event_no_object")

_failures = []
_total_checks = 0



def check(label, condition):
    """Print and record one check. Returns the condition so callers can
    accumulate with `ok &= check(...)`."""
    global _total_checks
    _total_checks += 1
    if condition:
        print("  PASS  %s" % label)
    else:
        print("  FAIL  %s" % label)
        _failures.append(label)
    return bool(condition)


def group(title):
    print("\n== %s" % title)


def _raises(fn):
    """True if `fn()` raises. Used where refusing is the correct behaviour."""
    try:
        fn()
    except Exception:
        return True
    return False


_FIXTURE_PATH = os.path.join(REPO_ROOT, "fixtures_generated.json")
if not os.path.exists(_FIXTURE_PATH):
    # Said in words rather than as a bare FileNotFoundError, because the
    # first time this happened it was not missing from the disk — it was
    # missing from the COMMIT. `.gitignore` carries a blanket `*.json` (a
    # scraper's own output is large and stale by the time anyone reads it),
    # which swallowed it silently: the whole suite was green locally and
    # every CI job died at import. `test_required_files_are_committed` now
    # catches that case directly.
    raise SystemExit(
        f"fixtures_generated.json is missing from {REPO_ROOT}.\n"
        f"If you are in a clean checkout, it should have been committed — "
        f"check that .gitignore's `*.json` rule still carries the "
        f"`!fixtures_generated.json` exception.\n"
        f"If you are regenerating fixtures, run: python3 make_fixtures.py")
with open(_FIXTURE_PATH, encoding="utf-8") as _f:
    FIXTURES = json.load(_f)
URLS = FIXTURES["_URLS"]


def fixture(name):
    return FIXTURES[name]


def rows_of(name, page=1, mode=""):
    return parse_markets(FIXTURES[name], URLS[name], page=page, mode=mode)


def by_sku(name, page=1, mode=""):
    return {r.sku: r for r in rows_of(name, page, mode)}


# ---------------------------------------------------------------------------
def _engine_source(module_name):
    """The engine's source, or None when its driver is not installed.

    Read off disk rather than through `inspect.getsource`, so a check about
    an engine's TEXT does not itself need the engine's library.
    """
    path = os.path.join(REPO_ROOT, module_name + ".py")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def test_payload_decoding():
    group("The inlined payload — how it is read out of the document")
    ok = True

    # The chunk strings are JSON string literals full of escaped quotes, and
    # a non-greedy `"(.*?)"` stops at the first of them. Decoding with
    # `raw_decode` at the opening quote is what makes a 292 KB chunk come
    # back whole instead of truncated at byte 40.
    payload = product_parser.flight_payload(fixture("listing"))
    ok &= check("the payload decodes to something substantial",
                len(payload) > 5_000)
    ok &= check("and it carries the site's own market key",
                '"outcomePrices"' in payload)
    ok &= check("a document with no payload yields the empty string",
                product_parser.flight_payload("<html></html>") == "")
    ok &= check("and so does None, rather than raising",
                product_parser.flight_payload(None) == "")

    # THE REGRESSION THIS FIXTURE EXISTS FOR. Next.js inlines the site's own
    # bootstrap script into the RSC stream, and that script contains a brace
    # inside a SINGLE-quoted string. A scanner that tracked double-quoted
    # strings only — which is what a JSON scanner tracks — popped its brace
    # stack to empty there, lost every object start after it, and returned no
    # rows at all for a page whose market sat in plain text in the payload.
    # Twelve captures did not show it; the thirteenth did, on the first live
    # run of --mode events.
    rows = rows_of("event_no_object")
    ok &= check("an event page whose payload has no event object still parses",
                len(rows) == 1)
    ok &= check("...and the row is the market the URL asked for",
                rows and rows[0].sku.startswith(
                    "crypto-market-structure-legislation-becomes-law"))
    ok &= check("...with its on-chain id, which only an event page publishes",
                rows and (rows[0].condition_id or "").startswith("0x"))

    # The enclosing-object search is the piece that survives that: it decodes
    # candidates rather than trusting a stack, so a desynced document costs
    # nothing.
    sample = '{"a":{"b":1},"outcomePrices":["0.5","0.5"],"slug":"x"}'
    hit = product_parser._enclosing_object(sample, sample.index('"outcomePrices"'))
    ok &= check("the enclosing object of a key is the object holding it",
                hit is not None and hit[2].get("slug") == "x")
    ok &= check("a key with no object around it finds nothing",
                product_parser._enclosing_object('"outcomePrices"', 0) is None)
    return ok


def test_values_on_real_fixtures():
    group("VALUES on real captures, not coverage")
    ok = True

    # A column can be 100% populated and entirely wrong. These are the exact
    # figures the site served on 2026-09-16, pinned so a parser that starts
    # reading the neighbouring field has to fail rather than look healthy.
    deep = by_sku("event_multi")
    key = ("will-the-fed-decrease-interest-rates-by-50-bps-"
           "after-the-september-2026-meeting-863")
    row = deep.get(key)
    ok &= check("the Fed event's 50bps market is read by its slug", row is not None)
    if row:
        ok &= check("price is outcomePrices[0], to four decimals",
                    row.price == 0.0005)
        ok &= check("...and the pair is index-aligned with the outcomes",
                    row.outcomes == ["Yes", "No"]
                    and row.outcome_prices == [0.0005, 0.9995])
        ok &= check("the group label is the market's name inside its event",
                    row.group_item_title == "50+ bps decrease")
        ok &= check("spread is the site's own number, not one computed here",
                    row.spread == 0.001)
        ok &= check("volume is the MARKET's, exact, not the tile's rounding",
                    row.volume == 19376636.147784993)
        ok &= check("...and volume_scope says which it is",
                    row.volume_scope == "market")
        ok &= check("the on-chain condition id is carried whole",
                    row.condition_id ==
                    "0x5e464d85eb49f22d876f3ed6168a7db5e2288e9ae1eb91effd"
                    "2758e994676f86")
        ok &= check("both CLOB token ids come with it, YES then NO",
                    len(row.clob_token_ids or []) == 2)
        ok &= check("the numeric market id is kept beside the slug",
                    row.market_id == "2252242")
        ok &= check("negative-risk grouping is recorded", row.neg_risk is True)
        ok &= check("currency is the page's own statement, not a default",
                    row.currency == "USD")
        ok &= check("the market's URL is its own address under its event",
                    row.url.endswith("/event/fed-decision-in-september-762/"
                                     + key))

    # The same five markets in Spanish. THE IDS AND THE PRICES ARE
    # IDENTICAL and only the words move — which is why every join in this
    # repo is on an id.
    spanish = by_sku("event_es")
    other = spanish.get(key)
    ok &= check("the same market is the same sku under /es/", other is not None)
    if other and row:
        ok &= check("...and the same price", other.price == row.price)
        ok &= check("...and the same condition id",
                    other.condition_id == row.condition_id)
        ok &= check("...but the question is translated",
                    other.title != row.title and "Fed" in (other.title or ""))
        # THE TRAP. An event page under a locale path translates the outcome
        # labels; a LISTING page under the same path does not. A parser that
        # found its price by matching the word "Yes" would be right on one
        # page kind and silently empty on the other.
        ok &= check("an event page localises the outcome labels",
                    other.outcomes == ["Sí", "No"])
    # ...while a LISTING under the same locale does not. Measured across the
    # 11 markets the English and Spanish listing fixtures share: 0 differing
    # outcome labels, 0 differing prices, and 6 of 11 titles translated.
    english = by_sku("listing")
    spanish_listing = by_sku("listing_es")
    shared = set(english) & set(spanish_listing)
    ok &= check("the two locales share markets to compare", len(shared) >= 5)
    ok &= check("...a listing does NOT localise its outcome labels",
                all(english[k].outcomes == spanish_listing[k].outcomes
                    for k in shared))
    ok &= check("...and the prices are identical, to the last decimal",
                all(english[k].price == spanish_listing[k].price
                    for k in shared))
    ok &= check("...while the questions are translated",
                any(english[k].title != spanish_listing[k].title
                    for k in shared))

    # NOT every market is Yes/No, and a reader who assumes otherwise gets a
    # column of nonsense. A sports event's markets carry the sides' own names
    # — which is why `price` is documented as the price of `outcomes[0]`
    # rather than as "the Yes price".
    named = [r for r in rows_of("listing_es")
             if r.outcomes and "Yes" not in r.outcomes]
    ok &= check("some markets have named outcomes rather than Yes/No",
                len(named) >= 3)
    ok &= check("...and their price is still outcome_prices[0]",
                all(r.price == r.outcome_prices[0] for r in named))

    # A sports event: three outcomes, one of them a draw, and prices that do
    # not sum to 1 because each is its own binary market.
    sports = rows_of("event_sports")
    ok &= check("a sports event reads all three of its markets", len(sports) == 3)
    ok &= check("...with the team names as the group labels",
                {s.group_item_title for s in sports} ==
                {"FC Barcelona", "Draw (FC Barcelona vs. Real Racing Club)",
                 "Real Racing Club"})
    ok &= check("...and the favourite priced at 0.915",
                any(s.price == 0.915 for s in sports))

    # A listing row: shallower by design, and the columns it cannot fill are
    # null rather than guessed.
    shallow = rows_of("listing")[0]
    ok &= check("a listing row carries the event's breadcrumb",
                (shallow.category, shallow.subcategory) == ("Finance", "Fed"))
    ok &= check("...the EVENT's volume, exactly as published",
                shallow.volume == 199856030.11 and shallow.volume_scope == "event")
    ok &= check("...and no condition id, because a listing has none",
                shallow.condition_id is None)
    ok &= check("...which is a null and not a zero",
                shallow.clob_token_ids is None and shallow.spread is None)
    return ok


def test_the_three_read_paths():
    group("Three views of the same markets, in order")
    ok = True

    rows = rows_of("listing")
    ok &= check("the payload is the primary path",
                all(r.data_source in ("flight", "flight+jsonld") for r in rows))
    confirmed = [r for r in rows if r.data_source == "flight+jsonld"]
    ok &= check("JSON-LD confirms the price of the events it names",
                len(confirmed) >= 3)
    ok &= check("...but never more rows than events, since it names one each",
                len(confirmed) <= len({r.event_slug for r in rows}))

    # The ItemList publishes ONE price per event and does not say which
    # market it belongs to. On a sports event it was the LEADING side while
    # the first market was 0.0, so the check is "is it among this event's
    # prices" rather than "does it equal the first one".
    prices = product_parser.jsonld_prices(fixture("listing"))
    ok &= check("jsonld_prices is keyed by event slug", bool(prices))
    ok &= check("...and carries the currency beside the price",
                any(cur == "USD" for _price, cur in prices.values()))

    # AN EVENT PAGE'S JSON-LD IS A TRAP, and this is the check that keeps it
    # out: its `Event` node publishes "offers": {"price": "0"} for markets
    # trading at 0.0705 and 0.915. Reading it would write a placeholder into
    # every row of every event run while the rest of the row looked right.
    ok &= check("an event page's JSON-LD is not read for prices",
                product_parser.jsonld_prices(fixture("event_single")) == {})
    ok &= check("...and the row keeps the payload's price instead",
                rows_of("event_single")[0].price == 0.0705)
    ok &= check("...while its currency IS read from that same node",
                rows_of("event_single")[0].currency == "USD")

    # The DOM fallback. Exercised by renaming the payload's own entry point,
    # which is what a Next.js restructure would look like from here.
    broken = fixture("listing").replace("self.__next_f.push", "self.__next_g.push")
    dom_rows = product_parser.parse_markets(broken, URLS["listing"])
    ok &= check("a page whose payload cannot be read still yields rows",
                len(dom_rows) >= 3)
    ok &= check("...all of them marked as DOM-sourced",
                all(r.data_source == "dom" for r in dom_rows))
    ok &= check("...keyed by the EVENT slug, because the DOM has no market id",
                all(r.sku == r.event_slug for r in dom_rows))
    ok &= check("...with a price read off the tile's percentage",
                any(r.price is not None for r in dom_rows))
    ok &= check("...and a ROUNDED volume, which the column's provenance says",
                any(r.volume is not None and r.volume % 1000 == 0
                    for r in dom_rows))
    ok &= check("...and still the currency, which is a fact on the page",
                all(r.currency == "USD" for r in dom_rows))

    # There is deliberately NO overlay: the tile's percentage and the
    # payload's first price are two DIFFERENT MARKETS of one event, not two
    # views of one price.
    ok &= check("no DOM overlay is applied to a payload row",
                all(r.data_source != "flight+dom" for r in rows))
    return ok


def test_the_page_number_is_threaded_through():
    group("page + position, across MORE THAN ONE page")
    ok = True
    # The family's arithmetic bug, as a check. `position` restarts at 1 on every
    # page, so without `page` beside it a row from page 2 claims a position
    # another row already has — and on a sibling repo 60 of 119 rows did.
    #
    # It has to be asserted across TWO pages to mean anything: a check that
    # only ever sees page 1 passes happily on a parser that hardcodes
    # `page = 1`, which is exactly the defect. Proven by making that change
    # and watching this fire.
    page_one = rows_of("listing", page=1)
    page_two = rows_of("listing", page=2)
    ok &= check("both pages parsed", bool(page_one) and bool(page_two))
    ok &= check("page 1 says it is page 1",
                all(r.page == 1 for r in page_one))
    ok &= check("page 2 says it is page 2",
                all(r.page == 2 for r in page_two))
    ok &= check("position restarts at 1 on each page",
                page_one[0].position == 1 and page_two[0].position == 1)
    pairs = {(r.page, r.position) for r in page_one + page_two}
    ok &= check("...so page+position is unique across the two",
                len(pairs) == len(page_one) + len(page_two))
    # And the merge keeps them: a row that survived dedupe must still carry
    # the page it came from, or the sidecar's per-page counts describe
    # nothing.
    merged, _new, _up = merge_pages([(1, page_one), (2, page_two)])
    ok &= check("the merge does not flatten the page number",
                {r.page for r in merged} == {1})
    return ok


def test_event_pages_are_scoped_to_their_event():
    group("An event page is scoped to ITS event, not to its rails")
    ok = True
    # Found by running it: an event page ships the markets of everything in
    # its related-events rail too. The Fed page carried twenty-five market
    # objects for its five markets and a single-market event carried
    # twenty-one. Emitting those would report four other events' prices as
    # this event's own — the family's junk-link data theft with no junk link in it.
    for name, expected in (("event_multi", 5), ("event_single", 1),
                           ("event_sports", 3), ("event_no_object", 1)):
        rows = rows_of(name)
        ok &= check(f"{name} yields exactly its own {expected} market(s)",
                    len(rows) == expected)
        wanted = product_parser.event_slug_from_url(URLS[name])
        ok &= check(f"{name}: every row belongs to {wanted}",
                    all(r.event_slug == wanted for r in rows))
    # A listing is NOT scoped that way: it is a page of many events.
    ok &= check("a listing keeps all of its events",
                len({r.event_slug for r in rows_of("listing")}) > 1)
    return ok


def test_unsupported_urls_are_refused():
    group("Refusing a URL WITH the reason")
    ok = True
    reason = unsupported_reason("https://polymarket.us/event/anything")
    ok &= check("polymarket.us is refused", bool(reason))
    ok &= check("...and the reason names it as a separate venue, not a typo",
                reason and "separate venue" in reason.lower())
    reason = unsupported_reason("https://polymarket.com/leaderboard")
    ok &= check("one of the site's own pages is refused", bool(reason))
    ok &= check("...and the reason points at what to use instead",
                reason and "/predictions" in reason)
    ok &= check("another site entirely is refused by host",
                unsupported_reason("https://kalshi.com/markets") is not None)
    ok &= check("a listing is accepted",
                unsupported_reason("https://polymarket.com/predictions") is None)
    ok &= check("a category listing is accepted",
                unsupported_reason("https://polymarket.com/politics") is None)
    ok &= check("an event page is accepted",
                unsupported_reason("https://polymarket.com/event/x-1") is None)
    ok &= check("a sports event page is accepted",
                unsupported_reason(
                    "https://polymarket.com/sports/laliga/lal-bar-1") is None)
    ok &= check("a locale path is accepted",
                unsupported_reason("https://polymarket.com/es/predictions") is None)
    ok &= check("no URL at all is refused with a reason",
                bool(unsupported_reason("")))
    return ok


def test_urls():
    group("URLs — slugs, locales, and the click parameter")
    ok = True
    ok &= check("an event slug is read out of an /event/ path",
                product_parser.event_slug_from_url(
                    "https://polymarket.com/event/fed-decision-762")
                == "fed-decision-762")
    ok &= check("...and out of a /sports/{league}/ path, which is the same page",
                product_parser.event_slug_from_url(
                    "https://polymarket.com/sports/laliga/lal-bar-rrc-2026-09-16")
                == "lal-bar-rrc-2026-09-16")
    ok &= check("a market slug is read out of the two-segment form",
                product_parser.market_slug_from_url(
                    "https://polymarket.com/event/fed-762/will-the-fed-cut")
                == "will-the-fed-cut")
    ok &= check("...and there is none on an event URL",
                product_parser.market_slug_from_url(
                    "https://polymarket.com/event/fed-762") is None)

    ok &= check("a locale prefix is recognised",
                product_parser.locale_of("https://polymarket.com/es/predictions")
                == "es")
    ok &= check("...and English has none",
                product_parser.locale_of("https://polymarket.com/predictions")
                is None)
    ok &= check("...and it does not change what the page IS",
                page_kind("https://polymarket.com/zh/event/fed-762") == "event")
    ok &= check("a market URL is rebuilt under the same locale",
                product_parser.market_url_for("fed-762", "will-cut", "es")
                == "https://polymarket.com/es/event/fed-762/will-cut")
    ok &= check("...and collapses to the event URL when the slugs are the same",
                product_parser.market_url_for("one-market", "one-market")
                == "https://polymarket.com/event/one-market")

    # `?tid=` is a millisecond timestamp the site hangs off a sub-market
    # link. Two runs an hour apart would otherwise write two different `url`
    # values for a market that never moved.
    ok &= check("the click parameter is stripped",
                strip_tracking("https://polymarket.com/event/a/b?tid=1758")
                == "https://polymarket.com/event/a/b")
    ok &= check("...and a real parameter is kept",
                "q=bitcoin" in strip_tracking(
                    "https://polymarket.com/predictions?q=bitcoin&tid=9"))
    ok &= check("a trailing slash is not a second address",
                normalize_url("https://polymarket.com/predictions/")
                == normalize_url("https://polymarket.com/predictions"))
    ok &= check("a relative href resolves against the site",
                normalize_url("/event/x-1")
                == "https://polymarket.com/event/x-1")

    ok &= check("the category is read off a tag listing",
                category_from_url("https://polymarket.com/predictions/crypto")
                == "crypto")
    ok &= check("...and off a top-level one",
                category_from_url("https://polymarket.com/politics") == "politics")
    ok &= check("...and a SEARCH is labelled as one, not as a tag",
                category_from_url("https://polymarket.com/predictions?q=bitcoin")
                == "q:bitcoin")
    ok &= check("...because the two are different listings",
                product_parser.listing_url_for("q:bitcoin")
                != product_parser.listing_url_for("bitcoin"))
    ok &= check("the plain listing has no category",
                category_from_url("https://polymarket.com/predictions") is None)

    ok &= check("`source` is the bare host",
                source_of("https://www.polymarket.com/predictions")
                == "polymarket.com")
    ok &= check("a search redirected to a tag listing is reported",
                redirected_away("https://polymarket.com/predictions?q=bitcoin",
                                "https://polymarket.com/predictions/bitcoin")
                is not None)
    ok &= check("...and an unchanged address is not",
                redirected_away("https://polymarket.com/predictions",
                                "https://polymarket.com/predictions") is None)
    return ok


def test_pagination():
    group("A listing has ONE page, and that is the measurement")
    ok = True
    ok &= check("PAGINATES_BY_URL is False", PAGINATES_BY_URL is False)
    ok &= check("...and the reason names what was tried",
                "?page=2" in PAGE_URL_REASON and "cursor" in PAGE_URL_REASON)
    ok &= check("page_url returns the URL for page 1",
                page_url("https://polymarket.com/predictions", 1)
                == "https://polymarket.com/predictions")
    # Returning a constructed `?page=2` would be WORSE than nothing: the site
    # answers it with HTTP 200 and page 1, so a run that trusted it would
    # find no new sku, call the listing exhausted, and report a COMPLETE run
    # holding one page.
    ok &= check("...and None for every page after it",
                all(page_url("https://polymarket.com/predictions", n) is None
                    for n in (2, 3, 40)))
    ok &= check("NEXT_PAGE_SELECTOR is empty, because the site publishes none",
                NEXT_PAGE_SELECTOR == "")

    ok &= check("the site's own total is read where it states one",
                product_parser.total_events(fixture("listing")) > 20_000)
    ok &= check("...and an event page's rail total is NOT read as one",
                product_parser.total_events(fixture("event_multi")) is None)
    ok &= check("the site says it has a next page, and that is recorded",
                product_parser.has_next_page_flag(fixture("listing")) is True)
    ok &= check("page_gap is None, always, and not 0",
                page_flow.page_gap(fixture("listing"), 21) is None)

    note = page_flow.one_page_note("https://polymarket.com/predictions", 3)
    ok &= check("asking for more pages produces a note, not a silence",
                bool(note))
    ok &= check("...that says the run is complete rather than partial",
                note and "COMPLETE" in note)
    ok &= check("...and names --mode events as the way to go deeper",
                note and "--mode events" in note)
    ok &= check("one page asked for needs no note",
                page_flow.one_page_note("https://polymarket.com/predictions", 1)
                is None)
    ok &= check("`listing_has_one_page` is a COMPLETE stop reason",
                "listing_has_one_page" in COMPLETE_STOP_REASONS)

    group("--mode events plans its pages from page 1's own data")
    rows = rows_of("listing")
    planned = product_parser.event_urls_from(rows)
    ok &= check("every event on the page becomes a page to fetch",
                len(planned) == len({r.event_slug for r in rows}))
    ok &= check("...deduplicated, because five markets share one event",
                len(planned) == len(set(planned)))
    ok &= check("...in the listing's own order, which is the site's ranking",
                planned[0].endswith(rows[0].event_slug))
    ok &= check("...and the plan can be cut to --pages",
                len(product_parser.event_urls_from(rows, limit=2)) == 2)
    ok &= check("rows with no event yield no pages",
                product_parser.event_urls_from([]) == [])

    group("Concurrency is refused where there is nothing to hand a worker")
    ok &= check("markets mode is one fetch",
                page_flow.concurrency_limit(mode="markets") == 1)
    ok &= check("event mode is one fetch",
                page_flow.concurrency_limit(mode="event") == 1)
    ok &= check("events mode has no limit",
                page_flow.concurrency_limit(mode="events") is None)
    refusal = page_flow.concurrency_refusal(
        "https://polymarket.com/predictions", "markets")
    ok &= check("...and the refusal explains itself", bool(refusal))
    ok &= check("...naming --mode events as the answer",
                refusal and "--mode events" in refusal)
    ok &= check("events mode is not refused",
                page_flow.concurrency_refusal(
                    "https://polymarket.com/predictions", "events") is None)
    return ok


def test_page_state():
    group("Five states, and the ORDER the checks run in")
    ok = True
    for name in ("listing", "listing_tag", "listing_search", "listing_dash",
                 "listing_es", "event_multi", "event_single", "event_sports",
                 "event_es", "event_no_object"):
        ok &= check(f"{name} is content",
                    detect_page_state(fixture(name), 200, URLS[name]) == "content")

    # The site's own 404, under a real HTTP 404. A correct answer to a wrong
    # URL, and NOT a block: exit 4 is "ran fine, found nothing", which is
    # exactly what happened.
    ok &= check("a missing event is `empty`, not `blocked`",
                detect_page_state(fixture("not_found"), 404,
                                  URLS["not_found"]) == "empty")
    ok &= check("...and it is not retried, because a second 404 is the same 404",
                page_flow.should_retry("empty") is False)
    ok &= check("...and does not count towards exit 3",
                page_flow.counts_as_blocked("empty") is False)

    # THE 404 TEMPLATE EVERY SERVED PAGE CARRIES, and the reason the two
    # text markers that used to live in `looks_not_found` are gone.
    #
    # Next.js inlines its not-found template — the wording and all — into the
    # payload of every page the site serves. Matching that wording classified
    # a healthy event page as `empty`, and `empty` carries `parse: False`, so
    # every row was discarded while the run reported success. Measured
    # 2026-10-09 over the twenty event pages `/predictions` named: the
    # template was within the scanned window on 17 of 20, and 12 of 20 held
    # markets and were thrown away. The remaining fixtures could not show it,
    # because all of them are a BROWSER's `page.content()`, which serialises
    # the rendered markup first and pushes the template past the window —
    # `event_served_bytes` is the bytes the server actually sends, which is
    # what scraper_api_client.py reads.
    served_bytes = fixture("event_served_bytes")
    ok &= check("the served-bytes fixture really does carry the 404 template",
                served_bytes.lower().count("this page could not be found") >= 1)
    ok &= check("...and it is still `content`, because it names markets",
                detect_page_state(served_bytes, 200,
                                  URLS["event_served_bytes"]) == "content")
    ok &= check("...and its rows survive, rather than being discarded",
                len(parse_markets(served_bytes,
                                  URLS["event_served_bytes"])) == 5)
    ok &= check("no text marker decides not-found — only an explicit 404",
                looks_not_found(served_bytes, 200) is False
                and looks_not_found(served_bytes, 404) is True)

    # The ORDER is what made that mistake able to cost anything: the signal
    # that PROVES the page is good was consulted second, behind a weaker one.
    # Pinned so a future edit that reorders them is a decision.
    ok &= check("a page naming markets is content even under a 404 status",
                detect_page_state(served_bytes, 404,
                                  URLS["event_served_bytes"]) == "content")

    # CHROMIUM'S OWN ERROR PAGE, captured through a dead proxy. It carries
    # `<title>polymarket.com</title>` — the SITE'S OWN HOSTNAME — no vendor
    # marker of any kind, and ERR_PROXY_CONNECTION_FAILED in a div that no
    # marker list would know. A title check calls it a real page.
    ok &= check("Chromium's own error page is `blocked`",
                detect_page_state(fixture("proxy_error"), None,
                                  URLS["proxy_error"]) == "blocked")
    ok &= check("...and it is recognised STRUCTURALLY, not by a marker",
                product_parser.detect_bot_challenge(fixture("proxy_error"))
                is None)
    ok &= check("...because it was not built out of the site's own assets",
                served_by_polymarket(fixture("proxy_error")) is False)
    ok &= check("...while every real page was",
                all(served_by_polymarket(fixture(n)) for n in GOOD_PAGES))
    ok &= check("...and it really does carry the site's hostname in its title",
                "<title>polymarket.com</title>" in fixture("proxy_error"))

    ok &= check("an empty document is blocked rather than crashing",
                detect_page_state("", None, "") == "blocked")
    ok &= check("...and so is a page that is not this site's",
                detect_page_state("<html><body>hello</body></html>", 200, "")
                == "blocked")
    return ok


def test_markers_do_not_match_a_good_page():
    group("A marker that fires on a good page is worse than no marker")
    ok = True
    good = [fixture(n) for n in GOOD_PAGES]
    for vendor, markers in BOT_CHALLENGE_MARKERS.items():
        for marker in markers:
            fires = [n for n, html in zip(GOOD_PAGES, good)
                     if marker.lower() in html.lower()]
            ok &= check(f"{vendor}: {marker!r} is absent from every good page",
                        not fires)
    ok &= check("...and no vendor is detected on any of them",
                all(product_parser.detect_bot_challenge(h) is None
                    for h in good))

    # `cf-turnstile` is the obvious marker for a Turnstile and is MEASURED
    # useless in any repo that can reach the Scraping Browser: 2Captcha's own
    # auto-solve extension injects a `cf-turnstile-response` hunter into
    # every page it loads. The host the challenge loads from is what works.
    flat = [m for markers in BOT_CHALLENGE_MARKERS.values() for m in markers]
    ok &= check("`cf-turnstile` is deliberately not a marker",
                not any(m == "cf-turnstile" for m in flat))
    ok &= check("...while challenges.cloudflare.com is one",
                "challenges.cloudflare.com" in flat)

    # A marker must survive BOTH encodings of the same page: an edge can
    # entity-escape the punctuation for an HTTP client and serve it plain to
    # a browser, and a literal marker then matches the browser and silently
    # misses the client.
    escaped = ("<html><body>Just a moment&#8230; "
               "https&#58;&#47;&#47;challenges&#46;cloudflare&#46;com/turnstile"
               "</body></html>")
    ok &= check("an entity-escaped marker is still found",
                product_parser.detect_bot_challenge(escaped) == "cloudflare")

    # And the extension trap from the other side: a script tag injected by a
    # browser extension is not the site's markup.
    injected = ('<html><body><script src="chrome-extension://abc/content/'
                'captcha/turnstile/hunter.js" data-ts-input="cf-turnstile-'
                'response"></script></body></html>')
    ok &= check("an extension-injected hunter does not count as a challenge",
                product_parser.detect_bot_challenge(injected) is None)
    return ok


def test_the_scraping_browser_injects_a_captcha_and_it_is_not_the_sites():
    group("Whose captcha markup is it?")
    ok = True
    # MEASURED ON THIS SITE, not inherited. The same URL, fetched twice
    # within a minute on 2026-09-16:
    #
    #   straight from the site (curl, 779,085 bytes)   0 of everything below
    #   over the Scraping Browser (740,876 bytes)      21 "captcha", 16
    #                                                  extension scripts,
    #                                                  1 cf-turnstile,
    #                                                  1 <captcha-widgets>
    #
    # So every captcha string this project has ever seen on polymarket.com
    # came from 2Captcha's own auto-solve extension, and none from the site.
    page = fixture("cdp_extension")
    ok &= check("the Scraping Browser fixture still carries its injections",
                page.count("chrome-extension://") >= 10)
    ok &= check("...including the Turnstile hunter's own attribute",
                "cf-turnstile" in page)
    ok &= check("...and the empty mount point it adds",
                "<captcha-widgets>" in page)

    # THE COUNTERFACTUAL, and the reason this fixture exists. `cf-turnstile`
    # is the obvious marker for a Turnstile. With it in the set, THIS page —
    # which the site served in full — would be reported as a challenge, and
    # a run over --cdp-endpoint would exit 3 holding a complete listing.
    flat = {m.lower() for markers in BOT_CHALLENGE_MARKERS.values()
            for m in markers}
    ok &= check("`cf-turnstile` is NOT in the marker set", "cf-turnstile" not in flat)
    ok &= check("...and here is why: it IS on this good page",
                "cf-turnstile" in page.lower())
    ok &= check("...while the marker that does work is absent from it",
                "challenges.cloudflare.com" not in page.lower())

    # And the page reads as what it is.
    ok &= check("the page classifies as content, not as a challenge",
                detect_page_state(page, 200, URLS["cdp_extension"]) == "content")
    ok &= check("...no vendor is detected on it",
                detect_bot_challenge(page) is None)
    ok &= check("...and its markets parse",
                len(rows_of("cdp_extension")) >= 5)

    # The site's own configuration, asked the way the family rule asks it: not "did we
    # meet a captcha" but "is one configured, and would we see it?" Counted
    # with the extension's own scripts removed, so the answer is about
    # polymarket.com rather than about our tooling.
    import re as _re
    site_only = _re.sub(r"<script[^>]+src=\"(?:chrome|moz)-extension://[^\"]*\"[^>]*>.*?</script>",
                        " ", page, flags=_re.S | _re.I)
    for label, pattern in (("a *_SITE_KEY", r"[A-Z_]*SITE_KEY"),
                           ("a 6L… reCAPTCHA key", r"\b6L[A-Za-z0-9_-]{20,}"),
                           ("a data-sitekey", r"data-sitekey"),
                           ("a Turnstile loader", r"challenges\.cloudflare\.com")):
        ok &= check(f"the site's own markup carries no {label}",
                    not _re.search(pattern, site_only, _re.I))
    return ok


def test_the_solver_is_not_declared_useless():
    group("What may be said about a captcha here")
    ok = True
    # THE MOST EXPENSIVE SHAPE OF ERROR THIS FAMILY CAN PRODUCE is a sentence
    # that tells a reader a 2Captcha key would not help. No test fails, no
    # run crashes, the output is correct — and it is wrong about a product.
    # The only sentence this repo is entitled to is "this repo does not
    # implement X".
    # Phrased narrowly ON PURPOSE. "cannot be solved" on its own is a
    # legitimate sentence — a Turnstile whose sitekey was never captured
    # genuinely cannot be, and all three engines say so at that exact moment.
    # What is banned is a claim about the SITE or about the PRODUCT: that a
    # captcha here is out of reach, or that a 2Captcha key would not help.
    # That is the sentence a sibling repo shipped, and it is invisible to
    # every other check because nothing fails and the output is correct.
    banned = (
        "captcha solver is inapplicable",
        "no solve is ever attempted",
        "a captcha on this site cannot be solved",
        "captchas here cannot be solved",
        "2captcha cannot solve",
        "a 2captcha key would not help",
        "no key is ever charged",
        "this site's captcha is unsolvable",
    )
    offenders = []
    for path in pathlib.Path(REPO_ROOT).rglob("*"):
        if path.is_dir() or path.suffix not in (".py", ".md", ".yml", ".txt"):
            continue
        if ".git" in path.parts or "fixtures_generated" in path.name:
            continue
        if _in_virtualenv(path):
            continue
        if path.name == "smoke_test.py":
            # This file holds the banned list itself. Skipping it is not a
            # loophole: every other shipped file is scanned, and the list
            # living in one place is what makes the rule enforceable at all.
            continue
        text = path.read_text(encoding="utf-8", errors="replace").lower()
        for phrase in banned:
            if phrase in text:
                offenders.append(f"{path.name}: {phrase!r}")
    ok &= check("no shipped file claims a captcha here cannot be solved",
                not offenders)
    if offenders:
        for offender in offenders:
            print("        " + offender)

    # And the capability the policy claims must actually be wired: a
    # challenge state that says `solve` with no solver behind it would be the
    # same defect in the other direction.
    ok &= check("the policy sends a challenge to the solver",
                page_flow.should_solve("challenge") is True)
    ok &= check("...and nothing else is ever solved",
                not any(page_flow.should_solve(s)
                        for s in ("content", "empty", "shell", "blocked")))
    ok &= check("the solver knows Cloudflare Turnstile",
                hasattr(captcha_solver, "turnstile_task_for")
                and hasattr(captcha_solver, "TURNSTILE_INTERCEPT_JS"))
    ok &= check("...and enterprise reCAPTCHA, which is a separate task type",
                "RecaptchaV2EnterpriseTaskProxyless"
                in open(os.path.join(REPO_ROOT, "captcha_solver.py"),
                        encoding="utf-8").read())
    for engine in ENGINES:
        src = _engine_source(engine)
        if src is None:
            continue
        # A Challenge page publishes NO sitekey, so the interception has to
        # be installed before any page script runs. An engine that imported
        # the script and never installed it would look capable and not be.
        ok &= check(f"{engine} installs the Turnstile interception",
                    "TURNSTILE_INTERCEPT_JS" in src
                    and src.count("TURNSTILE_INTERCEPT_JS") >= 2)
    ok &= check("a sitekey-less detection raises rather than being paid for",
                _raises(lambda: captcha_solver.turnstile_task_for(
                    captcha_solver.CaptchaChallenge(kind="turnstile",
                                                    sitekey=""))))
    return ok


def test_page_flow_policy():
    group("STATE_POLICY — the triage as DATA, not three if-chains")
    ok = True
    for state in ("content", "empty", "shell", "challenge", "blocked"):
        ok &= check(f"{state} has a full policy row",
                    set(page_flow.STATE_POLICY[state]) ==
                    {"parse", "retry", "solve", "blocked"})
    ok &= check("content is parsed and not retried",
                page_flow.should_parse("content") and not page_flow.should_retry("content"))
    ok &= check("empty is a final answer, not a fault",
                not page_flow.should_parse("empty") and not page_flow.should_retry("empty"))
    ok &= check("shell is parsed after the wait, never refetched",
                page_flow.should_parse("shell") and not page_flow.should_retry("shell"))
    # A challenge is retried first; if the retries are spent and it is still
    # a challenge, the run is BLOCKED (exit 3), not empty (exit 4). With this
    # False, a Cloudflare interstitial would be parsed as a listing and
    # reported as "ran fine, found nothing" — the wrong verdict and the
    # wrong advice.
    ok &= check("a challenge that survives its retries counts as blocked",
                page_flow.counts_as_blocked("challenge") is True)
    ok &= check("but it is retried before that verdict is reached",
                page_flow.should_retry("challenge") is True)
    ok &= check("and it is never parsed",
                page_flow.should_parse("challenge") is False)
    ok &= check("blocked counts towards exit 3",
                page_flow.counts_as_blocked("blocked")
                and not page_flow.counts_as_blocked("empty"))
    ok &= check("an unknown state falls back to the blocked row",
                page_flow.should_parse("nonsense") is False)

    group("Retrying a block DOES help here — and the engines CONSULT that")
    # A policy constant nothing reads is the same defect as dead code.
    ok &= check("RETRY_ON_BLOCKED is True on this site",
                page_flow.RETRY_ON_BLOCKED is True)
    ok &= check("the budget is non-zero", page_flow.BLOCK_RETRIES_WITHOUT_POOL > 0)
    ok &= check("a pool buys more attempts",
                page_flow.BLOCK_RETRIES_WITH_POOL >= page_flow.BLOCK_RETRIES_WITHOUT_POOL)
    consulted = []
    for engine in ENGINES:
        src = open(os.path.join(REPO_ROOT, f"{engine}.py"), encoding="utf-8").read()
        consulted.append("RETRY_ON_BLOCKED" in src)
    ok &= check("every engine reads RETRY_ON_BLOCKED", all(consulted))

    group("Readiness — a count poll, never an evaluated string")
    ok &= check("MIN_CARD_MATCHES is above 1", page_flow.MIN_CARD_MATCHES > 1)
    ok &= check("the anchor is the event link itself, in every mode",
                all(page_flow.ready_selector(m) == SELECTORS["item_card"]
                    for m in ("markets", "events", "event")))
    ok &= check("min_matches is clamped by what the caller knows is there",
                page_flow.min_matches("event", 1) == 1)
    ok &= check("and is not raised above the floor",
                page_flow.min_matches("event", 50) == page_flow.MIN_CARD_MATCHES)
    # The site publishes the size of the whole CATALOGUE — 21,511 events
    # against a page of twenty — and never a per-page counter. It is recorded
    # beside the run and never used as an expectation: reading it as a gap
    # would report twenty-one thousand missing rows on a page that rendered
    # everything it was ever going to.
    ok &= check("the catalogue total is read where the site gives it",
                page_flow.total_events_on_page(fixture("listing")) > 20000)
    ok &= check("an event page publishes no such count",
                page_flow.total_events_on_page(fixture("event_multi")) is None)
    ok &= check("page_gap is None, always, and not 0",
                page_flow.page_gap(fixture("listing"), 21) is None)

    group("The payload answers before anything is waited for")
    # The fast path, and the reason a run takes seconds rather than minutes:
    # a page that shipped its markets needs no readiness wait and no scroll.
    ok &= check("a served listing is recognised as already answered",
                page_flow.payload_answered(fixture("listing")) is True)
    ok &= check("...and an event page too",
                page_flow.payload_answered(fixture("event_multi")) is True)
    ok &= check("a 404 page has not answered",
                page_flow.payload_answered(fixture("not_found")) is False)
    for engine_name in ENGINES:
        engine_text = _engine_source(engine_name)
        if engine_text is None:
            continue
        ok &= check(f"{engine_name} takes the fast path",
                    "payload_answered" in engine_text)

    calls = []

    def count(_sel):
        calls.append(1)
        return 0 if len(calls) < 4 else 9

    found = page_flow.wait_for_count(count, lambda ms: None, "x", 5, 5_000)
    ok &= check("wait_for_count returns the count it reached", found == 9)
    ok &= check("a wait that never satisfies still returns, bounded",
                page_flow.wait_for_count(lambda s: 0, lambda ms: None, "x", 5, 400) == 0)
    return ok


def test_scroll_loop():
    group("The scroll — the WINDOW, and THREE stable rounds")
    ok = True
    # The opposite of a sibling repo, whose body never scrolled. Here the
    # window is what moves, and every engine must scroll to the document's
    # own end rather than by a fixed wheel distance — a fixed wheel stopped
    # three rounds short of the bottom on that sibling's grid, so the
    # lazy-load trigger was never reached and a run took 30 of 50 cards while
    # looking settled.
    for engine in ENGINES:
        src = _engine_source(engine)
        if src is None:
            continue
        ok &= check(f"{engine} scrolls to document.body.scrollHeight",
                    "document.body.scrollHeight" in src)
        ok &= check(f"{engine} has no inner scroll container to chase",
                    "scroll_container" not in src)

    # A pause is not an ending: the next batch takes longer to arrive than a
    # single pause, so the loop needs three quiet rounds rather than one.
    counts = [3, 7, 13, 13, 13, 13, 13, 13]
    state = {"i": 0}
    heights = {"h": 1000}

    def count(_sel):
        return counts[min(state["i"], len(counts) - 1)]

    def scroll():
        state["i"] += 1
        heights["h"] += 500

    trace = page_flow.scroll_until_settled(
        count, scroll, lambda: heights["h"], lambda ms: None)
    ok &= check("the loop settles on the count the feed stopped at",
                trace["cards_after"] == 13)
    ok &= check("and records where it started", trace["cards_before"] == 3)
    ok &= check("and how many rounds it spent", trace["rounds"] >= 3)
    ok &= check("three stable rounds, not one",
                page_flow.SCROLL_STABLE_ROUNDS >= 3)

    # The measured case on THIS site: the grid never grows. Twelve rounds of
    # scrolling added zero events, headless and headful alike, with the
    # document height unchanged at 3,654px. The loop must settle and stop
    # rather than spending the whole budget chasing it.
    rounds = {"n": 0}

    def scroll2():
        rounds["n"] += 1

    trace2 = page_flow.scroll_until_settled(
        lambda s: 7, scroll2, lambda: 500, lambda ms: None)
    ok &= check("a feed that never grows settles and stops",
                trace2["cards_after"] == 7)
    ok &= check("and does not spend the whole budget",
                rounds["n"] <= page_flow.SCROLL_STABLE_ROUNDS + 1)

    # The scroll is a FALLBACK here and not the main event: the engines only
    # spend it when the payload did not answer. A loop that ran on every page
    # would cost four minutes a run proving what is already measured.
    ok &= check("the round budget is small, because nothing grows",
                page_flow.SCROLL_MAX_ROUNDS <= 6)

    # A feed that grows forever must not hang the run — and on an infinite
    # scroll that is not a hypothetical.
    forever = {"n": 0}

    def count3(_sel):
        forever["n"] += 1
        return forever["n"]

    page_flow.scroll_until_settled(count3, lambda: None,
                                   lambda: forever["n"] * 10,
                                   lambda ms: None)
    ok &= check("a forever-growing feed is bounded by the round budget",
                forever["n"] <= page_flow.SCROLL_MAX_ROUNDS * 2 + 2)
    return ok


def test_one_page_is_complete_not_partial():
    group("One page is a COMPLETE answer to this URL (from both sides)")
    ok = True
    # The family's most expensive bug was a dead next-page selector: one page
    # of three, exit 0, nobody noticed for months. The defence here cannot be
    # "report partial", because one page really is everything this URL has —
    # so it is "say so, loudly, in three places".
    ok &= check("the stop reason is its own, not `completed`",
                "listing_has_one_page" in COMPLETE_STOP_REASONS)
    for engine in ENGINES:
        src = _engine_source(engine)
        if src is None:
            continue
        ok &= check(f"{engine} sets it rather than staying silent",
                    "listing_has_one_page" in src)
        ok &= check(f"{engine} prints the note at parse time too",
                    "one_page_note" in src)

    group("A deeper reading of a market replaces a shallower one")
    # In --mode events page 1 names every market from the listing and pages
    # 2..N carry those same markets from their own event pages. Keeping the
    # first would throw away exactly the columns the extra fetches were for.
    shallow = Market(sku="m1", price=0.5, data_source="flight")
    deep = Market(sku="m1", price=0.5, condition_id="0xabc",
                  data_source="flight")
    merged, new_per_page, upgraded = merge_pages([(1, [shallow]), (2, [deep])])
    ok &= check("the deep row wins", len(merged) == 1
                and merged[0].condition_id == "0xabc")
    ok &= check("...and is counted as an upgrade, not as a new row",
                upgraded.get(2) == 1 and new_per_page.get(2) == 0)
    ok &= check("a shallow row never replaces a deep one",
                merge_pages([(1, [deep]), (2, [shallow])])[0][0].condition_id
                == "0xabc")
    ok &= check("rows arriving out of order still merge in page order",
                merge_pages([(2, [Market(sku="b")]), (1, [Market(sku="a")])])[0][0].sku
                == "a")
    ok &= check("a row with no sku is always kept",
                len(merge_pages([(1, [Market(sku=None), Market(sku=None)])])[0]) == 2)
    return ok


def test_writes_are_atomic():
    group("A write that dies partway leaves the previous good file alone")
    import contextlib
    import json as _json
    import output_writer
    import stat as _stat
    import tempfile
    ok = True

    # The defect, stated as what it destroys: `open(path, "w")` truncates
    # before a single byte is written, so a crash, a kill or a full disk
    # halfway through `json.dump` leaves a SHORTER file where a complete one
    # was. `save` already refuses to overwrite good output with an EMPTY
    # result; this is the same promise broken by a different route — the
    # previous good run destroyed by the attempt to replace it rather than
    # by its outcome.
    #
    # Measured on this repo before the fix: a 204,292-byte good `out.json`
    # came back 28 bytes and invalid.
    rows = [Market(sku="%012x" % i, url="https://polymarket.com/event/e",
                   title="market %d" % i) for i in range(200)]

    class _Boom(Exception):
        pass

    def _die_partway(obj, fp, *a, **k):
        # Signature matches json.dump(obj, fp, ...): the FILE is second.
        fp.write('[\n  {"sku": "000000000000",\n')
        raise _Boom("interrupted mid-write")

    @contextlib.contextmanager
    def _truncating(path, newline=None):
        with open(path, "w", encoding="utf-8", newline=newline) as fh:
            yield fh

    def _survives(writer):
        """Good file size, size after an interrupted write, stray files."""
        directory = tempfile.mkdtemp()
        target = os.path.join(directory, "out.json")
        real_atomic, real_dump = output_writer._atomic, _json.dump
        output_writer._atomic = writer
        try:
            output_writer.write_json(rows, target)
            good = os.path.getsize(target)
            _json.dump = _die_partway
            try:
                output_writer.write_json(rows, target)
            except _Boom:
                pass
            finally:
                _json.dump = real_dump
            after = os.path.getsize(target)
            try:
                _json.load(open(target, encoding="utf-8"))
                valid = True
            except Exception:  # noqa: BLE001 — "did it parse" is the question
                valid = False
            strays = [n for n in os.listdir(directory) if n != "out.json"]
            return good, after, valid, strays
        finally:
            output_writer._atomic = real_atomic

    # The CONTROL first: without it, "the file survived" could be a property
    # of the test rather than of the writer.
    good, after, valid, _ = _survives(_truncating)
    ok &= check("control: a truncating writer really does destroy it "
                "(%d bytes -> %d, parses: %s)" % (good, after, valid),
                after < good and not valid)

    good, after, valid, strays = _survives(output_writer._atomic)
    ok &= check("the previous good file survives an interrupted write",
                after == good and valid)
    ok &= check("...and no half-written temp file is left beside it",
                strays == [])

    # The half eight sibling repos get wrong. NamedTemporaryFile creates its
    # file 0600 and a rename keeps that, so an output nobody else can read
    # is the default unless the mode is set back deliberately.
    directory = tempfile.mkdtemp()
    target = os.path.join(directory, "mode.json")
    previous = os.umask(0o022)
    try:
        output_writer.write_json(rows, target)
        mode = _stat.S_IMODE(os.stat(target).st_mode)
        ok &= check("a new output is readable, not 0600 (got %s under umask "
                    "022)" % oct(mode), mode == 0o644)
        os.chmod(target, 0o600)
        output_writer.write_json(rows, target)
        kept = _stat.S_IMODE(os.stat(target).st_mode)
        ok &= check("...and a target somebody tightened keeps its own mode",
                    kept == 0o600)
    finally:
        os.umask(previous)

    # `newline=""` has to survive the move into the temp file, or the csv
    # module's own "\r\n" is translated again and every row gains a doubled
    # carriage return.
    #
    # The BEHAVIOUR cannot be tested here, and that is worth stating rather
    # than leaving as a check that looks load-bearing: the translation only
    # happens where os.linesep is "\r\n", so on Linux — and therefore on CI
    # — dropping `newline=""` changes the bytes not at all. Planting that
    # fault left the suite green, which is a hole in the suite and not a
    # pass. So the row count below is a sanity check, and the assertion that
    # can actually fail is the WIRING one after it.
    csv_path = os.path.join(directory, "out.csv")
    output_writer.write_csv(rows[:3], csv_path, row_cls=Market)
    raw = open(csv_path, "rb").read()
    ok &= check("the CSV has one line terminator per row plus the header",
                raw.count(b"\r\n") == 4 and raw.count(b"\r\r\n") == 0)

    # And the wiring: a writer that quietly goes back to `open` would pass
    # every check above that does not call it.
    source = open(os.path.join(REPO_ROOT, "output_writer.py"),
                  encoding="utf-8").read()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name not in ("write_json", "write_csv", "write_run_meta"):
            continue
        body = ast.get_source_segment(source, node) or ""
        ok &= check("%s() writes through _atomic" % node.name,
                    "_atomic(" in body and 'open(' not in body)
        if node.name == "write_csv":
            # The one that a Linux run cannot catch by behaviour.
            ok &= check("...and hands it newline='' for the csv module",
                        'newline=""' in body)
    return ok


def test_output_contract():
    group("The output contract")
    ok = True
    ok &= check("every mode yields the same row class",
                set(ROW_CLASS_BY_MODE.values()) == {Market})
    ok &= check("the three modes are the three views",
                set(ROW_CLASS_BY_MODE) == {"markets", "events", "event"})
    ok &= check("every mode is one row per sku",
                set(UNIQUE_BY_SKU_MODES) == set(ROW_CLASS_BY_MODE))
    ok &= check("Product is kept as an alias so family code keeps importing",
                Product is Market)
    ok &= check("JSON and CSV agree on column order",
                [f.name for f in fields(Market)]
                == list(asdict(Market()).keys()))
    ok &= check("source defaults to the main host, never to an empty string",
                SOURCE_DEFAULT == "polymarket.com"
                and Market().source == SOURCE_DEFAULT)
    # The family prefix, byte-identical and in order across six repos.
    ok &= check("the family prefix leads the schema, in order",
                [f.name for f in fields(Market)][:5]
                == ["source", "scraped_at", "url", "sku", "title"])
    # A column that is null on every row of every run should not exist.
    # These are the ones this repo dropped, with the reason in
    # output_writer's docstring.
    absent = {"brand", "original_price", "discount_pct", "rating", "in_stock",
              "review_count"}
    ok &= check("the columns this site has no data for are absent",
                not (absent & {f.name for f in fields(Market)}))

    group("Complete stop reasons")
    ok &= check("`completed` is complete", "completed" in COMPLETE_STOP_REASONS)
    # This check used to assert the OPPOSITE, and it was the position the
    # engines held: `no_new_products` was complete, as "the data-side
    # condition". There is no data-side condition to have in `--mode events`
    # — the walk is a finite list of event URLs page 1 named — and treating
    # an empty event page as the end of it reported a run that fetched 4 of
    # 21 pages as `complete`. Pinned in the new direction so reintroducing
    # the reason is a decision rather than a regression.
    ok &= check("`no_new_products` is NOT a complete stop reason",
                "no_new_products" not in COMPLETE_STOP_REASONS)
    ok &= check("one page of a one-page listing is complete",
                "listing_has_one_page" in COMPLETE_STOP_REASONS)
    ok &= check("a refused batch is NOT a complete stop reason",
                "next_batch_refused" not in COMPLETE_STOP_REASONS)
    ok &= check("nor is a block",
                not any(r.startswith("blocked") for r in COMPLETE_STOP_REASONS))
    return ok


def test_writers_and_finish_run():
    group("Writers")
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "out")
        # A run that finds nothing writes NOTHING — never replacing last
        # night's good output with [].
        with open(prefix + ".json", "w") as f:
            f.write('[{"sku": "keep-me"}]')
        rc = save([], prefix, "both")
        ok &= check("0 rows returns exit 4", rc == EXIT_NO_PRODUCTS)
        ok &= check("0 rows leaves the previous good output alone",
                    "keep-me" in open(prefix + ".json").read())
        rc = save([], prefix, "json", allow_empty=True)
        ok &= check("--allow-empty is the opt-out", rc == EXIT_NO_PRODUCTS
                    and json.load(open(prefix + ".json")) == [])

        # An empty CSV still carries its header, so a consumer reads a table
        # with no rows instead of failing on a zero-byte file.
        csv_path = os.path.join(tmp, "empty.csv")
        write_csv([], csv_path, row_cls=Market)
        header = next(csv_module.reader(open(csv_path)))
        ok &= check("an empty CSV keeps the header",
                    header == [f.name for f in fields(Market)])

        # `tags` is a LIST, and CSV cannot hold one. The family's writer
        # joins it with LIST_CSV_SEPARATOR so the cell stays readable in a
        # spreadsheet and round-trippable by splitting on the same string —
        # `repr()` of a Python list, which is the default if this is not
        # handled, is neither readable nor parseable by anything but Python.
        row = next(r for r in rows_of("listing") if r.tags)
        csv2 = os.path.join(tmp, "rows.csv")
        write_csv([row], csv2, row_cls=Market)
        body = list(csv_module.DictReader(open(csv2)))[0]
        ok &= check("tags is the one list column", isinstance(row.tags, list))
        ok &= check("...and the CSV joins it rather than repr-ing it",
                    body["tags"] == LIST_CSV_SEPARATOR.join(row.tags))
        ok &= check("...and it round-trips by splitting on the same string",
                    body["tags"].split(LIST_CSV_SEPARATOR) == row.tags)
        # Three list columns on this site, not one: the outcomes, their
        # prices and the CLOB token ids are index-aligned lists by design,
        # and the writer has to join every one of them.
        list_columns = {"tags", "outcomes", "outcome_prices", "clob_token_ids"}
        ok &= check("every OTHER column is scalar",
                    not any(isinstance(getattr(row, f.name), (list, dict))
                            for f in fields(Market)
                            if f.name not in list_columns))
        deep_row = rows_of("event_multi")[0]
        csv3 = os.path.join(tmp, "deep.csv")
        write_csv([deep_row], csv3, row_cls=Market)
        deep_body = list(csv_module.DictReader(open(csv3)))[0]
        ok &= check("the outcomes list is joined, not repr-ed",
                    deep_body["outcomes"]
                    == LIST_CSV_SEPARATOR.join(deep_row.outcomes))
        ok &= check("...and so are the CLOB token ids",
                    deep_body["clob_token_ids"]
                    == LIST_CSV_SEPARATOR.join(deep_row.clob_token_ids))
        ok &= check("the CSV round-trips the sku",
                    body["sku"] == row.sku)
        ok &= check("the list separator is still available for the family",
                    bool(LIST_CSV_SEPARATOR))

        group("finish_run — the status/exit mapping all three engines share")
        def run(rows, stop_reason, blocked=False, allow_empty=False):
            out = os.path.join(tmp, f"r{abs(hash(stop_reason))}{len(rows)}{blocked}")
            code = finish_run(rows, out, "json", allow_empty, blocked=blocked,
                              stop_reason=stop_reason, pages_requested=2,
                              pages_completed=1, start_url="u", final_url="u")
            meta_path = out + ".meta.json"
            meta = json.load(open(meta_path)) if os.path.exists(meta_path) else None
            return code, meta

        rows = rows_of("listing")
        code, meta = run(rows, "completed")
        ok &= check("a finished run is complete, exit 0",
                    code == 0 and meta["status"] == "complete")
        code, meta = run(rows, "next_batch_refused")
        ok &= check("a REFUSED batch is partial, exit 6",
                    code == EXIT_PARTIAL and meta["status"] == "partial")
        code, meta = run(rows, "no_new_products")
        ok &= check("a walk that stopped on an empty page is PARTIAL, exit 6",
                    code == EXIT_PARTIAL and meta["status"] == "partial")
        code, meta = run(rows, "pagination_exhausted")
        ok &= check("a feed that ran out is complete, exit 0",
                    code == 0 and meta["status"] == "complete")
        code, meta = run([], "blocked_cloudflare", blocked=True)
        ok &= check("blocked with no rows is exit 3", code == EXIT_BLOCKED)
        ok &= check("a FAILED run writes no sidecar beside good data",
                    meta is None)
        code, meta = run([], "completed")
        ok &= check("empty and not blocked is exit 4", code == EXIT_NO_PRODUCTS)

        # THE DISTINCTION A LIVE DEAD PROXY FOUND. Zero rows has three
        # causes and they are not the same thing (blocked is not empty).
        # This one used to return exit 4 — "ran fine, found nothing" — on a
        # run that never reached the site at all, while the sidecar beside
        # it correctly said `status: failed`, `pages_completed: 0`. A
        # pipeline branching on the exit code, which is what this family
        # says exit codes are for, would have recorded an empty catalogue.
        code, meta = run([], "page_load_timeout", allow_empty=True)
        ok &= check("0 rows because nothing was FETCHED is exit 5, not 4",
                    code == EXIT_FETCH_FAILED)
        ok &= check("and the sidecar says failed, not complete",
                    meta is not None and meta["status"] == "failed")
        code, meta = run([], "next_batch_refused", allow_empty=True)
        ok &= check("a refused batch with no rows is exit 5 too",
                    code == EXIT_FETCH_FAILED)
        code, meta = run([], "blocked_cloudflare", blocked=True, allow_empty=True)
        ok &= check("but a BLOCK still outranks both, at exit 3",
                    code == EXIT_BLOCKED)

        group("The sidecar records WHICH pages failed, by number")
        out = os.path.join(tmp, "meta")
        finish_run(rows, out, "json", False, blocked=False,
                   stop_reason="blocked_x", pages_requested=5, pages_completed=3,
                   pages_failed=[2, 4], start_url="u", final_url="u",
                   mode="markets", source="polymarket.com",
                   extra={"rows_new_per_page": {2: 10},
                          "pagination": "single-page"})
        meta = json.load(open(out + ".meta.json"))
        ok &= check("pages_failed is a list of numbers", meta["pages_failed"] == [2, 4])
        ok &= check("mode and source are recorded",
                    meta["mode"] == "markets"
                    and meta["source"] == "polymarket.com")
        ok &= check("the per-page row counts ride in the sidecar",
                    meta["rows_new_per_page"] == {"2": 10})
        ok &= check("and so does the pagination model, which a consumer "
                    "needs before comparing two runs",
                    meta["pagination"] == "single-page")
        ok &= check("extra cannot overwrite a run field",
                    meta["status"] == "partial")

    group("Merging and dedupe")
    seen = set()
    p1 = rows_of("listing", 1)
    ok &= check("a fresh batch keeps every row",
                len(dedupe_by_key(p1, seen)) == len(p1))
    # EXPECTED in --mode events rather than exceptional: page 1 is the
    # listing and names every market shallowly, so each event page re-states
    # markets page 1 already wrote. `merge_pages` is what keeps the DEEPER
    # reading of those; this plain dedupe is what the single-page modes use.
    ok &= check("the same listing again is fully dropped",
                dedupe_by_key(rows_of("listing", 2), seen) == [])
    ok &= check("dedupe_by_sku is the same function",
                dedupe_by_sku([], set()) == [])
    # A row with no key is always kept: there is nothing to check a duplicate
    # against, and dropping it would be a silent data loss.
    keyless = [Market(sku=None, title="a"), Market(sku=None, title="b")]
    ok &= check("keyless rows are kept, not collapsed",
                len(dedupe_by_key(keyless, set())) == 2)
    return ok


def test_diff():
    group("diff_runs — what counts as a change here")
    ok = True
    # THE CHECK THAT WOULD HAVE CAUGHT IT. This file arrived from a sibling
    # repo tracking `claps`, `reading_time_min` and `publication` — none of
    # which is a column here — so `diff_runs.py` compared eight fields absent
    # from every row of both runs and reported "no changes" for ever. Nothing
    # failed, because the checks below exercise the diff's MECHANICS with
    # hand-built rows and never ask whether its subject is real.
    columns = {f.name for f in fields(Market)}
    import diff_runs as _diff
    unreal = sorted(set(_diff.TRACKED_FIELDS) - columns)
    ok &= check(f"every tracked field is a real column {unreal or ''}", not unreal)
    stray = sorted(set(_diff.COUNT_FIELDS) - set(_diff.TRACKED_FIELDS))
    ok &= check(f"every count field is also tracked {stray or ''}", not stray)
    # And the columns a diff MUST watch on this site, named rather than
    # counted: a price monitor that failed to notice a market closing, or a
    # price moving, would be worth nothing.
    for essential in ("price", "closed", "volume", "title"):
        ok &= check(f"...and {essential} is among them",
                    essential in _diff.TRACKED_FIELDS)

    def row(**kw):
        base = dict(sku="will-the-fed-cut-in-september",
                    title="Will the Fed cut rates in September?",
                    price=0.62, outcome_prices=[0.62, 0.38],
                    best_bid=0.61, best_ask=0.63, spread=0.02,
                    last_trade_price=0.62, volume=1_000_000.0,
                    volume_24h=50_000.0, liquidity=120_000.0,
                    volume_scope="market", active=True, closed=False,
                    accepting_orders=True, end_date="2026-09-30T00:00:00Z",
                    data_source="flight")
        base.update(kw)
        return base

    out = diff_products([row()], [row(price=0.71, outcome_prices=[0.71, 0.29])])
    ok &= check("a real price move, same view, is `changed`",
                len(out["changed"]) == 1 and not out["source_changed"])
    ok &= check("...and the bucket names the column that moved",
                "price" in out["changed"][0]["changes"])

    # THE BUCKET THIS SITE NEEDS MOST. A row read off a listing has no spread
    # and carries the EVENT's volume; the same market read off its own event
    # page has a spread and the MARKET's volume. That is our two snapshots
    # differing, not the site.
    out = diff_products([row(spread=None, volume_scope="event",
                             volume=199_000_000.0, data_source="flight+jsonld")],
                        [row()])
    ok &= check("a column appearing with the view is `source_changed`, "
                "not `changed`",
                len(out["source_changed"]) == 1 and not out["changed"])
    ok &= check("the bucket names both views",
                out["source_changed"][0]["data_source"]
                == {"old": "flight+jsonld", "new": "flight"})

    # A DOM-sourced run against a payload run is the same artefact, and the
    # more likely one: a DOM row is event-level with a rounded volume.
    out = diff_products([row(data_source="dom", volume=200_000_000.0,
                             spread=None, best_bid=None, best_ask=None)],
                        [row()])
    ok &= check("a DOM run diffed against a payload run is `source_changed`",
                len(out["source_changed"]) == 1 and not out["changed"])

    # But a MARKET CLOSING alongside is a real event and must not be
    # swallowed by the same bucket. It is the most consequential thing that
    # can happen to a row and no price column shows it.
    out = diff_products([row(data_source="flight+jsonld", spread=None)],
                        [row(closed=True, active=False,
                             accepting_orders=False)])
    ok &= check("a market closing survives a view change",
                len(out["changed"]) == 1
                and "closed" in out["changed"][0]["changes"])

    # And so is the question being re-worded, which changes what the row
    # MEANS without touching its price.
    out = diff_products([row(data_source="flight+jsonld", spread=None)],
                        [row(title="Will the Fed cut rates by 50bps in "
                                   "September?")])
    ok &= check("a re-worded question survives a view change",
                len(out["changed"]) == 1
                and "title" in out["changed"][0]["changes"])

    group("The tolerance, which unlike the family's has a real use here")
    # A prediction market's price moves continuously: two runs minutes apart
    # differ by a tick on most rows, and a monitor alerted on every tick is a
    # monitor nobody reads.
    out = diff_products([row(price=0.620)], [row(price=0.624)],
                        price_tolerance_pct=1.0)
    ok &= check("a price ticking is `within_tolerance`",
                len(out["within_tolerance"]) == 1 and not out["changed"])
    out = diff_products([row(price=0.620)], [row(price=0.624)])
    ok &= check("and the DEFAULT reports it, deciding nothing for the reader",
                len(out["changed"]) == 1 and not out["within_tolerance"])
    out = diff_products([row(price=0.620)], [row(price=0.900)],
                        price_tolerance_pct=1.0)
    ok &= check("a real repricing is never absorbed by the tolerance",
                len(out["changed"]) == 1 and not out["within_tolerance"])

    group("Added, removed and unmatchable")
    out = diff_products([row()], [row(), row(sku="a-second-market")])
    ok &= check("a new market is `added`", len(out["added"]) == 1)
    out = diff_products([row(), row(sku="a-second-market")], [row()])
    ok &= check("a market that vanished is `removed`", len(out["removed"]) == 1)
    out = diff_products([row(sku=None)], [row(sku=None)])
    ok &= check("a row with no sku is counted, not silently dropped",
                out["unmatchable_old"] == 1 and out["unmatchable_new"] == 1)
    out = diff_products([row(), row()], [row()])
    ok &= check("a duplicate sku in one run is counted as unmatchable",
                out["unmatchable_old"] == 1)
    return ok


def _fail_on_change_source():
    """The `--fail-on-change` condition, as written."""
    src = open(os.path.join(REPO_ROOT, "diff_runs.py"), encoding="utf-8").read()
    match = re.search(r"if args\.fail_on_change and \(([^)]*)\)", src)
    return match.group(1) if match else src


def test_env_config():
    group("env_config — precedence and placeholders")
    ok = True
    ok &= check("every ENV_KEYS value is a real CLI destination",
                set(env_config.ENV_KEYS.values()) ==
                {"twocaptcha_key", "cdp_endpoint", "proxy", "url"})
    # A variable mapped onto a flag with a non-empty default would be
    # silently inert — a setting that looks configurable and is not.
    ok &= check("--out is deliberately NOT mapped",
                "out" not in env_config.ENV_KEYS.values())

    # .env.example must document exactly what the code reads, both ways.
    example = open(os.path.join(REPO_ROOT, ".env.example"), encoding="utf-8").read()
    documented = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", example, re.M))
    ok &= check("every ENV_KEYS name is in .env.example",
                set(env_config.ENV_KEYS) <= documented)
    ok &= check("every .env.example name is read by the code",
                documented <= set(env_config.ENV_KEYS))

    group("A COPIED .env.example must read as unset")
    # `cp .env.example .env` followed by a run used to connect with the
    # literal string `{login}-zone-...` as a username and get a 401 — the
    # confusing auth error a long way from its cause that this rule exists to
    # prevent. Round-tripped through the real loader.
    saved = {k: os.environ.get(k) for k in env_config.ENV_KEYS}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            with open(path, "w", encoding="utf-8") as f:
                f.write(example)
            with contextlib.redirect_stderr(io.StringIO()):
                env_config.load_env(path, override=True)
                # Every CREDENTIAL in the example must read as unset. The
                # two credentialled URLs are written the way the vendor
                # documents them, so a literal-only placeholder list misses
                # both — `cp .env.example .env` then connected with the
                # string `{login}-zone-...` as a username and got a 401 a
                # long way from its cause.
                for name in ("TWOCAPTCHA_KEY", "POLYMARKET_CDP_ENDPOINT",
                             "POLYMARKET_PROXY"):
                    ok &= check(f"{name} from a copied example reads as unset",
                                env_config.env_value(name) is None)
                # And the non-credential default must still be USABLE, or
                # the check above would pass by making everything unset.
                url = env_config.env_value("POLYMARKET_URL")
            ok &= check("POLYMARKET_URL from the example survives and is usable",
                        url is not None and is_supported_host(url))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return ok


def test_fingerprint_is_read_through_the_shared_helper():
    group("--fingerprint reads the UA through ONE helper")
    ok = True
    # The defect this pins was live in FOUR sibling repos at once and was
    # live here too, in the Selenium engine, until a live call to the API
    # showed what it returns. The UA is at `userAgent.userAgent` in the
    # chromium format and at `data.ua` in the raw one; `userAgent.value` —
    # which that engine read — exists in NEITHER. So `--fingerprint` set no
    # user agent at all, silently, and the run presented a Windows
    # fingerprint's screen, locale and timezone over a local Chromium's UA.
    # That is the identity MISMATCH the flag exists to avoid.
    for engine in ENGINES:
        source = _engine_source(engine)
        if source is None:
            continue
        if "fingerprint" not in source:
            continue
        ok &= check(f"{engine} does not reach into the response shape itself",
                    'get("userAgent")' not in source
                    and '["userAgent"]' not in source)

    # And the helper itself, against the three shapes the API is known to
    # return. Fixtures rather than a live call: the suite must pass offline.
    ok &= check("chromium format: userAgent.userAgent",
                fingerprint_user_agent({"userAgent": {"userAgent": "UA-1"}}) == "UA-1")
    ok &= check("raw format: data.ua",
                fingerprint_user_agent({"data": {"ua": "UA-2"}}) == "UA-2")
    ok &= check("a bare string is accepted too",
                fingerprint_user_agent({"userAgent": "UA-3"}) == "UA-3")
    ok &= check("and `value`, which the API does NOT return, is still read "
                "rather than being made an error — a response shape this "
                "repo has not seen is not a reason to set no UA",
                fingerprint_user_agent({"userAgent": {"value": "UA-4"}}) == "UA-4")
    ok &= check("nothing recognisable -> None, never a fabricated UA",
                fingerprint_user_agent({"userAgent": {}}) is None)

    group("Its kwargs are ones the driver actually accepts")
    # An unknown key in new_context(**kwargs) is a TypeError at launch, on
    # the paid path, at runtime.
    fp = {"userAgent": {"userAgent": "UA"},
          "screen": {"width": 1920, "height": 1080},
          "intl": {"contentLocale": "en-US", "timeZone": "America/New_York"}}
    kwargs = playwright_context_kwargs(fp)
    try:
        from playwright.sync_api import Browser
        allowed = set(inspect.signature(Browser.new_context).parameters)
        unknown = sorted(set(kwargs) - allowed)
        ok &= check(f"every context kwarg is a real one "
                    f"{'' if not unknown else unknown}", not unknown)
    except ImportError:
        skips_note = "playwright absent, context-kwarg binding not checked"
        ok &= check(skips_note, True)

    # The locale must come from the fingerprint, not be built out of its
    # country: a sibling family shipped `en-{country}` and gave every German
    # fingerprint the locale `en-DE`, which is not a locale anyone has.
    ok &= check("locale comes from the fingerprint's own intl block",
                kwargs.get("locale") == "en-US")
    ok &= check("and so does the timezone, which was never applied at all "
                "in four sibling repos",
                kwargs.get("timezone_id") == "America/New_York")
    return ok


def test_fingerprint_cache_is_key_aware():
    group("a cached fingerprint must not make a bad key look good")
    ok = True
    import fingerprint_client as fc

    params = {"format": "chromium", "tags": "Windows", "country": "us"}
    a = fc._cache_path("/tmp", params, False, "key-one")
    b = fc._cache_path("/tmp", params, False, "key-two")
    same = fc._cache_path("/tmp", params, False, "key-one")
    # Measured 2026-09-16 before this was fixed: get_fingerprint() with the
    # key "deadbeef"*4 returned fingerprint 5393493 off disk and raised
    # nothing, because a REAL key had cached the same parameters earlier. A
    # user whose fingerprint subscription lapsed would see --fingerprint keep
    # working on their own machine and 401 on a fresh one — the family's "a path
    # that looks like it works", in the one place this family has already
    # been bitten five times.
    ok &= check("two keys do not share a cache entry", a != b)
    ok &= check("the same key is stable across calls", a == same)
    ok &= check("different parameters still differ",
                a != fc._cache_path("/tmp", {**params, "country": "de"},
                                    False, "key-one"))
    # The key must not be recoverable from the path it produces.
    ok &= check("the key never reaches the filename",
                "key-one" not in a and len(pathlib.Path(a).stem) == 16)
    # And the caller must actually pass it — a key-aware helper nobody hands
    # a key to is the defect this family names dead policy.
    src = open(os.path.join(REPO_ROOT, "fingerprint_client.py"),
               encoding="utf-8").read()
    ok &= check("get_fingerprint passes the key to the cache path",
                src.count("_cache_path(cache_dir, params, generate, api_key)") == 2)
    return ok


def test_proxy_pool():
    group("Credentials never reach argv or a log")
    ok = True
    url = "http://user:" + "s3cr3t" + "@exit.example.com:2334"
    masked = mask(url)
    ok &= check("the password is masked", "s3cr3t" not in masked)
    ok &= check("the host and port are KEPT — that is the point of the log",
                "exit.example.com" in masked and "2334" in masked)
    scrubbed, credentials = split_credentials(url)
    ok &= check("split_credentials strips them from the address",
                "s3cr3t" not in scrubbed and credentials == ("user", "s3cr3t"))
    pw = to_playwright(url)
    ok &= check("Playwright gets them in its own fields, not in the server URL",
                pw["password"] == "s3cr3t" and "s3cr3t" not in pw["server"])

    group("A worker owns one exit; rotation is a fresh browser")
    pool = ProxyPool(["http://a@h1:1", "http://b@h2:2", "http://c@h3:3"])
    first = pool.current
    pool.advance("test")
    ok &= check("advance moves to a different exit", pool.current != first)
    ok &= check("the pool knows its size", len(pool) == 3)
    return ok


def test_credentials_never_reach_a_log():
    group("An EXCEPTION MESSAGE is a log")
    ok = True
    secret = "hunter2"
    # Concatenated rather than interpolated, so no line in this file holds a
    # complete `scheme://user:pass@host` literal. That keeps ci_checks.py's
    # credential scan meaningful on the one file where a real credential is
    # most likely to be pasted while debugging — an allowlist entry here
    # would switch the check off exactly where it matters.
    endpoint = "ws://user:" + secret + "@cb.2captcha.com:9222"
    for engine in ENGINES:
        try:
            module = __import__(engine)
        except ImportError:
            continue
        masker = getattr(module, "_mask_credentials", None)
        if masker is None:
            ok &= check(f"{engine} has a credential masker", False)
            continue
        # Globally, not once: a Playwright connection error repeats the
        # endpoint five times, and a masker that handles the first prints the
        # password the other four while looking like it works.
        repeated = " ".join([endpoint] * 5)
        ok &= check(f"{engine} masks EVERY occurrence",
                    secret not in masker(repeated))
        ok &= check(f"{engine} keeps the host and port",
                    "cb.2captcha.com:9222" in masker(endpoint))
    # And the solver redacts a key out of an error message, because the
    # fingerprint API takes its key as a query parameter and `requests` puts
    # the full URL into the text of every error it raises.
    key = "a" * 32
    redacted = captcha_solver._redact(f"GET https://x/y?key={key} failed")
    ok &= check("the solver redacts a key from an error message",
                key not in redacted)
    return ok


def test_driver_primitives_tolerate_a_navigation():
    group("Every driver primitive survives the page moving under it")
    ok = True
    # The canary's FIRST dispatch caught this, which is exactly why the family rule says
    # to dispatch it once rather than trusting the badge. A scroll batch was
    # polling the card count when the page navigated — Cloudflare's challenge
    # can arrive at any moment here — and one engine raised
    # `Execution context was destroyed, most likely because of a navigation`.
    # Exit 1, a CRASH, where the honest answer was "blocked".
    #
    # Its two twins had guarded the same call from the start. That is the
    # same shape as the refused-GraphQL threshold: two engines agree, one
    # does not, and only a live run in a different environment shows it.
    #
    # Checked as TEXT so this needs no engine library, and by structure
    # rather than by phrasing: the function must contain a try and a return
    # of 0.
    for engine in ENGINES:
        source = _engine_source(engine)
        if source is None:
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name != "_count":
                continue
            guarded = any(isinstance(child, ast.Try) for child in node.body)
            zero = any(isinstance(child, ast.Return)
                       and isinstance(child.value, ast.Constant)
                       and child.value.value == 0
                       for child in ast.walk(node))
            ok &= check(f"{engine}._count catches the driver's error", guarded)
            ok &= check(f"{engine}._count answers 0 rather than raising", zero)
            break
        else:
            ok &= check(f"{engine} has a _count primitive", False)

    # The other primitives the scroll loop drives, for the same reason.
    for engine in ENGINES:
        source = _engine_source(engine)
        if source is None:
            continue
        tree = ast.parse(source)
        for name in ("_page_height", "_scroll_to_bottom"):
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == name:
                    guarded = any(isinstance(c, ast.Try) for c in node.body)
                    ok &= check(f"{engine}.{name} is guarded too", guarded)
                    break
            else:
                ok &= check(f"{engine} has {name}", False)
    return ok


def test_concurrency_machinery(skips):
    """Drive the worker pool with the browser stubbed out.

    A live run cannot always reach this. Page 1 is fetched alone and its
    answer decides whether the rest may be addressed, so a blocked page 1
    means the workers never start and a live test would pass by not running.

    The pool only exists in the Playwright engine, and only in --mode events,
    where page 1 is the listing and pages 2..N are its event pages (Selenium
    and pyppeteer walk them one at a time and say so), which is why this
    group targets that engine alone.
    """
    group("the event-page worker pool, with no browser in it")
    ok = True
    try:
        import playwright_scraper as eng
    except ImportError:
        skips.append("playwright_scraper (playwright not installed)")
        return ok

    import threading
    import types

    class _Args:
        delay = 0
        out = "unused"

    def _run(pages, behaviour, concurrency=3):
        """Drive the real dispatcher against a stubbed session + fetcher.

        `behaviour(page_num)` returns the PageOutcome for that page, or
        raises to simulate a worker dying.
        """
        seen, lock = [], threading.Lock()
        fake_session = types.SimpleNamespace(
            pool=None, close=lambda: None, open=lambda: fake_session)

        def fake_fetch(session, args, pool, page_num, url):
            with lock:
                seen.append(page_num)
            return behaviour(page_num, url)

        real_session, real_fetch, real_pw = (
            eng._BrowserSession, eng._fetch_one_page, eng.sync_playwright)
        eng._BrowserSession = lambda *a, **k: fake_session
        eng._fetch_one_page = fake_fetch
        # The dispatcher opens a Playwright context per worker; hand it one
        # that does nothing rather than launching three real browsers.
        #
        # A real CLASS, not a SimpleNamespace with `__enter__` attached:
        # Python looks dunder methods up on the TYPE, so an instance
        # attribute named `__enter__` is never called and `with` raises —
        # which the worker's own except-clause swallows, leaving a test that
        # "passes" against zero workers. It cost this check a debugging pass.
        class _NoPlaywright:
            def __enter__(self):
                return None

            def __exit__(self, *exc):
                return False

        eng.sync_playwright = _NoPlaywright
        try:
            specs = [(n, "https://polymarket.com/event/test-event-%02d" % n)
                     for n in pages]
            return eng._fetch_pages_concurrently(_Args(), None, specs,
                                                 concurrency), seen
        finally:
            eng._BrowserSession, eng._fetch_one_page, eng.sync_playwright = (
                real_session, real_fetch, real_pw)

    def good(page_num, url, rows=3):
        o = eng.PageOutcome(page_num=page_num, url=url)
        o.products = [Market(sku="%012x" % (page_num * 1000 + i), url=url,
                           title="t%d" % i) for i in range(rows)]
        o.state = "content"
        return o

    # 1. Every queued page is fetched EXACTLY once. A page fetched twice is
    #    paid for twice and deduped silently; a page fetched zero times is a
    #    hole the run would report as complete.
    (results, unattempted, exhausted), seen = _run(
        list(range(2, 10)), lambda n, u: good(n, u))
    ok &= check("every queued event page is fetched", sorted(seen) == list(range(2, 10)))
    ok &= check("...exactly once", len(seen) == len(set(seen)))
    ok &= check("every fetch produced an outcome", len(results) == 8)
    ok &= check("nothing is left unattempted when all succeed", unattempted == [])
    ok &= check("the end-of-listing event did not fire", not exhausted)

    # 2. Outcomes come back in ARRIVAL order and must be restorable to PAGE
    #    order — the family's "merge in page order, not arrival order". With workers
    #    the two genuinely differ.
    ordered = sorted(results, key=lambda o: o.page_num)
    ok &= check("outcomes carry their page number",
                [o.page_num for o in ordered] == list(range(2, 10)))
    ok &= check("...and each kept its own URL",
                all(str(o.page_num).zfill(2) in o.url for o in ordered))

    # 3. A page with no rows does NOT end dispatch, and this check used to
    #    assert the reverse — "an empty page stops dispatch", justified by
    #    "asking for 40 pages of a listing that holds three fetches 37 empty
    #    ones". That justification is a sibling repo's, where pages are
    #    consecutive days and page N+1 is a guess. Here every spec is an
    #    event URL that page 1 NAMED, the queue is capped at `--pages - 1`,
    #    and the engine logs how long the walk really is before starting it.
    #    So the saving did not exist and the cost did: one empty page at
    #    position 4 left 17 of 20 event pages unfetched, under
    #    `status: complete` and exit 0.
    def empty_at_4(page_num, url):
        return good(page_num, url, rows=0 if page_num == 4 else 3)

    (results, unattempted, exhausted), seen = _run(
        list(range(2, 22)), empty_at_4, concurrency=2)
    ok &= check("an empty event page does not stop dispatch", not exhausted)
    ok &= check("...so every planned event page is still fetched",
                sorted(seen) == list(range(2, 22)))
    ok &= check("...and none is left unattempted", unattempted == [])
    ok &= check("...while the empty page still comes back as an outcome",
                any(o.page_num == 4 and not o.products for o in results))

    # A page that FAILS is a different thing from a page that is empty, and
    # the two must not be conflated: the first is a hole in the data, the
    # second is a fact about that event.
    def fail_at_4(page_num, url):
        o = good(page_num, url)
        if page_num == 4:
            o.products, o.load_failed = [], True
        return o

    (results, unattempted, exhausted), seen = _run(
        list(range(2, 12)), fail_at_4, concurrency=2)
    ok &= check("a failed page is not reported as ok",
                any(o.page_num == 4 and not o.ok for o in results))
    ok &= check("...and does not stop the other event pages either",
                sorted(seen) == list(range(2, 12)))

    # 4. A worker that raises must not hang the run and must not take its
    #    siblings' pages with it. This is the one that would otherwise be
    #    discovered as a hung CI job.
    def explode_on_5(page_num, url):
        if page_num == 5:
            raise RuntimeError("simulated worker death")
        return good(page_num, url)

    (results, unattempted, exhausted), seen = _run(
        list(range(2, 8)), explode_on_5, concurrency=2)
    ok &= check("a dying worker does not hang the run", True)  # reaching here IS the check
    ok &= check("...and its siblings' pages still arrive",
                {o.page_num for o in results} >= {2, 3, 4})
    ok &= check("...and nothing claims the dead worker's pages succeeded",
                5 not in {o.page_num for o in results})

    # 5. The pool is refused where it cannot help, and that refusal is DATA
    #    rather than three copies of an if-chain.
    ok &= check("--mode events may use workers",
                page_flow.concurrency_limit(
                    "https://polymarket.com/predictions", "events") is None)
    for url, mode in (("https://polymarket.com/predictions", "markets"),
                      ("https://polymarket.com/politics", "markets"),
                      ("https://polymarket.com/event/fed-762", "event")):
        ok &= check("%s in --mode %s is capped at one worker" % (url, mode),
                    page_flow.concurrency_limit(url, mode) == 1)
        ok &= check("...with a reason naming --mode events",
                    "--mode events" in
                    (page_flow.concurrency_refusal(url, mode) or ""))
    return ok


def test_engine_parity(skips):
    group("The three engines agree — flags, in BOTH directions")
    ok = True
    flagsets = {}
    sources = {}
    for engine in ENGINES:
        src = open(os.path.join(REPO_ROOT, f"{engine}.py"), encoding="utf-8").read()
        sources[engine] = src
        flagsets[engine] = set(re.findall(r'p\.add_argument\("(--[a-z0-9-]+)"', src))

    # `events_on_page_1` must be counted from PAGE 1's OWN rows.
    #
    # Counting it over the MERGED rows asks a different question, because
    # `--mode events` replaces a listing row in place with the deeper read
    # from its event page and the replacement carries that page's number. So
    # `r.page == 1` over the merged set counts the events that happened NOT
    # to be upgraded. Measured on a real ten-page walk: 3 reported where
    # page 1 had named 11, printed beside `total_events: 23475` — which is
    # exactly the comparison a reader makes to judge how much of the
    # catalogue a run saw.
    #
    # Checked at the source, because the sidecar is assembled inline in each
    # engine rather than in a function a test can call — and checked in all
    # three, because this is the shape of mistake that gets fixed in one.
    for engine in ENGINES:
        src = sources[engine]
        expression = re.search(r'"events_on_page_1":(.*?)\n\s*"',
                               src, re.S)
        ok &= check("%s computes events_on_page_1" % engine,
                    expression is not None)
        if expression:
            body = expression.group(1)
            ok &= check("...from page 1's own outcome, not the merged rows",
                        "o.page_num == 1" in body and "all_rows" not in body)

    # The family contract. Every engine must carry all of these.
    contract = {"--url", "--pages", "--category", "--format", "--out", "--delay",
                "--retries", "--retry-delay", "--concurrency", "--proxy",
                "--proxy-file", "--proxy-rotate", "--proxy-shuffle",
                "--proxy-block-retries", "--twocaptcha-key", "--captcha-api",
                "--solve-captcha", "--min-score", "--cdp-endpoint",
                "--allow-empty", "--dump-html", "--headless", "--headful",
                "--mode"}
    for engine, flags in flagsets.items():
        missing = contract - flags
        ok &= check(f"{engine} carries the whole contract "
                    f"{'' if not missing else sorted(missing)}", not missing)

    # And the DOCUMENTED differences, asserted in both directions so closing
    # one needs a README edit rather than a quiet patch.
    documented_extra = {
        # --cdp-connect-timeout is on the two engines that can actually USE
        # an authenticated CDP endpoint. Selenium cannot (chromedriver's
        # debuggerAddress has nowhere to put a password), so a connect
        # timeout there would be a flag for a path that does not exist.
        "playwright_scraper": {"--locale", "--fingerprint", "--fp-tags",
                               "--fp-country", "--browser-channel",
                               "--cdp-connect-timeout"},
        "selenium_scraper": {"--locale", "--fingerprint", "--fp-tags",
                             "--fp-country"},
        "puppeteer_scraper": {"--chromium-path", "--cdp-connect-timeout"},
    }
    for engine, extra in documented_extra.items():
        actual = flagsets[engine] - contract
        ok &= check(f"{engine}'s extra flags are exactly the documented set",
                    actual == extra)

    group("Every shared-module call binds against the real signature")
    problems = []
    for engine in ENGINES:
        path = os.path.join(REPO_ROOT, f"{engine}.py")
        tree = ast.parse(open(path, encoding="utf-8").read())
        imported = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in SHARED_MODULES:
                for alias in node.names:
                    imported[alias.asname or alias.name] = (node.module, alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = None
            if isinstance(node.func, ast.Name) and node.func.id in imported:
                module, name = imported[node.func.id]
                fn = getattr(SHARED_MODULES[module], name, None)
            elif (isinstance(node.func, ast.Attribute)
                  and isinstance(node.func.value, ast.Name)
                  and node.func.value.id in SHARED_MODULES):
                fn = getattr(SHARED_MODULES[node.func.value.id], node.func.attr, None)
            if fn is None or not callable(fn):
                continue
            if any(isinstance(a, ast.Starred) for a in node.args):
                continue
            if any(k.arg is None for k in node.keywords):
                continue
            try:
                signature = inspect.signature(fn)
            except (TypeError, ValueError):
                continue
            try:
                signature.bind(*[object()] * len(node.args),
                               **{k.arg: object() for k in node.keywords})
            except TypeError as exc:
                problems.append(f"{engine}:{node.lineno} {getattr(fn,'__name__','?')}: {exc}")
    ok &= check(f"no call site disagrees with its callee "
                f"{'' if not problems else problems[:3]}", not problems)

    group("Every engine imports its driver at MODULE level")
    # Without this the module imports cleanly with no driver installed, the
    # skip below never fires, and CI's engine-smoke job cannot notice a
    # broken import.
    drivers = {"playwright_scraper": "playwright",
               "selenium_scraper": "selenium",
               "puppeteer_scraper": "pyppeteer"}
    for engine, driver in drivers.items():
        tree = ast.parse(open(os.path.join(REPO_ROOT, f"{engine}.py"),
                              encoding="utf-8").read())
        top_level = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(driver):
                top_level.append(node)
            if isinstance(node, ast.Import):
                top_level += [a for a in node.names if a.name.startswith(driver)]
        ok &= check(f"{engine} imports {driver} at module level", bool(top_level))

    group("The browser channel — unforced here, and that is a measurement")
    # The opposite of a sibling repo, which must drive real Chrome or be
    # refused. Playwright's bundled Chromium was measured serving the full page,
    # so no channel is forced — and pinning that here is what stops someone
    # copying the sibling's default back in and quietly changing what the
    # README's numbers describe.
    try:
        import playwright_scraper as pws
        ok &= check("Playwright forces no browser channel",
                    pws.DEFAULT_BROWSER_CHANNEL is None)
    except ImportError:
        skips.append("playwright_scraper (playwright not installed)")
    sel = _engine_source("selenium_scraper") or ""
    ok &= check("Selenium says there is nothing to choose",
                "there is nothing to choose" in sel)
    pup = _engine_source("puppeteer_scraper") or ""
    # This engine's OWN bundled Chromium is build 117.0.5938.0 and the UA
    # follows the browser's real version, so it announces `Chrome/117`. On a
    # sibling site that build was refused; polymarket.com was measured
    # serving it (README). The engine and the README both name the build and
    # --chromium-path, so a reader who does meet a refusal knows the one
    # thing that differs between this engine and its twins.
    ok &= check("pyppeteer names the Chromium build it bundles",
                "117.0.5938.0" in pup)
    ok &= check("...and tells the reader to pass --chromium-path",
                "--chromium-path" in pup)
    ok &= check("...and the README agrees",
                "117.0.5938.0" in open(
                    os.path.join(REPO_ROOT, "README.md"),
                    encoding="utf-8").read())

    group("The coverage floor is one number, not three")
    floors = []
    for engine in ENGINES:
        src = _engine_source(engine)
        match = re.search(r"^FIELD_FLOOR = (\d+)", src or "", re.M)
        floors.append(match.group(1) if match else None)
    ok &= check(f"all three engines share a FIELD_FLOOR ({floors[0]})",
                len(set(floors)) == 1 and floors[0] is not None)

    group("Engines import cleanly (skipped if the driver is absent)")
    for engine in ENGINES:
        try:
            __import__(engine)
            ok &= check(f"{engine} imports", True)
        except ImportError as exc:
            skips.append(f"{engine} ({exc})")
            print(f"  SKIP  {engine} — {exc}")
    return ok


def test_module_attributes_exist(skips):
    group("Every `module.name` an engine reaches for actually exists")
    ok = True
    # The gap the signature-binding check leaves, found by a live run rather
    # than by reading. `_min_matches` in one engine called
    # `page_flow.expected_cards(...)` — a name renamed in the other two and
    # not in that one — and the run died with AttributeError on its FIRST
    # fetch, exit 1. Invisible to import, to --help, to compileall, to the
    # undefined-NAME walk (it is an attribute, not a name) and to 490 green
    # assertions, because nothing but a live fetch reaches that line.
    #
    # This walks every `page_flow.X` and `product_parser.X` in every engine
    # and asserts X is really there. It needs no engine library: the modules
    # being reached INTO are the shared ones, and the reaching files are read
    # as text.
    for engine in ENGINES:
        source = _engine_source(engine)
        if source is None:
            skips.append(f"{engine} (source missing)")
            continue
        tree = ast.parse(source)
        missing = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            if not isinstance(node.value, ast.Name):
                continue
            module = SHARED_MODULES.get(node.value.id)
            if module is None:
                continue
            if not hasattr(module, node.attr):
                missing.append(f"{node.value.id}.{node.attr}")
        ok &= check(f"{engine} reaches for nothing that is not there "
                    f"{'' if not missing else sorted(set(missing))}",
                    not missing)
    return ok


# The names `python3 -m venv` is actually told to use around here: the three
# the README's own instructions produce, plus the per-engine suffix form the
# "one virtualenv per engine" advice leads to.
CONVENTIONAL_VENVS = (".venv", "venv", "env", ".venv-playwright",
                      "venv-selenium", ".venv-pw", "venv_puppeteer")


def test_virtualenvs_in_the_tree_are_ignored():
    group("The virtualenv names this README leads people to are ignored")
    import subprocess
    ok = True
    # ASSERTED FOR THE CONVENTIONAL NAMES, and REPORTED for anything else.
    #
    # The first version of this check asserted that EVERY directory holding a
    # `pyvenv.cfg` is ignored, "whatever its name". That is a promise
    # `.gitignore` cannot keep — a glob cannot recognise a virtualenv — and
    # the cost showed up immediately: a fresh clone, with `python3 -m venv
    # myenv` run in it exactly as a new reader might, failed its first
    # `python3 smoke_test.py` on this check alone.
    #
    # That is the failure this suite exists to avoid rather than to cause: a
    # guard somebody has to argue with on their first command is one they
    # learn to suppress, and the next real finding goes with it. So the hard
    # assertion covers what the project can actually promise — the names its
    # own instructions produce — and an unexpected name gets a line of
    # output instead of a red suite.
    for name in CONVENTIONAL_VENVS:
        # Probe a path INSIDE the directory, not the directory itself. A
        # trailing-slash pattern only matches something git can see IS a
        # directory, so asking about a name that does not exist in this
        # checkout answers "not ignored" for every pattern that would in
        # fact cover it — the first version of this check failed on five of
        # the seven names it had just been written to cover.
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", "-q", name + "/pyvenv.cfg"],
            cwd=REPO_ROOT, capture_output=True)
        if result.returncode == 128:
            print("  SKIP  not a git checkout — cannot ask what is ignored")
            return ok
        ok &= check("a virtualenv called %s/ would be ignored" % name,
                    result.returncode == 0)
    # `--no-index` is load-bearing HERE and not decoration. `git
    # check-ignore` skips TRACKED paths by default, and `.env.example` is
    # tracked — so without it this answers "not ignored" whatever the
    # patterns say, and the assertion could never fail. Found by planting
    # the fault (commenting out the `!.env.example` negation) and watching
    # the suite stay green.
    ok &= check("...and .env.example is still NOT ignored",
                subprocess.run(["git", "check-ignore", "--no-index", "-q",
                                ".env.example"],
                               cwd=REPO_ROOT,
                               capture_output=True).returncode != 0)

    unexpected = []
    for cfg in pathlib.Path(REPO_ROOT).rglob("pyvenv.cfg"):
        if ".git" in cfg.parts:
            continue
        rel = cfg.parent.relative_to(REPO_ROOT)
        if subprocess.run(["git", "check-ignore", "-q", str(rel)],
                          cwd=REPO_ROOT, capture_output=True).returncode != 0:
            unexpected.append(str(rel))
    if unexpected:
        print("  NOTE  %s is a virtualenv and is not ignored here. Nothing "
              "is wrong with it; `git add -A` would just pick it up. Add it "
              "to .gitignore, or name it .venv." % ", ".join(unexpected))
    return ok


def test_the_canary_covers_all_three_engines():
    group("The live canary runs every engine the README promises")
    ok = True
    # The offline suite asserts the three engines take the same flags, bind
    # the same shared-module signatures and share one `finish_run`, so their
    # exit codes and sidecars cannot drift. None of that tests whether they
    # still agree about the SITE, and for a while only the primary engine ran
    # against it on a schedule.
    #
    # A third-party audit offered two remedies: declare Playwright the only
    # supported engine, or check the others live. The README promises three,
    # so this pins the second — and pins it against the README rather than
    # against a hardcoded list, so dropping an engine from one without the
    # other fails here.
    path = os.path.join(REPO_ROOT, ".github", "workflows", "canary.yml")
    if not os.path.exists(path):
        # The Dockerfile copies no .github/, and this suite runs inside the
        # image at build time. Keyed on the whole directory being absent, not
        # on this file being missing, so a deleted workflow still fails.
        if not os.path.exists(os.path.join(REPO_ROOT, ".github")):
            print("  SKIP  no .github/ here (the image carries none)")
            return ok
        return check("the canary workflow exists", False)
    canary = open(path, encoding="utf-8").read()
    for engine in ENGINES:
        # INVOKED, not merely mentioned. The first version of this check
        # looked for the file name anywhere in the workflow, and an `echo`
        # naming the engine was enough to satisfy it — planting the fault
        # (removing the line that runs selenium, leaving the line that logs
        # its exit code) left the suite green.
        ok &= check("the canary runs %s" % engine,
                    bool(re.search(r"bin/python\s+%s\.py" % re.escape(engine),
                                   canary)))
    ok &= check("...and compares them on ids rather than on prices",
                "STABLE" in canary and "disagree on which markets exist"
                in canary)
    return ok


def test_tree_scanners_skip_virtualenvs():
    group("Every tree-wide scanner skips a virtualenv (structurally)")
    ok = True
    # Pinned as WIRING rather than by content, because the three scanners
    # fail in three different ways and only one of them fails loudly:
    #
    #   describes-this-site   flags pip's vendored code -> false FAILURE
    #   dead-name corpus      adopts it as a reader     -> false PASS
    #   banned wording        nothing in a venv matches -> no effect today
    #
    # Only the first is visible from a planted fault, so a control on the
    # other two stays green and proves nothing. Asserting that each scanner
    # carries the guard is what makes all of them a decision.
    source = open(os.path.join(REPO_ROOT, "smoke_test.py"),
                  encoding="utf-8").read()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = ast.get_source_segment(source, node) or ""
        if "rglob(" not in body:
            continue
        if "pyvenv.cfg" in body:
            # A scanner whose JOB is to find virtualenvs must walk into
            # them. Exempted by what it looks for rather than by name, so
            # the exemption cannot be claimed by a scanner that merely
            # mentions one.
            continue
        ok &= check("%s() walks the tree and skips virtualenvs" % node.name,
                    "_in_virtualenv" in body)
        # ASSEMBLED, not written out: this function is itself scanned by
        # the loop above, so spelling the names here would make the check
        # fail on its own body. Same reason the banned-wording check builds
        # its phrases from pieces rather than exempting the file that holds
        # them — the file most likely to acquire a stray one is the one
        # nobody scans.
        name = "ven" + "v"
        by_name = ['"' + part + '"' for part in ("." + name, name)]
        ok &= check("...and does not skip them by NAME, which is what broke",
                    not any(n in body for n in by_name))
    return ok


def test_no_dead_public_names():
    group("Every public name in the policy modules has a reader")
    ok = True
    # The family's check 5, automated. A public name nothing reads is dead code, and
    # a policy CONSTANT nothing reads is worse: the prose beside it reads
    # like enforcement. A sibling repo shipped `RETRY_ON_BLOCKED` with a
    # paragraph of measured justification and no engine consulting it.
    #
    # Scoped to the two modules that hold this repo's decisions, because the
    # family core is shared and its unused corners are another repo's
    # problem. References are counted across the whole repository INCLUDING
    # the defining module, so a helper used only by its own neighbours
    # counts — what this catches is a name with no reader anywhere at all.
    scanned = []
    for path in sorted(pathlib.Path(REPO_ROOT).rglob("*.py")):
        parts = path.relative_to(REPO_ROOT).parts
        # Skip local tools and any nested checkout. Matching on RELATIVE
        # parts, not on the absolute path: the absolute one can itself sit
        # under a directory this would otherwise exclude, and then the
        # corpus comes back empty and every name reads as dead — which is
        # how this check first "found" 91 dead names in a healthy module.
        if path.name.startswith("_"):
            continue
        if any(part in {"worktrees", "build", "dist"} for part in parts):
            continue
        # A virtualenv here does not cause a false failure, it causes a false
        # PASS: vendored code joins the corpus and can keep a dead name alive
        # by coincidence. Recognised by `pyvenv.cfg` rather than by name, for
        # the reason given where that helper is defined.
        if _in_virtualenv(path):
            continue
        scanned.append(path.read_text(encoding="utf-8"))
    corpus = "\n".join(scanned)
    if len(corpus) < 10_000:
        return check("the dead-name corpus is not empty (it would make "
                     "every name look dead)", False)

    for module in ("product_parser", "page_flow"):
        source = open(os.path.join(REPO_ROOT, module + ".py"),
                      encoding="utf-8").read()
        tree = ast.parse(source)
        names = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                if not node.name.startswith("_"):
                    names.append(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id.isupper():
                        names.append(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id.isupper():
                    names.append(node.target.id)
        dead = []
        for name in names:
            # Two references minimum: the definition, and at least one read.
            hits = len(re.findall(r"\b" + re.escape(name) + r"\b", corpus))
            if hits < 2:
                dead.append(name)
        ok &= check(f"{module} has no unread public name "
                    f"{'' if not dead else sorted(dead)}", not dead)
    return ok


def test_no_undefined_names():
    group("Names that resolve, not just parse")
    # `compileall` proves a file PARSES, not that its names RESOLVE. A live
    # run of a sibling repo's engine died with NameError on a line reached
    # only while fetching, after an import had been removed — invisible to
    # import, --help, compileall and 400+ green assertions. Kept COARSE so it
    # under-reports rather than inventing problems.
    ok = True
    for name in sorted(os.listdir(REPO_ROOT)):
        if not name.endswith(".py") or name == "smoke_test.py":
            continue
        undefined = _undefined_names(os.path.join(REPO_ROOT, name))
        ok &= check(f"{name}: no undefined names "
                    f"{'' if not undefined else sorted(undefined)[:5]}", not undefined)
    return ok


def _undefined_names(path):
    source = open(path, encoding="utf-8").read()
    tree = ast.parse(source)
    bound = set(dir(__builtins__) if not isinstance(__builtins__, dict)
                else __builtins__.keys())
    bound |= set(dir(__import__("builtins")))
    # Module-level dunders are always bound and are not imports.
    bound |= {"__file__", "__name__", "__doc__", "__package__", "__spec__",
              "__loader__", "__builtins__", "__debug__"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                for arg in (args.posonlyargs + args.args + args.kwonlyargs):
                    bound.add(arg.arg)
                if args.vararg:
                    bound.add(args.vararg.arg)
                if args.kwarg:
                    bound.add(args.kwarg.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.comprehension,)):
            pass
        elif isinstance(node, ast.Global) or isinstance(node, ast.Nonlocal):
            bound.update(node.names)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
    used = {n.id for n in ast.walk(tree)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    return used - bound


def test_dockerfile_matches_its_entrypoint():
    group("The Dockerfile COPY list against the import graph")
    # All three repos in this family once shipped an image that died with
    # ModuleNotFoundError on every invocation, --help included, because one
    # module was missing from an explicit COPY list. This check needs no
    # Docker.
    ok = True
    path = os.path.join(REPO_ROOT, "Dockerfile")
    if not os.path.exists(path):
        return check("a Dockerfile exists", False)
    dockerfile = open(path, encoding="utf-8").read()

    # The base image is pinned BY DIGEST. `python:3.12-slim` is a moving
    # target, so the same Dockerfile built a month apart is a different
    # image: a release and its own rebuild are then not the same artefact,
    # and a regression arriving through the base reads as a regression in
    # this code. Raised by a third-party audit as part of a wider "pin
    # everything"; this is the half that was taken, and the CHANGELOG says
    # why lock files were not.
    froms = [l.strip() for l in dockerfile.splitlines()
             if l.strip().upper().startswith("FROM ")]
    ok &= check("the Dockerfile has exactly one FROM (found %d)" % len(froms),
                len(froms) == 1)
    for line in froms:
        ok &= check("...pinned by digest, not by a moving tag (%s)"
                    % line[:60],
                    bool(re.search(r"@sha256:[0-9a-f]{64}\b", line)))
        ok &= check("...with the tag kept beside it, so a reader can see "
                    "which release that digest is",
                    bool(re.search(r"FROM\s+\S+:[\w.\-]+@sha256:", line)))

    # Join backslash continuations first: the COPY list spans five lines, and
    # a line-by-line reader sees an empty list and passes vacuously.
    joined = re.sub(r"\\\s*\n\s*", " ", dockerfile)
    copied = set()
    for line in joined.splitlines():
        if line.strip().upper().startswith("COPY"):
            # [1:-1]: the first token is COPY and the LAST is the
            # destination. Including the destination made `./` look like
            # "copy everything" and the check passed vacuously.
            for token in line.split()[1:-1]:
                if token.endswith(".py"):
                    copied.add(os.path.basename(token))
                elif token in ("./", "."):
                    copied.update(n for n in os.listdir(REPO_ROOT)
                                  if n.endswith(".py"))

    # Walk the entrypoint's own import graph.
    entrypoints = [n for n in ENGINES if f"{n}.py" in dockerfile]
    if not entrypoints:
        entrypoints = ["playwright_scraper"]
    needed, queue = set(), list(entrypoints)
    local = {n[:-3] for n in os.listdir(REPO_ROOT) if n.endswith(".py")}
    while queue:
        module = queue.pop()
        if module in needed:
            continue
        needed.add(module)
        tree = ast.parse(open(os.path.join(REPO_ROOT, f"{module}.py"),
                              encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in local:
                queue.append(node.module)
            elif isinstance(node, ast.Import):
                queue += [a.name for a in node.names if a.name in local]
    missing = {f"{m}.py" for m in needed} - copied
    ok &= check(f"every module the entrypoint imports is COPYed "
                f"{'' if not missing else sorted(missing)}", not missing)

    group("The image carries no secrets and no test material")
    for unwanted in (".env", "smoke_test.py", "fixtures_generated.json",
                     "captures"):
        ok &= check(f"{unwanted} is not COPYed into the image",
                    unwanted not in copied and f"COPY {unwanted}" not in dockerfile)
    return ok


def test_no_file_describes_another_site():
    group("No shipped file still describes a different site")
    ok = True
    # A sibling repo's audit found "a shipped file still described another
    # site", and this repo inherited the same thing FOUR times over: a
    # CONTRIBUTING section about `data-testid="divSRPContentProducts"` and
    # sold counts, a list of invariants about auction lots and reserve
    # prices, a captcha module explaining an Akamai "Access Denied" page, and
    # an issue template about seller feedback scores. All four were copied in
    # with the family core and all four read as authoritative.
    #
    # Nothing here can tell a paragraph about a sibling site from a paragraph
    # about prediction markets in general. What it CAN do is notice the vocabulary of the
    # specific siblings this repo was copied from, which is where the real
    # leakage comes from.
    foreign = {
        "akamai": "a sibling's bot manager",
        "datadome": "a sibling's bot manager",
        "bot or not": "a sibling's challenge page",
        "reserve_price_set": "a sibling's auction column",
        "seller_score": "a sibling's seller column",
        "stay_dates": "a sibling's booking column",
        "fewo-direkt": "a sibling's storefront",
        "stayz.com.au": "a sibling's storefront",
        "vrbo": "a sibling repo",
        "medium.com": "the sibling repo this one was cloned from",
        "foodpanda": "the sibling repo the solver came from",
        "tokopedia": "a sibling repo",
        "catawiki": "a sibling repo",
        "craigslist": "a sibling repo",
        "mediamarkt": "a sibling repo",
        "farfetch": "a sibling repo",
        "divsrpcontentproducts": "a sibling's grid selector",
        "lodging-card-responsive": "a sibling's card selector",
        # VOCABULARY, not just names. A paragraph copied from a sibling keeps
        # its subject's words long after the site's name has been swapped
        # out, and those words are what makes it authoritative and wrong.
        # `scraper_api_client.py` logged "Parsed 70 stor(ies)" through a full
        # live run, and `diff_runs.py` tracked `claps` and `reading_time_min`
        # — columns that do not exist here — while every check stayed green.
        #
        # Every word below was COUNTED across this repo before being banned
        # (a marker that matches a page you know is good is worse than
        # no marker). Words that DO occur legitimately here — "answer",
        # "publication", "subtitle" — are deliberately absent from this list.
        "stor(ies)": "a sibling's row",
        "day archive": "a sibling's pagination",
        "archive day": "a sibling's pagination",
        "reading_time_min": "a sibling's column",
        "word_count": "a sibling's column",
        "claps": "a sibling's column",
        "upvotes": "a sibling's column",
        "reserve_price": "a sibling's column",
        "seller_score": "a sibling's column",
        "bid_kind": "a sibling's column",
        "parse_posts": "a sibling's parser entry point",
        "listing_kind": "a sibling's URL classifier",
    }
    # A CONTEXT allowlist, the same shape ci_checks.py uses for credentials,
    # because one of these words is legitimate in exactly one place. the family rule says
    # captcha DETECTION stays broad — which challenge a visitor meets depends
    # on the exit and on what the address has been doing — so
    # `BOT_CHALLENGE_MARKERS` names vendors this site has never served, on
    # purpose. That is a marker list, not a description of the site, and the
    # difference is the whole point of this check.
    allowed = {("product_parser.py", "datadome"),
               # The same reason, in the two files that NAME the marker set:
               # captcha_solver's docstring lists what was scanned for and
               # found absent, and the engines' captcha docstrings repeat it.
               ("captcha_solver.py", "datadome"),
               ("playwright_scraper.py", "datadome"),
               ("README.md", "datadome"),
               # diff_runs.py's own post-mortem NAMES the three columns it
               # used to track, and naming them is what makes the comment
               # worth reading. Allowed here and nowhere else, because the
               # regression it describes is caught by a sharper check a few
               # lines up — every name in TRACKED_FIELDS must be a real
               # column — rather than by this vocabulary sweep.
               ("diff_runs.py", "claps"),
               ("diff_runs.py", "reading_time_min"),
               ("diff_runs.py", "upvotes"),
               # The CHANGELOG entry that RECORDS the removal names what was
               # removed, which is the whole value of the entry. Scoped to
               # these four words: a site NAME in the CHANGELOG is still
               # banned, and so is any other sibling vocabulary.
               ("CHANGELOG.md", "stor(ies)"),
               ("CHANGELOG.md", "claps"),
               ("CHANGELOG.md", "day archive"),
               ("CHANGELOG.md", "parse_posts")}

    checked = 0
    for path in sorted(pathlib.Path(REPO_ROOT).rglob("*")):
        rel = path.relative_to(REPO_ROOT)
        if not path.is_file() or path.suffix not in (".py", ".md", ".yml",
                                                     ".yaml", ".toml",
                                                     ".example"):
            continue
        if any(part in {"worktrees", "build", "dist", ".git"}
               for part in rel.parts) or path.name.startswith("_"):
            continue
        if _in_virtualenv(path):
            continue
        # The suite names these words in order to ban them, so it cannot be
        # scanned for them without failing on its own check.
        if path.name == "smoke_test.py":
            continue
        checked += 1
        lowered = path.read_text(encoding="utf-8", errors="replace").lower()
        hits = sorted({word for word in foreign
                       if word in lowered
                       and (path.name, word) not in allowed})
        ok &= check(f"{rel} describes this site "
                    f"{'' if not hits else hits}", not hits)
    ok &= check(f"…and {checked} files were actually scanned", checked > 20)
    return ok


def test_wording():
    group("Wording enforced by a test")
    ok = True
    banned = {
        "cloud browser": "Scraping Browser API",
        "antidetect browser": "Scraping Browser API",
        "gate.2prx.com": "2captcha.com/proxy",
        "2prx.com": "2captcha.com/proxy",
        "--antidetect": "removed",
        "ANTIDETECT_LOCAL_API": "removed",
    }
    # THE WHOLE TREE, not just the top level. This scanned `os.listdir`
    # until the day the repo went public, so `.github/` — the workflows, the
    # issue templates and the repo-metadata file below — was never checked at
    # all. Widened after the banned phrase turned up on a surface no check
    # could see.
    shipped = [path for path in sorted(pathlib.Path(REPO_ROOT).rglob("*"))
               if path.is_file()
               and path.suffix in (".py", ".md", ".txt", ".toml", ".yml",
                                   ".yaml", ".example")
               and ".git" not in path.parts
               and not _in_virtualenv(path)
               and path.name != "fixtures_generated.json"]
    for path in shipped:
        name = str(path.relative_to(REPO_ROOT))
        if path.name == "smoke_test.py":
            continue  # this file names them in order to ban them
        text = path.read_text(encoding="utf-8", errors="replace").lower()
        for phrase, instead in banned.items():
            ok &= check(f"{name}: no {phrase!r} (write {instead!r})",
                        phrase.lower() not in text)

    group("What the repo publishes about ITSELF")
    # A description, topics and a homepage are the first thing anyone reads
    # and the one surface a file-scanning suite cannot reach. Keeping the
    # intended values in a FILE is what puts them back in reach — the checks
    # above have just scanned this one like any other.
    meta_path = os.path.join(REPO_ROOT, ".github", "repo-metadata.yml")
    ok &= check("the published metadata is kept in the repo",
                os.path.exists(meta_path))
    if os.path.exists(meta_path):
        meta = open(meta_path, encoding="utf-8").read()
        description = ""
        for line in meta.splitlines():
            if line.startswith("description: "):
                description = line[len("description: "):].strip()
        words = len(description.split())
        ok &= check(f"...with a description of 15-25 words (it has {words})",
                    15 <= words <= 25)
        ok &= check("...naming the engines a reader chooses between",
                    all(e in description for e in ("Playwright", "Selenium")))
        ok &= check("...and the product by its right name",
                    "Scraping Browser API" in description)
        topics = [l.strip()[2:] for l in meta.splitlines()
                  if l.strip().startswith("- ")]
        ok &= check(f"...and 10-15 topics (it has {len(topics)})",
                    10 <= len(topics) <= 15)
        ok &= check("...the first of which names the site",
                    topics and topics[0] == "polymarket")

    group("Removed flags stay removed — scoped to the ENGINES")
    # --country is banned on a scraper (it could disagree with the URL, and
    # here the storefront IS the hostname) and legitimate on
    # fingerprint_client.py, where it picks a fingerprint locale.
    for engine in ENGINES:
        src = open(os.path.join(REPO_ROOT, f"{engine}.py"), encoding="utf-8").read()
        ok &= check(f"{engine} has no --country flag",
                    'add_argument("--country"' not in src)
    return ok


def test_no_capture_leaks():
    group("Committed fixtures carry no credential-shaped material")
    ok = True
    text = open(_FIXTURE_PATH, encoding="utf-8").read()

    # PATTERNS, not the literals one capture happened to contain, so the next
    # capture is caught too.
    #
    # The list is SHORTER than a sibling repo's and that is the site rather
    # than a shortcut: a Polymarket page carries questions about public
    # events, not a person's prose, a display name or a review. What it does
    # carry is a great deal of on-chain material — a market's `conditionId`
    # is a 66-character hex string and its two CLOB token ids are 77-digit
    # integers — and those are PUBLIC, they identify a market rather than a
    # person, and they are the whole reason anyone reads an event page. A
    # blanket "no long hex run" rule would flag every one of them, so the
    # patterns below name the shapes that would actually be a leak.
    patterns = {
        "a session id": r'"sessionId"\s*:\s*"[^"]{8,}',
        "a CSRF token": r"anti-csrftoken",
        "an authorization header": r'"authorization"\s*:\s*"[^"]{8,}',
        "a JWT": r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.",
        "a reCAPTCHA site key": r"\b6L[A-Za-z0-9_-]{30,}",
        "an embedded credential": r"[a-z]+://[^\s\"/@]+:[^\s\"/@]+@",
        "a 2captcha key": r"\b[0-9a-f]{32}\b(?=[^\n]{0,40}(?:key|token|secret))",
    }
    for label, pattern in patterns.items():
        found = re.findall(pattern, text)
        ok &= check(f"no {label} in fixtures_generated.json "
                    f"{'' if not found else found[:2]}", not found)

    # What must SURVIVE the trim, because the checks are about it. A fixture
    # that lost the site's own root element would classify as `blocked`, and
    # every good-page assertion would then be testing the wrong thing.
    for name in GOOD_PAGES:
        ok &= check(f"{name} still looks like a page this site served",
                    served_by_polymarket(fixture(name)))
    ok &= check("the on-chain ids an event page exists for survived",
                all(len(r.clob_token_ids or []) == 2
                    for r in rows_of("event_multi")))
    ok &= check("...and the payload the rows come from is still in there",
                '"outcomePrices"' in product_parser.flight_payload(
                    fixture("listing")))
    ok &= check("the marker matcher still works on a page that has one",
                detect_bot_challenge(
                    "<html>challenges.cloudflare.com/turnstile</html>")
                == "cloudflare")
    return ok


def test_ci_checks_is_wired_up():
    group("One credential check, invoked from CI and from here")
    ok = True
    script = os.path.join(REPO_ROOT, ".github", "ci_checks.py")
    ok &= check("ci_checks.py exists", os.path.exists(script))
    workflow = os.path.join(REPO_ROOT, ".github", "workflows", "tests.yml")
    if os.path.exists(workflow):
        text = open(workflow, encoding="utf-8").read()
        # A check nothing runs is not a check; two sources of truth that
        # disagree is worse.
        ok &= check("tests.yml CALLS ci_checks.py rather than reimplementing it",
                    "ci_checks.py" in text)
    if os.path.exists(script):
        # And it must pass on THIS repo. A check that fails on its own
        # repository is a check nobody can read.
        import subprocess
        result = subprocess.run([sys.executable, script, "--all"],
                                cwd=REPO_ROOT, capture_output=True, text=True)
        ok &= check(f"ci_checks.py passes on this repo "
                    f"{'' if result.returncode == 0 else result.stdout[-300:]}",
                    result.returncode == 0)
    return ok


def test_sample_output():
    group("sample_output is cut from a real run")
    ok = True
    for name, loader in (("sample_output.json", json.load),):
        path = os.path.join(REPO_ROOT, name)
        if not os.path.exists(path):
            ok &= check(f"{name} exists", False)
            continue
        rows = loader(open(path, encoding="utf-8"))
        ok &= check(f"{name} is a non-empty list", isinstance(rows, list) and rows)
        columns = [f.name for f in fields(Product)]
        ok &= check(f"{name} columns match Product exactly",
                    all(list(r) == columns for r in rows))
        # Fabrication markers — a sample nobody ran reads exactly like one
        # somebody did.
        text = json.dumps(rows)
        for marker in ("example.com", "lorem", "PLACEHOLDER", "TODO", "foo bar"):
            ok &= check(f"{name}: no {marker!r}", marker.lower() not in text.lower())
        ok &= check(f"{name}: every row names the host that served it",
                    all(is_supported_host("https://%s/" % r["source"])
                        for r in rows))
        ok &= check(f"{name}: every sku is a market slug",
                    all(re.fullmatch(r"[a-z0-9][a-z0-9-]{4,}", r["sku"] or "")
                        for r in rows))
        # The sample is cut from a --mode events run ON PURPOSE, so a reader
        # can see the difference the modes make without running anything: the
        # deep rows carry a condition id and both CLOB token ids, the shallow
        # ones carry the event's volume instead of the market's.
        ok &= check(f"{name}: it shows both depths",
                    any(r.get("condition_id") for r in rows)
                    and any(not r.get("condition_id") for r in rows))
        ok &= check(f"{name}: every row carries a price and a currency",
                    all(r.get("price") is not None and r.get("currency")
                        for r in rows))
        ok &= check(f"{name}: page+position unique",
                    len({(r["page"], r["position"]) for r in rows}) == len(rows))
    csv_path = os.path.join(REPO_ROOT, "sample_output.csv")
    if os.path.exists(csv_path):
        header = next(csv_module.reader(open(csv_path, encoding="utf-8")))
        ok &= check("sample_output.csv header matches Product",
                    header == [f.name for f in fields(Product)])
    else:
        ok &= check("sample_output.csv exists", False)
    return ok


def test_required_files_are_committed():
    group("Everything the suite needs is tracked by git")
    # A blanket `*.json` / `*.csv` in .gitignore — which this repo wants,
    # because a scraper's own output is large and stale — silently swallowed
    # `fixtures_generated.json`. The suite was green on the machine that
    # wrote it and every CI job died with FileNotFoundError at import. A
    # check that a file EXISTS cannot see that; only asking git can.
    ok = True
    import subprocess
    required = ("fixtures_generated.json", "sample_output.json",
                "sample_output.csv", ".env.example", "README.md",
                "CHANGELOG.md", "Dockerfile", "requirements.txt",
                ".github/ci_checks.py", ".github/workflows/tests.yml",
                ".github/workflows/canary.yml", "tests/test_smoke.py")
    result = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT,
                            capture_output=True, text=True)
    if result.returncode != 0:
        print("  SKIP  not a git checkout — cannot verify what is committed")
        return ok
    tracked = set(result.stdout.split())
    for name in required:
        ok &= check(f"{name} is committed, not just present on disk",
                    name in tracked)
    # And the other direction: nothing a scraper produced should be.
    leaked = [f for f in tracked
              if re.search(r"_debug\.(html|png)$|\.meta\.json$|^captures/|^\.env$",
                           f)]
    ok &= check(f"no run output or capture is committed "
                f"{'' if not leaked else leaked[:3]}", not leaked)
    return ok


def test_readme_claims():
    group("README numbers exist, are dated, and match the artefacts")
    ok = True
    path = os.path.join(REPO_ROOT, "README.md")
    if not os.path.exists(path):
        return check("README.md exists", False)
    readme = open(path, encoding="utf-8").read()

    ok &= check("the README names all three modes",
                all(("--mode " + m) in readme
                    for m in ("markets", "events", "event")))
    ok &= check("it says a listing is ONE page",
                "twenty events" in readme.lower()
                or "20 events" in readme)
    ok &= check("...and that the page parameter is IGNORED rather than failing",
                "?page=2" in readme and "ignored" in readme.lower())
    ok &= check("...and names the site's own total beside it",
                "21,511" in readme or "21,550" in readme)
    ok &= check("it says concurrency is refused outside --mode events",
                "--concurrency" in readme)
    ok &= check("it states plainly that no key is needed for this site",
                "no account" in readme.lower() or "without an account" in readme.lower())
    ok &= check("measurements carry a date", "2026-09-16" in readme)

    # THE SENTENCE THIS FAMILY GOT WRONG ONCE: what may be said about a
    # captcha is what THIS REPO implements, never what a solver can do.
    ok &= check("it names the task types this repo implements",
                "TurnstileTaskProxyless" in readme)
    ok &= check("...and says no challenge was met, rather than that none can be",
                "no challenge" in readme.lower())

    group("The README's numbers match the artefacts on disk")
    # Re-derived from the committed fixtures rather than retyped, so a claim
    # that goes stale fails here rather than in a reader's terminal.
    listing = rows_of("listing")
    deep = rows_of("event_multi")
    ok &= check("no listing row carries a condition id, as stated",
                all(r.condition_id is None for r in listing))
    ok &= check("every event-page row carries one, as stated",
                all(r.condition_id for r in deep))
    ok &= check("...and both CLOB token ids with it",
                all(len(r.clob_token_ids or []) == 2 for r in deep))
    ok &= check("the README says which columns that difference affects",
                all(c in readme for c in ("condition_id", "clob_token_ids",
                                          "spread", "volume_scope")))
    ok &= check("every row of every fixture carries a price, as stated",
                all(r.price is not None
                    for name in GOOD_PAGES for r in rows_of(name)))

    # Every column the README lists must exist, and every column that exists
    # must be listed — in both directions, because a column missing from the
    # list is a column nobody knows they have.
    ok &= check("the README has a Columns section", "### Columns" in readme)
    if "### Columns" in readme:
        listed = set(re.findall(r"`([a-z_0-9]+)`",
                                readme.split("### Columns")[1].split("\n## ")[0]))
        actual = {f.name for f in fields(Market)}
        missing = actual - listed
        extra = {name for name in listed - actual if "_" in name}
        ok &= check(f"every column that exists is listed (missing: "
                    f"{sorted(missing)[:4]})", not missing)
        ok &= check(f"...and nothing is listed that does not exist "
                    f"(extra: {sorted(extra)[:4]})", not extra)

    group("What the paid products are said to buy")
    # None of them is needed to READ this site, and saying so is the
    # positioning the family rule asks for: state plainly when the paid path is
    # unnecessary, then list what it actually buys.
    ok &= check("the README names the four 2Captcha products",
                all(term in readme for term in
                    ("Scraping Browser API", "fingerprint", "proxy", "2captcha")))
    ok &= check("...and says what they buy, rather than implying access",
                "volume" in readme.lower())
    return ok


# A FLOOR on how many checks must run, and deliberately not a number this
# repo states anywhere else. The exact count goes stale the next time anyone
# adds a check, and a stale count in a README is worse than no count —
# so the README says nothing about it and this constant exists only to catch
# checks DISAPPEARING. It came in from a sibling repo at 650 against 648 here,
# which is the same rot in miniature: an inherited number is not a measured
# one. Raise it when it is comfortably passed.
CLAIMED_CHECK_FLOOR = 600


def test_x_debug_header_is_redacted():
    """SECURITY.md names the Scraper API's x-debug header as a place
    credentials reach a log unmasked. It was then logged verbatim.

    The fixtures are assembled from pieces rather than written out whole,
    because this file is scanned by the credential check like every other
    and a fixture that LOOKS like a live key fails it. They are the SHAPES a
    credential takes, not the literals this repo happens to contain today.
    """
    try:
        import scraper_api_client as sac
    except ImportError:
        return False

    pw = "SeCr" + "EtPw"
    key = "abcdef01" * 4
    raw = ("cdpurl=ws://acct-zone-scraping_browser-pid-7:" + pw
           + "@cb.2captcha.com:9222 cost=0.00145 key=" + key + " status=200")
    out = sac._redact_debug_header(raw)
    ok = True
    ok &= check("x-debug: the credential and the key are gone",
                      pw not in out and key not in out)
    ok &= check("x-debug: the cost, host and status survive",
                      "cost=0.00145" in out and "cb.2captcha.com:9222" in out
                      and "status=200" in out)

    s1, s2 = "secret" + "one", "secret" + "two"
    two = sac._redact_debug_header(
        "a=http://u1:" + s1 + "@h1:1 b=http://u2:" + s2 + "@h2:2")
    ok &= check("x-debug: both credentials are masked, not just the first",
                      s1 not in two and s2 not in two)

    src = inspect.getsource(sac)
    ok &= check("x-debug: the log line calls the redactor",
                      'logger.info("x-debug: %s", _redact_debug_header(debug))' in src)
    return ok

def test_scraper_api_payload_and_status():
    """Measured 2026-09-23 against the live Scraper API: `waitFor` sent as
    a JSON-encoded string is answered HTTP 422 and still billed, and the
    response's `status` is the API's own "success" while the target's code
    is `http_code`. Drive the real fetch_html with requests.post stubbed:
    no network, no key spent."""
    try:
        import scraper_api_client as sac
    except ImportError:
        return False

    captured = {}

    class _Resp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"status": "success", "http_code": 403,
                    "headers": {}, "body": "<html></html>"}

    def fake_post(url, **kw):
        captured.update(kw.get("json") or {})
        return _Resp()

    real_post, real_argv = sac.requests.post, sys.argv
    sac.requests.post = fake_post
    sys.argv = ["scraper_api_client.py", "--key", "k" * 8,
                "--url", 'https://polymarket.com/predictions/crypto',
                "--wait-text", 'Crypto']
    try:
        _html, status = sac.fetch_html(sac.parse_args())
    finally:
        sac.requests.post, sys.argv = real_post, real_argv

    ok = True
    ok &= check("scraper API: waitFor is sent as an object, not a JSON string",
                captured.get("waitFor") == {"text": 'Crypto'})
    ok &= check("scraper API: the target status comes from http_code (403), "
                "not the API's own 'success'", status == 403)
    return ok



def _retries_validation_problems():
    """Every shipped --retries flag must go through page_flow.attempts.

    With `--retries 0` the load loop never runs, nothing is fetched, and the
    engine reports the browser's blank page as a result. This
    reads the SOURCE of every entry point rather than a hand-kept list, so a
    new engine that declares the flag with a plain int is caught the day it is
    added, and it also CALLS the validator rather than trusting its name.

    scraper_api_client.py is out of scope on purpose: it counts EXTRA attempts
    (`retries + 1`), so 0 is legal there and means one try.
    """
    import argparse as _ap
    import ast as _ast
    import importlib as _il
    import pathlib as _pl

    root = _pl.Path(__file__).resolve().parent
    pf = _il.import_module("page_flow")
    problems, seen = [], 0
    for path in sorted(root.glob("*.py")):
        if path.name in ("smoke_test.py", "scraper_api_client.py"):
            continue
        tree = _ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in _ast.walk(tree):
            if not (isinstance(node, _ast.Call)
                    and getattr(node.func, "attr", "") == "add_argument"
                    and node.args and isinstance(node.args[0], _ast.Constant)
                    and node.args[0].value == "--retries"):
                continue
            seen += 1
            kind = next((_ast.unparse(k.value) for k in node.keywords if k.arg == "type"), None)
            want = "attempts" if path.name == "page_flow.py" else "page_flow.attempts"
            if kind != want:
                problems.append("%s:%d declares --retries with type=%s, expected %s"
                                % (path.name, node.lineno, kind, want))
    if not seen:
        problems.append("found no --retries flag in any entry point, so this check "
                        "would pass for the wrong reason")
    for bad in (0, -1, "x"):
        try:
            pf.attempts(bad)
        except _ap.ArgumentTypeError:
            continue
        problems.append("page_flow.attempts accepted %r" % (bad,))
    if pf.attempts(1) != 1 or pf.attempts("3") != 3:
        problems.append("page_flow.attempts rejects a valid count")
    return problems


def test_retries_is_validated_in_every_entry_point():
    group("--retries 0 must be a usage error, not a silent no-op")
    problems = _retries_validation_problems()
    for line in problems:
        print("      " + line)
    return check("--retries is validated in every entry point, so 0 is a usage error", not problems)


# ---------------------------------------------------------------------------
# Audit of 2026-10-14: budget, dead browser, parser failure, CSV formulas
# ---------------------------------------------------------------------------
def _stub_engine_for_a_challenge(eng, calls):
    """Point an engine's helpers at a page that stays a challenge, with the
    solver replaced by a counter. Returns a restore() callable."""
    import types
    saved = {}

    def put(name, value):
        if hasattr(eng, name):
            saved[name] = getattr(eng, name)
            setattr(eng, name, value)

    challenge = types.SimpleNamespace(
        kind="reCAPTCHA v2", source="html", sitekey="k", action=None,
        is_turnstile=False, solved_user_agent=None)
    put("solve_recaptcha", lambda *a, **k: calls.append(1) or "tok")
    put("reconcile_detections", lambda *a, **k: challenge)
    put("detect_recaptcha_v3", lambda *a, **k: None)
    put("detect_recaptcha_in_page", lambda *a, **k: None)
    put("_classify", lambda *a, **k: "challenge")
    put("_content", lambda *a, **k: "<html>challenge</html>")
    put("_content_when_settled", lambda *a, **k: "<html>challenge</html>")
    put("_count", lambda *a, **k: 0)
    put("_sleep", lambda *a, **k: None)
    put("_current_url", lambda *a, **k: "https://polymarket.com/predictions")

    def restore():
        for name, value in saved.items():
            setattr(eng, name, value)
    return restore


class _StubArgs:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def __getattr__(self, name):
        return None


def _stub_args(out):
    return _StubArgs(retries=1, retry_delay=0, pages=1, mode="markets",
                     proxy_block_retries=3, cdp_endpoint=None, headless=True,
                     out=out, dump_html=None, solve_captcha="when-blocked",
                     twocaptcha_key="stub-never-sent", captcha_api="v2",
                     min_score=0.3, chromium_path=None)


def test_a_closed_browser_keeps_the_rows(skips):
    group("A browser that closes mid-run keeps the rows gathered before it")
    ok = True
    try:
        import playwright_scraper as eng
    except ImportError as e:
        skips.append(f"playwright_scraper ({e})")
        return ok
    import types

    # What Playwright raises once the browser is gone, by class name and text
    # (measured 2026-11-27 by killing a local Chromium mid-run: it came out
    # of the challenge check's wait on the page after the kill). It used to
    # escape the run: exit 1, every row already read thrown away.
    TargetClosedError = type("TargetClosedError", (eng.PWError,), {})
    listing = fixture("listing")

    class _Page:
        url = URLS["listing"]

        def __init__(self):
            self.navigations = 0

        def goto(self, url, **kw):
            self.navigations += 1
            self.url = url
            return types.SimpleNamespace(status=200)

        def on(self, *a, **kw):
            pass

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, *a, **kw):
            return 0

        def query_selector_all(self, *a, **kw):
            return []

        def screenshot(self, **kw):
            pass

    class _Session:
        remote = False
        pool = None
        browser_failure = None

        def __init__(self, *a, **kw):
            self.page = _Page()

        def open(self):
            return self

        def relaunch(self):
            pass

        def close(self):
            pass

    class _NoPlaywright:
        def __enter__(self):
            return None

        def __exit__(self, *exc):
            return False

    def run(dies_on_navigation, tmp):
        def captcha_check(page, args, budget):
            if page.navigations >= dies_on_navigation:
                raise TargetClosedError("Page.wait_for_timeout: Target page, "
                                        "context or browser has been closed")
            return False

        saved = {k: getattr(eng, k) for k in (
            "_BrowserSession", "sync_playwright", "handle_captcha_if_present",
            "_content_when_settled")}
        real_sleep = eng.time.sleep
        try:
            eng._BrowserSession = _Session
            eng.sync_playwright = _NoPlaywright
            eng.handle_captcha_if_present = captcha_check
            eng._content_when_settled = lambda page, *a, **k: listing
            eng.time.sleep = lambda s: None
            argv = sys.argv
            sys.argv = ["playwright_scraper.py", "--url", URLS["listing"],
                        "--mode", "events", "--pages", "3", "--delay", "0",
                        "--retries", "2", "--retry-delay", "0",
                        "--format", "json", "--out", os.path.join(tmp, "o")]
            try:
                args = eng.parse_args()
            finally:
                sys.argv = argv
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    return eng.scrape(args)
                except Exception as e:  # noqa: BLE001 — what main did
                    return "uncaught %s" % type(e).__name__
        finally:
            eng.time.sleep = real_sleep
            for k, v in saved.items():
                setattr(eng, k, v)

    with tempfile.TemporaryDirectory() as tmp:
        rc = run(1, tmp)
        ok &= check(f"closed on page 1: exit 5, not a crash or a block (got "
                    f"{rc!r})", rc == EXIT_FETCH_FAILED)
        ok &= check("closed on page 1: nothing written",
                    not os.path.exists(os.path.join(tmp, "o.json")))

    with tempfile.TemporaryDirectory() as tmp:
        rc = run(2, tmp)
        ok &= check(f"closed on page 2: exit 6, the run is partial (got "
                    f"{rc!r})", rc == 6)
        rows = []
        if os.path.exists(os.path.join(tmp, "o.json")):
            rows = json.load(open(os.path.join(tmp, "o.json"),
                                  encoding="utf-8"))
        ok &= check(f"closed on page 2: page 1's rows are written "
                    f"({len(rows)} row(s))",
                    bool(rows) and all(r.get("page") == 1 for r in rows))
        meta = {}
        if os.path.exists(os.path.join(tmp, "o.meta.json")):
            meta = json.load(open(os.path.join(tmp, "o.meta.json"),
                                  encoding="utf-8"))
        ok &= check("closed on page 2: the sidecar says partial, names page "
                    "2 and the browser", meta.get("status") == "partial"
                    and meta.get("pages_failed") == [2]
                    and meta.get("stop_reason") == "browser_failed")

    gone = getattr(eng, "_browser_gone", None)
    ok &= check("playwright_scraper classifies a closed browser",
                gone is not None)
    if gone is not None:
        from playwright._impl._errors import TargetClosedError as Real
        ok &= check("the real TargetClosedError reads as a closed browser",
                    gone(Real()))
        for text in ("Page.content: Unable to retrieve content because the "
                     "page is navigating and changing the content.",
                     "Execution context was destroyed, most likely because "
                     "of a navigation.",
                     "Page.goto: net::ERR_CONNECTION_CLOSED"):
            ok &= check(f"a busy page is not a closed browser: {text[:40]!r}",
                        not gone(eng.PWError(text)))
    return ok


def test_one_solve_allowance_per_page(skips):
    group("One paid solve per page, across both call sites and every retry")
    ok = True
    from unittest import mock

    # As TEXT first, so it runs with no engine library installed: the
    # function that calls the solver claims from the budget BEFORE it, and
    # every call into the captcha handler passes one.
    for engine in ENGINES:
        tree = ast.parse(_engine_source(engine))
        claim_before_buy = False
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            buys = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                    and getattr(n.func, "id", "") == "solve_recaptcha"]
            if not buys:
                continue
            claims = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                      and getattr(n.func, "attr", "") == "spend"]
            claim_before_buy = bool(claims) and min(claims) < min(buys)
        ok &= check(f"{engine}: the solver is called only after "
                    f"budget.spend()", claim_before_buy)
        handler_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                         and getattr(n.func, "id", "")
                         == "handle_captcha_if_present"]
        ok &= check(f"{engine}: both captcha call sites pass the page's "
                    f"budget", len(handler_calls) >= 2 and all(
                        len(c.args) == 3 for c in handler_calls))

    # And as BEHAVIOUR, driving the real _fetch_one_page with the solver
    # stubbed and a page that never stops being a challenge. Before the fix
    # each engine bought 5 solves here against a limit of 1.
    for engine in ENGINES:
        try:
            eng = __import__(engine)
        except ImportError as e:
            skips.append(f"{engine} ({e})")
            continue
        for with_pool in (False, True):
            calls = []
            restore = _stub_engine_for_a_challenge(eng, calls)
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    session = mock.MagicMock()
                    session.page.url = "https://polymarket.com/predictions"
                    session.bridge.broken = None
                    session.browser_failure = None
                    pool = None
                    if with_pool:
                        pool = mock.MagicMock()
                        pool.__len__.return_value = 2
                        pool.current = "http://exit:1"
                    eng._fetch_one_page(session, _stub_args(
                        os.path.join(tmp, "o")), pool, 1,
                        "https://polymarket.com/predictions")
            finally:
                restore()
            ok &= check(f"{engine} ({'pool' if with_pool else 'no pool'}): "
                        f"{len(calls)} solve(s) bought for one page, limit "
                        f"{page_flow.SOLVES_PER_PAGE}",
                        len(calls) == page_flow.SOLVES_PER_PAGE)
    return ok


def test_a_dead_browser_is_not_a_block(skips):
    group("A crashed page or closed connection is a fetch failure, not a block")
    ok = True
    import types
    from unittest import mock

    def outcome(**kw):
        base = dict(load_failed=False, browser_failure=None, blocked_by=None,
                    state="content")
        base.update(kw)
        return types.SimpleNamespace(**base)

    ok &= check("a dead browser stops as browser_failed",
                page_flow.failure_stop_reason(outcome(
                    load_failed=True, browser_failure="the page crashed"))
                == "browser_failed")
    ok &= check("a navigation that never completed stays page_load_timeout",
                page_flow.failure_stop_reason(outcome(load_failed=True))
                == "page_load_timeout")
    ok &= check("a served page that parsed nothing is parser_found_nothing",
                page_flow.failure_stop_reason(outcome(
                    state=page_flow.PARSER_FOUND_NOTHING))
                == page_flow.PARSER_FOUND_NOTHING)
    ok &= check("a refusal is still blocked_<vendor>",
                page_flow.failure_stop_reason(outcome(
                    blocked_by="not-served", state="blocked"))
                == "blocked_not-served")
    with tempfile.TemporaryDirectory() as tmp:
        for reason in ("browser_failed", page_flow.PARSER_FOUND_NOTHING):
            rc = finish_run([], os.path.join(tmp, "o"), "json", False,
                            blocked=False, stop_reason=reason,
                            pages_requested=1, pages_completed=0,
                            start_url="u", final_url="u")
            ok &= check(f"0 rows with {reason} exits 5, not 3 or 4",
                        rc == EXIT_FETCH_FAILED)

    # Each engine's real _fetch_one_page, with the browser reported dead
    # after the navigation: it must come back load_failed with the reason,
    # and never classify what is left as a block.
    for engine in ENGINES:
        try:
            eng = __import__(engine)
        except ImportError as e:
            skips.append(f"{engine} ({e})")
            continue
        calls = []
        restore = _stub_engine_for_a_challenge(eng, calls)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                session = mock.MagicMock()
                session.remote = False
                session.page.url = "https://polymarket.com/predictions"
                session.bridge.broken = "the page crashed (stub)"
                session.browser_failure = "the page crashed (stub)"
                got = eng._fetch_one_page(session, _stub_args(
                    os.path.join(tmp, "o")), None, 1,
                    "https://polymarket.com/predictions")
        finally:
            restore()
        ok &= check(f"{engine}: a dead browser is load_failed, not blocked",
                    got.load_failed and got.blocked_by is None)
        ok &= check(f"{engine}: ...with the reason recorded",
                    bool(got.browser_failure))
        ok &= check(f"{engine}: ...and stops as browser_failed",
                    page_flow.failure_stop_reason(got) == "browser_failed")
        ok &= check(f"{engine}: ...after relaunching, not waiting it out",
                    session.relaunch.call_count
                    == page_flow.BLOCK_RETRIES_WITHOUT_POOL)

    # The pyppeteer bridge itself: a call in flight when the page crashes
    # must end at once, not after DEFAULT_OP_TIMEOUT (120 s), which is how a
    # CI run spent six minutes on one page.
    try:
        import puppeteer_scraper as pyp
    except ImportError as e:
        skips.append(f"puppeteer_scraper ({e})")
        return ok
    import asyncio
    import threading
    import time as _time
    bridge = pyp._AsyncBridge()
    try:
        threading.Timer(0.3, lambda: setattr(
            bridge, "broken", "the page crashed (stub)")).start()
        started = _time.monotonic()
        raised = None
        try:
            bridge.run(asyncio.sleep(30), timeout=60)
        except pyp.BrowserGone as e:
            raised = e
        took = _time.monotonic() - started
        ok &= check("a call in flight ends with BrowserGone when the page "
                    "crashes", raised is not None)
        ok &= check(f"...within a second, not its timeout ({took:.1f}s)",
                    took < 5)
        raised = None
        coro = asyncio.sleep(0)
        try:
            bridge.run(coro)
        except pyp.BrowserGone as e:
            raised = e
        ok &= check("a later call fails at once while the browser is dead",
                    raised is not None)
        ok &= check("...but teardown still runs",
                    bridge.run(asyncio.sleep(0, result="closed"),
                               even_if_broken=True) == "closed")

        async def _raises_timeout():
            raise TimeoutError("from the coroutine")
        bridge.broken = None
        started = _time.monotonic()
        try:
            bridge.run(_raises_timeout(), timeout=10)
        except TimeoutError:
            pass
        ok &= check("a TimeoutError the coroutine raised is re-raised, not "
                    "polled until the deadline",
                    _time.monotonic() - started < 5)

        # A call that misses its bound marks the browser failed, so the
        # calls after it do not each wait out the same bound again.
        bridge.broken = None
        try:
            bridge.run(asyncio.sleep(5), timeout=0.5)
        except TimeoutError:
            pass
        ok &= check("a call that misses its bound marks the browser failed",
                    bool(bridge.broken))
        ok &= check("...and the default bound is far below the old 120 s",
                    pyp.DEFAULT_OP_TIMEOUT <= 60
                    and pyp.NAV_OP_TIMEOUT > 60)
        bridge.broken = None

        # A renderer that is pegged rather than crashed: content() does not
        # come back. It must mark the browser failed after CONTENT_TIMEOUT,
        # not leave each later call to wait out its own 120 s.
        def _hung(*a, **k):
            raise TimeoutError("stub: content() never returned")
        session = types.SimpleNamespace(
            bridge=types.SimpleNamespace(broken=None, run=_hung),
            page=mock.MagicMock())
        ok &= check("a document read that times out returns None",
                    pyp._content(session) is None)
        ok &= check("...and marks the browser failed, so the fetch "
                    "relaunches", bool(session.bridge.broken))
        ok &= check("...within a bound far below the 120 s default",
                    pyp.CONTENT_TIMEOUT <= 60)
    finally:
        bridge.close()
    return ok


def test_pyppeteer_runs_on_the_browser_it_is_given(skips):
    group("pyppeteer: --chromium-path picks the browser, and the canary uses it")
    ok = True
    # The bundled Chromium 117 crashed its renderer on most event pages on
    # GitHub's runners, so a canary that ran it was testing that build, not
    # this engine. The canary passes --chromium-path; checked on the
    # command itself (up to the last continued line), not anywhere in the
    # file, so a flag left in a comment or an echo does not satisfy it.
    path = os.path.join(REPO_ROOT, ".github", "workflows", "canary.yml")
    if os.path.exists(path):
        canary = open(path, encoding="utf-8").read()
        commands = re.findall(
            r"bin/python\s+puppeteer_scraper\.py(?:[^\n]*\\\n)*[^\n]*",
            canary)
        ok &= check("the canary runs puppeteer_scraper.py", bool(commands))
        ok &= check("...and every such run passes --chromium-path",
                    bool(commands)
                    and all("--chromium-path" in c for c in commands))
    elif os.path.exists(os.path.join(REPO_ROOT, ".github")):
        ok &= check("the canary workflow exists", False)

    try:
        import puppeteer_scraper as pyp
    except ImportError as e:
        skips.append(f"puppeteer_scraper ({e})")
        return ok

    class _Stop(Exception):
        pass

    seen = []

    async def _fake_launch(**kwargs):
        seen.append(kwargs)
        raise _Stop()

    saved = pyp.launch
    pyp.launch = _fake_launch
    bridge = pyp._AsyncBridge()
    try:
        for given in (None, "/opt/stub/chromium"):
            args = _stub_args("unused")
            args.chromium_path = given
            seen.clear()
            try:
                pyp._Session(bridge, args, None).open()
            except _Stop:
                pass
            got = seen[0].get("executablePath") if seen else "<not launched>"
            if given is None:
                ok &= check("without the flag, pyppeteer's own Chromium is "
                            "launched (no executablePath)",
                            bool(seen) and "executablePath" not in seen[0])
            else:
                ok &= check("with the flag, that path is launched (%r)" % got,
                            got == given)
    finally:
        pyp.launch = saved
        bridge.close()
    return ok


def test_parser_failure_is_reported_by_every_engine():
    group("A served page that parses to nothing is a parser failure")
    ok = True
    for engine in ENGINES:
        source = _engine_source(engine)
        ok &= check(f"{engine} detects it",
                    "parsed_nothing_from_a_served_page(" in source)
        ok &= check(f"{engine} records it on the outcome",
                    "outcome.state = page_flow.PARSER_FOUND_NOTHING" in source)
        ok &= check(f"{engine} turns it into page 1's stop reason",
                    "stop_reason = page_flow.PARSER_FOUND_NOTHING" in source)
    return ok


def test_csv_formula_cells_are_neutralised():
    group("CSV cells that a spreadsheet would execute")
    ok = True
    rows = [Market(title="=HYPERLINK(\"http://x\")", sku="+1", url="@cmd",
                   tags=["-a", "b"], price=-0.5),
            Market(title="Will it rain?", sku="m2", url="https://p/x",
                   tags=["b", "-c"], price=0.25)]
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "o")
        rc = finish_run(rows, prefix, "both", False, blocked=False,
                        stop_reason="completed", pages_requested=1,
                        pages_completed=1, start_url="u", final_url="u",
                        extra={"total_events": 7})
        table = list(csv_module.DictReader(open(prefix + ".csv",
                                                encoding="utf-8")))
        data = json.load(open(prefix + ".json", encoding="utf-8"))
        meta = json.load(open(prefix + ".meta.json", encoding="utf-8"))
        ok &= check("the run still exits 0", rc == 0)
        ok &= check("a formula title gets a leading apostrophe in CSV",
                    table[0]["title"].startswith("'="))
        ok &= check("...as do + and @ cells",
                    table[0]["sku"] == "'+1" and table[0]["url"] == "'@cmd")
        ok &= check("a list is escaped AFTER it is joined",
                    table[0]["tags"].startswith("'-a"))
        ok &= check("...and a list whose first item is safe is left alone",
                    table[1]["tags"] == "b | -c")
        ok &= check("a negative NUMBER is not turned into text",
                    table[0]["price"] == "-0.5")
        ok &= check("JSON keeps the site's bytes",
                    data[0]["title"].startswith("=") and data[0]["sku"] == "+1")
        ok &= check("the sidecar says how many cells were escaped",
                    meta.get("csv_cells_escaped") == 4)
        ok &= check("...beside the caller's own extra",
                    meta.get("total_events") == 7)
        finish_run(rows, prefix, "both", False, blocked=False,
                   stop_reason="completed", pages_requested=1,
                   pages_completed=1, start_url="u", final_url="u",
                   extra={"csv_cells_escaped": "caller"})
        meta = json.load(open(prefix + ".meta.json", encoding="utf-8"))
        ok &= check("...merged UNDER it, so the caller's value wins a "
                    "collision", meta.get("csv_cells_escaped") == "caller")
    return ok


def test_no_private_citations():
    group("Public files cite no private documents")
    ok = True
    # Assembled from pieces so this file does not match itself.
    banned = [re.compile(re.escape("CLAUDE" + ".md")),
              re.compile(re.escape("claude" + "_2scraper")),
              re.compile(re.escape("2scraper" + "_repo_rules")),
              re.compile("(?:play" + "book|tem" + "plate) " + "§"),
              re.compile("§" + r"\s*\d")]
    import subprocess
    try:
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=REPO_ROOT, capture_output=True,
            text=True, check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        # Inside the Docker image there is no git; scan the tree instead.
        tracked = [str(p.relative_to(REPO_ROOT))
                   for p in pathlib.Path(REPO_ROOT).rglob("*")
                   if p.is_file() and ".git" not in p.parts
                   and "__pycache__" not in p.parts
                   and not _in_virtualenv(str(p))]
    hits = []
    for name in tracked:
        if name.endswith((".png", ".jpg", ".gz", ".zip")):
            continue
        try:
            text = open(os.path.join(REPO_ROOT, name), encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        for pattern in banned:
            m = pattern.search(text)
            if m:
                hits.append(f"{name}: {m.group(0)!r}")
                break
    ok &= check("no tracked file cites a private document or a section "
                "number (%s)" % (hits[:5] or "none"), not hits)
    ok &= check("...and the scan read files", len(tracked) > 20)
    return ok


def test_the_credential_scan_is_not_blinded_by_its_parent_directory():
    group("The credential scan reads the tree wherever the clone lives")
    ok = True
    script = os.path.join(REPO_ROOT, ".github", "ci_checks.py")
    if not os.path.exists(os.path.join(REPO_ROOT, ".github")):
        # The Docker image carries no CI material at all; there is nothing
        # to run. Keyed on the whole directory, never on the file, so a
        # deleted script cannot make this pass.
        return ok
    import shutil
    import subprocess
    plant = "a" * 16 + "b" * 16  # key-shaped, assembled so this file is clean
    for parent in ("venv", ".venv", "build"):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, parent, "clone")
            os.makedirs(os.path.join(repo, ".github"))
            shutil.copy(script, os.path.join(repo, ".github"))
            with open(os.path.join(repo, "notes.md"), "w") as f:
                f.write("key = %s\n" % plant)
            result = subprocess.run(
                [sys.executable, os.path.join(repo, ".github", "ci_checks.py"),
                 "--secret-check"], capture_output=True, text=True)
            blob = result.stdout + result.stderr
        ok &= check(f"a clone under {parent}/ still finds a planted key",
                    result.returncode != 0 and "notes.md" in blob)
    return ok


def test_capture_shapes_and_single_ci_checks():
    group("Captures stay out of commits; CI checks live in one place")
    ok = True
    import subprocess

    def ignored(path):
        try:
            return subprocess.run(["git", "check-ignore", "-q", path],
                                  cwd=REPO_ROOT).returncode == 0
        except OSError:
            return None
    if ignored("README.md") is None or not os.path.isdir(
            os.path.join(REPO_ROOT, ".git")):
        return ok  # no git here (the Docker image): nothing to ask
    for path in ("dump.html", "live/page.html", "out/x.html",
                 "canary.json.page3"):
        ok &= check(f"{path} is ignored", ignored(path))
    for path in ("smoke_test.py", "fixtures_generated.json",
                 "sample_output.csv", ".github/workflows/tests.yml"):
        ok &= check(f"{path} is NOT ignored", not ignored(path))
    workflows = os.path.join(REPO_ROOT, ".github", "workflows")
    if os.path.isdir(workflows):
        for name in sorted(os.listdir(workflows)):
            text = open(os.path.join(workflows, name), encoding="utf-8").read()
            ok &= check(f"{name} imports no local module inline (it calls "
                        f".github/ci_checks.py instead)",
                        not re.search(r"from (output_writer|product_parser|"
                                      r"page_flow) import", text))
    return ok


def main() -> int:
    ok = True
    skips = []

    ok &= test_payload_decoding()
    ok &= test_retries_is_validated_in_every_entry_point()
    ok &= test_values_on_real_fixtures()
    ok &= test_the_three_read_paths()
    ok &= test_the_page_number_is_threaded_through()
    ok &= test_event_pages_are_scoped_to_their_event()
    ok &= test_unsupported_urls_are_refused()
    ok &= test_urls()
    ok &= test_pagination()
    ok &= test_page_state()
    ok &= test_markers_do_not_match_a_good_page()
    ok &= test_the_scraping_browser_injects_a_captcha_and_it_is_not_the_sites()
    ok &= test_the_solver_is_not_declared_useless()
    ok &= test_page_flow_policy()
    ok &= test_scroll_loop()
    ok &= test_one_page_is_complete_not_partial()
    ok &= test_writes_are_atomic()
    ok &= test_output_contract()
    ok &= test_writers_and_finish_run()
    ok &= test_diff()
    ok &= test_env_config()
    ok &= test_fingerprint_is_read_through_the_shared_helper()
    ok &= test_fingerprint_cache_is_key_aware()
    ok &= test_proxy_pool()
    ok &= test_credentials_never_reach_a_log()
    ok &= test_driver_primitives_tolerate_a_navigation()
    ok &= test_concurrency_machinery(skips)
    ok &= test_engine_parity(skips)
    ok &= test_module_attributes_exist(skips)
    ok &= test_virtualenvs_in_the_tree_are_ignored()
    ok &= test_the_canary_covers_all_three_engines()
    ok &= test_tree_scanners_skip_virtualenvs()
    ok &= test_no_dead_public_names()
    ok &= test_no_undefined_names()
    ok &= test_dockerfile_matches_its_entrypoint()
    ok &= test_no_file_describes_another_site()
    ok &= test_wording()
    ok &= test_no_capture_leaks()
    ok &= test_ci_checks_is_wired_up()
    ok &= test_sample_output()
    ok &= test_required_files_are_committed()
    ok &= test_readme_claims()
    ok &= test_x_debug_header_is_redacted()
    ok &= test_scraper_api_payload_and_status()
    ok &= test_one_solve_allowance_per_page(skips)
    ok &= test_a_dead_browser_is_not_a_block(skips)
    ok &= test_a_closed_browser_keeps_the_rows(skips)
    ok &= test_pyppeteer_runs_on_the_browser_it_is_given(skips)
    ok &= test_parser_failure_is_reported_by_every_engine()
    ok &= test_csv_formula_cells_are_neutralised()
    ok &= test_no_private_citations()
    ok &= test_the_credential_scan_is_not_blinded_by_its_parent_directory()
    ok &= test_capture_shapes_and_single_ci_checks()

    passed = _total_checks - len(_failures)
    if passed < CLAIMED_CHECK_FLOOR:
        ok = False
        _failures.append(
            f"this suite is supposed to run over {CLAIMED_CHECK_FLOOR} "
            f"checks and only {passed} ran — either checks were removed or "
            f"the claim needs lowering")

    print()
    if _failures:
        print("%d check(s) FAILED:" % len(_failures))
        for f in _failures:
            print("  - %s" % f)
    if skips:
        print("%d engine group(s) SKIPPED — an optional engine library is "
              "absent. CI's engine-smoke job installs each engine in its own "
              "venv and fails if this list is non-empty, because a skip reads "
              "exactly like a passing run:" % len(skips))
        for s in skips:
            print("  - %s" % s)
    print("smoke_test: %s" % ("OK" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
