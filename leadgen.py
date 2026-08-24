#!/usr/bin/env python3
"""
leadgen.py — pull local service-business leads with no real professional web
presence for a city/state/service, ranked into a Lead Tracker-formatted
spreadsheet. Built for pitching a professional website + SEO + AI-search
visibility + online booking (cal.com) package.

Usage:
    python leadgen.py "Garland" "TX" "plumber"
    python leadgen.py "Garland" "TX" "dog walker,pet groomer"
    python leadgen.py "Garland" "TX" --industry petcare
    python leadgen.py "Garland" "TX" "electrician" --limit 25 --output electricians.xlsx

Requires:
    GOOGLE_PLACES_API_KEY environment variable (required)

See README.md for setup instructions (getting a key, billing, install steps).

Design notes (why it works this way):
- Google Places Text Search (New) is the sole data source. It's the only
  practical API here that returns a business's actual website field
  (`websiteUri`), which everything else in this script depends on.
- A lead qualifies if it has NO website, only a social media page (Facebook/
  Instagram/etc.), an unreachable/broken website, or a website that fails
  one or more lightweight "is this professional" checks (HTTPS, free
  page-builder subdomain, mobile viewport tag, thin content). A business
  whose site passes all of those checks is not a lead — it already has a
  reasonably professional site and isn't a first target.
- Leads are grouped into two priority tiers: Tier 1 (no site / social-only /
  broken site — effectively zero real web presence) always outranks Tier 2
  (has a site, but it's weak/unprofessional). Within Tier 1, leads are
  ranked by review count then rating, same as before. Within Tier 2, leads
  are ranked by how many quality issues were found (worst sites first),
  falling back to review count then rating.
- A site we were *blocked* from reading is NOT the same as a site that's
  broken, and conflating them is the most expensive mistake this script can
  make. A 403 from a WAF or bot manager means we got turned away; the
  business's website may be perfectly fine. Calling them to say "your website
  is down" would be wrong and would burn the pitch. So anything ambiguous
  (403, 429, 5xx, a bot-challenge page) is held out of the ranked tiers
  entirely and listed on a separate "Could Not Verify" sheet for the operator
  to eyeball. Only failures we can attribute to the site itself — DNS or
  connection failure, TLS failure, timeout, 404, 410 — count as broken and
  earn a Tier 1 spot. Bias every new ambiguous case toward "could not
  verify": missing a lead is cheap, the bad phone call is not.
- AI-search readiness (schema.org/LocalBusiness structured data) is checked
  and reported as an informational column only — it does not affect tier or
  ranking, since it's meant for pitch prep, not lead qualification.
- Website-quality checks are done with plain requests + regex heuristics on
  purpose, no HTML-parsing dependency and no paid auditing API (see
  CLAUDE.md for the cost/quality tradeoff and when to revisit that).
- One run = one batch, capped at --limit (default 25) leads *after* ranking,
  so you're always working the strongest prospects first instead of just
  whatever came back in result order.
- Owner name and email are intentionally left blank. Those come from TDLR /
  TSBPE / county DBA / SOSDirect / Facebook lookups per the enrichment steps
  in Dallas_No_Website_Lead_Generation_Strategy.md — none of those sources
  have a reliable public API, so that step stays manual for now.
"""

import argparse
import html
import json
import os
import re
import sys
import time
from datetime import date, datetime
from urllib.parse import urlparse

import requests
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

GOOGLE_KEY = os.environ.get("GOOGLE_PLACES_API_KEY", "")

SOCIAL_DOMAINS = ["facebook.com", "instagram.com", "linktr.ee", "m.me", "fb.com"]

# Free/starter page-builder domains -- a business on one of these (as their
# actual domain, not a custom domain) almost certainly never invested in a
# real site. Some of these platforms (e.g. wordpress.com) also power serious
# self-hosted sites on custom domains, so this only matches the free
# subdomain form, not WordPress in general.
WEAK_BUILDER_DOMAINS = [
    "wixsite.com",
    "weebly.com",
    "godaddysites.com",
    "square.site",
    "blogspot.com",
    "sites.google.com",
    "carrd.co",
    "yolasite.com",
    "webs.com",
    "jimdosite.com",
    "strikingly.com",
    "webnode.com",
    "wordpress.com",
]

# Below this word count on the fetched homepage, treat the site as
# thin/placeholder content rather than a real business site. Heuristic, not
# exact -- see CLAUDE.md.
THIN_CONTENT_WORD_THRESHOLD = 150

# How much of each page's <head> to keep in --debug-log records.
DEBUG_SNIPPET_CHARS = 2000

REQUEST_TIMEOUT = 8
# Identifies itself honestly as a bot rather than spoofing a browser --
# consistent with this project's stance on not impersonating a browser
# against sites we visit. The cost of being honest is that more sites
# challenge us than would challenge a real browser, which is exactly why the
# "could not verify" bucket exists.
USER_AGENT = "Mozilla/5.0 (compatible; SMBLeadgenBot/1.0)"

# Fingerprints for site builders that render their content with JavaScript.
# We don't run JS, so these pages come back as a near-empty shell and trip the
# thin-content check regardless of how good the real page is. Used to warn
# rather than to qualify -- see detect_js_builder().
JS_BUILDER_MARKERS = (
    ("Wix", ("wixstatic.com", "wix-warmup-data", "parastorage.com", "X-Wix-")),
    ("Squarespace", ("static1.squarespace.com", "squarespace-cdn.com", "SQUARESPACE_CONTEXT")),
    ("Duda", ("irp.cdn-website.com", "dudamobile.com", "d.la4-c1-was.salesforceliveagent")),
    ("Webflow", ("assets.website-files.com", "uploads-ssl.webflow.com", "webflow.js")),
    ("GoDaddy Website Builder", ("img1.wsimg.com", "godaddysites.com")),
    ("Weebly", ("editmysite.com", "weeblysite.com")),
    ("Shopify", ("cdn.shopify.com",)),
)

# Text meaning "a bot wall answered", not "this business has no real site".
# Matched against the start of the response body, lowercased.
CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "attention required",
    "cf-browser-verification",
    "enable javascript and cookies",
    "verifying you are human",
    "please verify you are a human",
    "access denied",
    "request unsuccessful",
)

HEADERS = [
    "Rank",
    "Business Name",
    "Niche/Category",
    "# Reviews",
    "Rating",
    "Phone / Contact",
    "Address",
    "Source (Maps/Drive-by)",
    "Digital Presence Tier",
    "Website URL",
    "Website Issues Found",
    "AI Search Ready (schema.org)",
    "Owner Name",
    "Email",
    "Owner/Email Source",
    "Outreach Date",
    "Status",
    "Next Follow-up",
    "Notes",
]

COLUMN_WIDTHS = [6, 30, 20, 10, 8, 16, 38, 18, 24, 32, 40, 16, 20, 26, 20, 14, 12, 14, 30]

# The "Could Not Verify" sheet -- businesses whose site we were blocked from
# reading. Not leads until a human looks, so they get their own tab rather
# than a rank in the call list.
UNVERIFIED_HEADERS = [
    "Business Name",
    "Niche/Category",
    "# Reviews",
    "Rating",
    "Phone / Contact",
    "Address",
    "Website URL",
    "Why We Couldn't Check",
]

UNVERIFIED_COLUMN_WIDTHS = [30, 20, 10, 8, 16, 38, 40, 38]


def normalize(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def to_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def is_social_domain(domain):
    return any(s in domain for s in SOCIAL_DOMAINS)


def matching_weak_builder_domain(domain):
    for builder_domain in WEAK_BUILDER_DOMAINS:
        if domain == builder_domain or domain.endswith("." + builder_domain):
            return builder_domain
    return None


def has_https(final_url):
    return urlparse(final_url).scheme == "https"


def extract_visible_text(html_text):
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html_text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    # Unescape *after* stripping tags, not before -- an entity like &lt;
    # could otherwise decode into something that looks like a tag and gets
    # wrongly stripped by the regex above. Real-world pages lean on entities
    # for "&copy;", "&nbsp;", "&middot;", curly quotes, etc.; left encoded,
    # each one is miscounted as its own "word" and inflates the count above
    # what a visitor actually reads -- the opposite of what THIN_CONTENT_WORD_THRESHOLD
    # is trying to measure. A decoded &nbsp; is a real space character, so
    # unescaping can also *lower* the count by correctly merging what were
    # separate whitespace-delimited entity tokens.
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def has_viewport_meta(html_text):
    # Tolerates unquoted attribute values (`name=viewport`, valid HTML5) and
    # whitespace around the `=`. The stricter earlier pattern required quotes
    # and missed real mobile-ready pages.
    return bool(re.search(r'(?i)<meta\b[^>]*\bname\s*=\s*["\']?viewport["\'\s>]', html_text))


def detect_js_builder(html_text):
    """Name the JS site builder a page was made with, if we recognise it.

    Purely diagnostic. These platforms render their content client-side, so
    the HTML we fetch is a near-empty shell and `is_thin_content()` will flag
    them no matter how substantial the real page is. Knowing the builder lets
    us say "we can't measure this" instead of quietly reporting a bad signal.
    """
    for name, markers in JS_BUILDER_MARKERS:
        if any(m.lower() in html_text.lower() for m in markers):
            return name
    return None


def is_thin_content(html_text):
    return len(extract_visible_text(html_text).split()) < THIN_CONTENT_WORD_THRESHOLD


def has_schema_markup(html_text):
    if "schema.org" in html_text and re.search(r'(?i)application/ld\+json', html_text):
        return True
    return bool(re.search(r'(?i)itemtype=["\']https?://schema\.org/', html_text))


def looks_like_challenge(html_text):
    head = html_text[:4096].lower()
    return any(marker in head for marker in CHALLENGE_MARKERS)


def classify_response(resp):
    """Decide what an HTTP response tells us before we bother reading the page.

    Returns a verdict dict for anything conclusive, or None when the response
    looks like a real page worth analyzing.

    The split between "broken" and "blocked" is the point of this function.
    "broken" is a claim about the *business's site* and earns a Tier 1 lead,
    so it's reserved for failures we can actually attribute to them. "blocked"
    means we were turned away and learned nothing -- it must never rank.
    """
    status = resp.status_code

    # Cloudflare sets this when it mitigates a request, sometimes alongside a
    # 200, so it has to be checked before the status code.
    if "cf-mitigated" in resp.headers:
        return {"status": "blocked", "reason": f"Bot protection (cf-mitigated, HTTP {status})"}

    if status in (403, 429):
        return {"status": "blocked", "reason": f"Blocked by bot protection (HTTP {status})"}

    if status in (404, 410):
        return {"status": "broken", "reason": f"Homepage returns HTTP {status}"}

    if status >= 500:
        # Could be genuinely down (a strong lead) or a blip. Not worth the
        # risk of being wrong on a cold call.
        return {"status": "blocked", "reason": f"Server error (HTTP {status}) - may be transient"}

    if status >= 400:
        return {"status": "blocked", "reason": f"Unexpected HTTP {status}"}

    return None


def analyze_website(website_url):
    """Fetch a candidate's listed website once and classify it.

    Returns a dict with a "status" of:
      "social_only"  -- Tier 1 lead, no fetch attempted
      "broken"       -- Tier 1 lead; the site genuinely fails for real visitors
      "blocked"      -- NOT a lead; we were turned away, verdict unknown
      "weak"         -- Tier 2 lead; also carries "issues" and "ai_ready"
      "professional" -- not a lead, the site is fine
    "broken" and "blocked" also carry a human-readable "reason".
    """
    domain = urlparse(website_url).netloc.lower()
    if not domain:
        return {"status": "broken", "reason": "Malformed website URL on the listing"}
    if is_social_domain(domain):
        return {"status": "social_only"}

    try:
        resp = requests.get(
            website_url,
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
    # Order matters: ConnectTimeout subclasses both Timeout and ConnectionError,
    # and SSLError subclasses ConnectionError.
    except requests.exceptions.Timeout:
        return {"status": "broken", "reason": f"No response within {REQUEST_TIMEOUT}s"}
    except requests.exceptions.SSLError:
        # A bad certificate is broken for every real visitor too -- browsers
        # show a full-page security warning.
        return {"status": "broken", "reason": "TLS/certificate failure"}
    except requests.exceptions.ConnectionError:
        return {"status": "broken", "reason": "Could not connect (DNS or connection failure)"}
    except requests.exceptions.RequestException as e:
        return {"status": "broken", "reason": f"Request failed ({type(e).__name__})"}

    verdict = classify_response(resp)
    if verdict:
        return verdict

    # requests defaults to ISO-8859-1 when the Content-Type header omits a
    # charset (per RFC 2616) -- but plenty of small-business sites only
    # declare UTF-8 via a <meta charset> tag, not the header, and that
    # default silently mangles every accented character, curly quote, or "©"
    # into garbage. Word count survives either way (character corruption
    # doesn't usually change whitespace boundaries), but --debug-log and
    # --explain read as nonsense, and a false "thin content" driven by mangled
    # apostrophes/quotes splitting words apart becomes possible on non-ASCII
    # copy. Trust the header only when it actually declared a charset.
    if "charset" not in (resp.headers.get("Content-Type") or "").lower():
        resp.encoding = resp.apparent_encoding
    html_text = resp.text or ""
    if looks_like_challenge(html_text):
        return {"status": "blocked", "reason": "Bot challenge page served instead of the site"}

    issues = []
    if not has_https(resp.url):
        issues.append("No HTTPS")
    builder_match = matching_weak_builder_domain(urlparse(resp.url).netloc.lower())
    if builder_match:
        issues.append(f"Free page-builder ({builder_match})")
    if not has_viewport_meta(html_text):
        issues.append("No mobile viewport tag")
    if is_thin_content(html_text):
        issues.append("Thin/minimal content")

    ai_ready = has_schema_markup(html_text)
    head_match = re.search(r"(?is)<head\b.*?</head>", html_text)
    visible_text = extract_visible_text(html_text)
    detail = {
        "final_url": resp.url,
        "http_status": resp.status_code,
        "word_count": len(visible_text.split()),
        "js_builder": detect_js_builder(html_text),
        "ai_ready": ai_ready,
        "has_viewport": has_viewport_meta(html_text),
        "html_bytes": len(html_text),
        # The <head> is where meta tags and builder fingerprints live, so it's
        # what's actually useful for diagnosing a bad check. Truncated to keep
        # debug logs shareable.
        "head_snippet": (head_match.group(0) if head_match else html_text[:DEBUG_SNIPPET_CHARS])[
            :DEBUG_SNIPPET_CHARS
        ],
        # Every word the thin-content check counted, verbatim. This is what
        # actually answers "is 75 words a real finding or a broken check?" --
        # a word count alone can't distinguish "genuinely placeholder text"
        # from "a real business that just writes a lean homepage."
        "text_preview": visible_text[:DEBUG_SNIPPET_CHARS],
    }
    if issues:
        return {"status": "weak", "issues": issues, "ai_ready": ai_ready, "detail": detail}
    return {"status": "professional", "ai_ready": ai_ready, "detail": detail}


def progress_line(name, analysis, elapsed):
    """One compact line per site checked, so a long run visibly makes progress.

    Carries the fetch's own wall-clock time, flagged past 5s, specifically so
    a slow run can be diagnosed from its own output rather than guessed at
    after the fact -- confirmed necessary on a real run (Frisco/electrician,
    same 34 sites, 38s one run and 205s minutes later with no code change in
    between). No code path here can distinguish "a few slow-but-successful
    sites" from "general variance" without this.
    """
    label = (name or "")[:38].ljust(38)
    timing = f"{elapsed:5.1f}s" + (" (slow)" if elapsed > 5 else "")
    status = analysis["status"]
    if status == "professional":
        body = "ok — has a real site, skipping"
    elif status == "weak":
        body = f"LEAD (tier 2) — {', '.join(analysis['issues'])}"
    elif status == "social_only":
        body = "LEAD (tier 1) — social page only"
    elif status == "broken":
        body = f"LEAD (tier 1) — {analysis['reason']}"
    else:
        body = f"skipped — {analysis['reason']}"
    return f"{label} {timing}  {body}"


def cross_check_no_website(leads, city, state, overpass_url=None, pause=2.0):
    """Validate 'No Website' leads against OpenStreetMap before they ship.

    Google's websiteUri is genuinely absent sometimes for businesses that do
    have a site (see the Sawyer Brothers case in CLAUDE.md). This asks a free
    second source about exactly those leads.

    Acting on a match is riskier than counting one: a wrong pairing here would
    drop a real prospect off the call list, and nobody would ever see it. So a
    lead is only ever *reclassified* when OSM's phone number matches Google's
    exactly -- that settles identity. A name-only match is recorded as a note
    for the operator to check, and the lead keeps its Tier 1 ranking.

    Returns (leads, corrected, flagged). Fails soft: any problem reaching
    Overpass leaves the batch exactly as it was.
    """
    try:
        from measure_sources import DEFAULT_OVERPASS_URL, DEFAULT_RADIUS_M, geocode_city, osm_lookup
    except ImportError:
        print("  (measure_sources.py not found — skipping cross-check)")
        return leads, 0, 0

    targets = [l for l in leads if l["Digital Presence Tier"] == "No Website"]
    if not targets:
        return leads, 0, 0

    print(f"\nCross-checking {len(targets)} 'No Website' lead(s) against OpenStreetMap...")
    session = requests.Session()
    try:
        lat, lon = geocode_city(city, state, session)
    except Exception as e:
        print(f"  Could not geocode {city}, {state} ({type(e).__name__}) — skipping cross-check.")
        return leads, 0, 0

    corrected = flagged = 0
    drop = set()

    for i, lead in enumerate(targets, 1):
        name = lead["Business Name"]
        print(f"    [{i}/{len(targets)}] {name[:38].ljust(38)}", end=" ", flush=True)
        try:
            res = osm_lookup(
                name, lat, lon, DEFAULT_RADIUS_M,
                overpass_url or DEFAULT_OVERPASS_URL,
                session, expected_phone=lead.get("Phone / Contact"),
            )
        except Exception as e:
            print(f"lookup failed ({type(e).__name__})")
            continue

        site = (res or {}).get("website")
        if not site:
            # Same distinction the blocked-vs-broken taxonomy makes: "OSM has
            # nothing for them" and "we couldn't ask OSM" are different facts,
            # and only the first one is evidence about the business.
            note = (res or {}).get("note", "")
            unreachable = any(
                s in note for s in ("request failed", "HTTP", "non-JSON")
            )
            print(f"lookup unavailable ({note})" if unreachable
                  else "OSM has no website for them either")
        elif res.get("phone_match"):
            # Same phone number: this is definitely the same business, so the
            # "No Website" label is simply wrong. Check the real site properly.
            print(f"OSM has {site[:44]} (phone match)")
            analysis = analyze_website(site)
            corrected += 1
            if analysis["status"] == "professional":
                print("        -> site is fine; removing, this was never a lead")
                drop.add(id(lead))
            elif analysis["status"] == "weak":
                print(f"        -> reclassified tier 2: {', '.join(analysis['issues'])}")
                lead.update({
                    "Digital Presence Tier": "Weak/Unprofessional Website",
                    "Website URL": site,
                    "Website Issues Found": ", ".join(analysis["issues"]),
                    "AI Search Ready (schema.org)": "Yes" if analysis["ai_ready"] else "No",
                    "_tier": 1,
                    "_severity": len(analysis["issues"]),
                })
            else:
                print(f"        -> {analysis.get('reason', analysis['status'])}; still a tier 1 lead")
                lead["Website URL"] = site
                lead["Website Issues Found"] = analysis.get("reason", "")
        else:
            # Name matched but the phone didn't. Could easily be a different
            # business, so flag rather than act.
            flagged += 1
            print(f"OSM may have {site[:40]} (name only — unconfirmed)")
            lead["Website Issues Found"] = f"OSM lists {site} for a similar name — verify before calling"

        if i < len(targets):
            time.sleep(pause)  # Overpass fair use

    kept = [l for l in leads if id(l) not in drop]
    print(f"  -> {corrected} corrected, {flagged} flagged for manual check, {len(drop)} removed\n")
    return kept, corrected, flagged


def write_debug_log(records, path):
    """One JSON object per line: greppable, diffable, and safe to share.

    Contains only public-website data plus what the checks measured. No API
    key, no credentials. Still worth a skim before sending it anywhere.
    """
    with open(path, "w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    counts = {}
    for rec in records:
        counts[rec["verdict"]] = counts.get(rec["verdict"], 0) + 1
    breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
    print(f"Debug log: {len(records)} sites examined ({breakdown}) -> {path}")


def explain(website_url):
    """Show exactly what the checks saw for one URL.

    For answering "why did this business land on my list?" without guessing.
    Prints per-check pass/fail plus the raw numbers behind them.
    """
    print(f"Checking {website_url}\n")
    analysis = analyze_website(website_url)
    status = analysis["status"]

    if status == "social_only":
        print("  Verdict: TIER 1 LEAD - Social Only (no real site)")
        print("  The listed 'website' is a social media page, so no site was fetched.")
        return
    if status in ("broken", "blocked"):
        label = "TIER 1 LEAD - Website Unreachable/Broken" if status == "broken" else (
            "NOT A LEAD - held for manual verification"
        )
        print(f"  Verdict: {label}")
        print(f"  Reason:  {analysis['reason']}")
        if status == "blocked":
            print("\n  We were turned away, so nothing is known about the real site.")
        return

    d = analysis["detail"]
    is_https = has_https(d["final_url"])
    builder = matching_weak_builder_domain(urlparse(d["final_url"]).netloc.lower())
    has_viewport = "No mobile viewport tag" not in analysis.get("issues", [])
    # Each description reflects what was actually found, not just a label for
    # what a pass would look like -- a FAIL line that reads "has <meta
    # name=viewport>" is actively misleading about the one thing --explain
    # exists to show truthfully.
    checks = [
        ("HTTPS", is_https, "loads over https://" if is_https else "loads over http:// (not https)"),
        (
            "Custom domain",
            builder is None,
            "not on a free page-builder subdomain" if builder is None else f"on {builder}",
        ),
        (
            "Mobile viewport tag",
            has_viewport,
            "has <meta name=viewport>" if has_viewport else "no <meta name=viewport> tag found",
        ),
        (
            "Content volume",
            "Thin/minimal content" not in analysis.get("issues", []),
            f"{d['word_count']} words found, need {THIN_CONTENT_WORD_THRESHOLD}",
        ),
    ]

    if d["final_url"] != website_url:
        print(f"  Redirected to: {d['final_url']}")
    print(f"  HTTP status:   {d['http_status']}\n")

    for name, passed, detail_text in checks:
        mark = "PASS" if passed else "FAIL"
        print(f"    {name:<22} {mark}   ({detail_text})")
    print(f"    {'schema.org markup':<22} {'yes' if d['ai_ready'] else 'no':<6} (informational only, never affects ranking)")

    print()
    if status == "professional":
        print("  Verdict: NOT A LEAD - the site passes every check.")
    else:
        print(f"  Verdict: TIER 2 LEAD - Weak/Unprofessional Website")
        print(f"  Issues:  {', '.join(analysis['issues'])}")

    if d["js_builder"] and "Thin/minimal content" in analysis.get("issues", []):
        print(
            f"\n  ⚠ LIKELY FALSE POSITIVE. This page was built with {d['js_builder']}, which\n"
            f"    renders its content with JavaScript. This script doesn't run JavaScript,\n"
            f"    so it only sees a {d['word_count']}-word shell -- the real page a visitor\n"
            f"    sees is probably much bigger. Treat 'Thin/minimal content' as unmeasured\n"
            f"    here, not as a finding."
        )
    elif "Thin/minimal content" in analysis.get("issues", []):
        # No known JS builder detected, so print exactly what was counted --
        # the only way to tell a real placeholder page from a lean homepage
        # or an unrecognised rendering framework is to read the words.
        print(f"\n  Text this script actually found ({d['word_count']} words):")
        print(f'    "{d["text_preview"]}"')


def google_text_search(query, api_key, max_pages=3):
    """Text Search (New). websiteUri triggers the Enterprise SKU — see README
    for the current per-1000-request cost and free monthly credit."""
    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": (
            "places.displayName,places.nationalPhoneNumber,"
            "places.websiteUri,places.formattedAddress,"
            "places.rating,places.userRatingCount,nextPageToken"
        ),
    }
    results = []
    body = {"textQuery": query}
    for page in range(max_pages):
        resp = requests.post(url, headers=headers, json=body, timeout=20)
        if resp.status_code != 200:
            print(f"    Google Places error {resp.status_code}: {resp.text[:300]}")
            break
        data = resp.json()
        results.extend(data.get("places", []))
        token = data.get("nextPageToken")
        if not token:
            break
        time.sleep(2)  # Google requires a short delay before a page token is valid
        body = {"textQuery": query, "pageToken": token}
    return results


def resolve_categories(service_arg, industry, categories_file):
    """A specific --service (or positional) list always wins. Otherwise fall
    back to a named preset in categories.json (default preset: trades)."""
    if service_arg:
        return [s.strip() for s in service_arg.split(",") if s.strip()]
    with open(categories_file) as f:
        cats = json.load(f)
    if industry not in cats:
        raise SystemExit(
            f"Unknown --industry '{industry}'. Options in {categories_file}: {list(cats)}"
        )
    return cats[industry]


def run(city, state, categories, debug_records=None):
    """Returns (leads, unverified, stats).

    `unverified` holds businesses whose site we were blocked from reading.
    They are kept out of `leads` entirely so a site we simply couldn't check
    can never displace a real prospect from the ranked batch.

    When `debug_records` is a list, one forensic record per business examined
    is appended to it -- *including* the ones discarded for having a good
    site, which are otherwise invisible. Without those, false negatives (a bad
    site that passed every check) can never be found.
    """
    location = f"{city}, {state}"
    all_leads = []
    unverified = []
    stats = []
    seen_keys = set()

    def record(name, category, reviews, rating, listed_url, verdict, tier, analysis, fetch_seconds=None):
        if debug_records is None:
            return
        detail = (analysis or {}).get("detail", {})
        debug_records.append(
            {
                "business": name,
                "category": category,
                "reviews": reviews,
                "rating": rating,
                "listed_url": listed_url,
                "verdict": verdict,
                "tier": tier,
                "fetch_seconds": round(fetch_seconds, 2) if fetch_seconds is not None else None,
                "issues": (analysis or {}).get("issues", []),
                "reason": (analysis or {}).get("reason"),
                "final_url": detail.get("final_url"),
                "http_status": detail.get("http_status"),
                "word_count": detail.get("word_count"),
                "has_viewport": detail.get("has_viewport"),
                "has_schema": detail.get("ai_ready"),
                "js_builder": detail.get("js_builder"),
                "html_bytes": detail.get("html_bytes"),
                "head_snippet": detail.get("head_snippet"),
            }
        )

    for category in categories:
        query = f"{category} in {location}"
        print(f"Searching: {query}")
        places = google_text_search(query, GOOGLE_KEY)
        total = len(places)
        qualifying_count = 0
        unverified_count = 0
        # Fetching one homepage per candidate is the slow part of a run (up to
        # REQUEST_TIMEOUT each). Without per-business output the script looks
        # hung for minutes, so report progress as each one resolves.
        with_sites = sum(1 for p in places if p.get("websiteUri"))
        print(f"  {total} results, {with_sites} list a website — checking each one now")
        checked = 0
        started = time.time()

        for p in places:
            name = p.get("displayName", {}).get("text", "")
            phone = p.get("nationalPhoneNumber", "")
            website = p.get("websiteUri", "")
            address = p.get("formattedAddress", "")
            key = phone or normalize(name)
            if not key or key in seen_keys:
                continue
            # Claim the key up front: whatever we decide about this business,
            # a duplicate listing shouldn't trigger a second HTTP fetch.
            seen_keys.add(key)

            reviews = p.get("userRatingCount", 0) or 0
            rating = p.get("rating", 0) or 0

            if not website:
                tier, severity = 0, 0
                presence_label = "No Website"
                website_url, issues_str, ai_ready_str = "", "", "N/A"
                record(name, category, reviews, rating, "", "no_website", 0, None)
            else:
                fetch_started = time.time()
                analysis = analyze_website(website)
                fetch_elapsed = time.time() - fetch_started
                status = analysis["status"]
                checked += 1
                print(
                    f"    [{checked}/{with_sites}] {progress_line(name, analysis, fetch_elapsed)}",
                    flush=True,
                )

                if status == "professional":
                    # Logged before discarding: a good site we wrongly rejected
                    # is a false negative nobody would otherwise ever see.
                    record(name, category, reviews, rating, website, status, None, analysis, fetch_elapsed)
                    continue  # has a real, working, reasonably modern site -- not a lead

                record(
                    name,
                    category,
                    reviews,
                    rating,
                    website,
                    status,
                    None if status == "blocked" else (1 if status == "weak" else 0),
                    analysis,
                    fetch_elapsed,
                )

                if status == "blocked":
                    # We learned nothing about this site. Park it for manual
                    # review rather than guessing -- see the module docstring.
                    unverified_count += 1
                    unverified.append(
                        {
                            "Business Name": name,
                            "Niche/Category": category,
                            "# Reviews": reviews,
                            "Rating": rating,
                            "Phone / Contact": phone,
                            "Address": address,
                            "Website URL": website,
                            "Why We Couldn't Check": analysis["reason"],
                        }
                    )
                    continue

                website_url = website
                if status == "social_only":
                    tier, severity = 0, 0
                    presence_label = "Social Only (no real site)"
                    issues_str, ai_ready_str = "", "N/A"
                elif status == "broken":
                    tier, severity = 0, 0
                    presence_label = "Website Unreachable/Broken"
                    issues_str, ai_ready_str = analysis["reason"], "N/A"
                else:  # weak
                    tier = 1
                    severity = len(analysis["issues"])
                    presence_label = "Weak/Unprofessional Website"
                    issues_str = ", ".join(analysis["issues"])
                    ai_ready_str = "Yes" if analysis["ai_ready"] else "No"

            qualifying_count += 1
            all_leads.append(
                {
                    "Business Name": name,
                    "Niche/Category": category,
                    "# Reviews": reviews,
                    "Rating": rating,
                    "Phone / Contact": phone,
                    "Address": address,
                    "Source (Maps/Drive-by)": "Google Maps",
                    "Digital Presence Tier": presence_label,
                    "Website URL": website_url,
                    "Website Issues Found": issues_str,
                    "AI Search Ready (schema.org)": ai_ready_str,
                    "Owner Name": "",
                    "Email": "",
                    "Owner/Email Source": "",
                    "Outreach Date": "",
                    "Status": "New",
                    "Next Follow-up": "",
                    "Notes": "",
                    "_tier": tier,
                    "_severity": severity,
                }
            )

        stats.append((category, total, qualifying_count, unverified_count))
        suffix = f", {unverified_count} could not be verified" if unverified_count else ""
        elapsed = time.time() - started
        print(f"  -> {total} results, {qualifying_count} qualifying leads{suffix} ({elapsed:.0f}s)")
        time.sleep(1)

    return all_leads, unverified, stats


def rank_and_trim(all_leads, limit):
    tier0 = [l for l in all_leads if l["_tier"] == 0]
    tier1 = [l for l in all_leads if l["_tier"] == 1]

    tier0_sorted = sorted(
        tier0, key=lambda l: (to_num(l.get("# Reviews")), to_num(l.get("Rating"))), reverse=True
    )
    tier1_sorted = sorted(
        tier1,
        key=lambda l: (l["_severity"], to_num(l.get("# Reviews")), to_num(l.get("Rating"))),
        reverse=True,
    )

    ranked = tier0_sorted + tier1_sorted
    kept = ranked[:limit]
    dropped = len(ranked) - len(kept)
    return kept, dropped


def write_output(leads, unverified, stats, dropped, limit, output_path, city, state):
    wb = Workbook()
    ws = wb.active
    ws.title = "Lead Tracker"

    header_fill = PatternFill("solid", start_color="1F6FEB", end_color="1F6FEB")

    def style_header(sheet):
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill

    ws.append(HEADERS)
    style_header(ws)

    for i, lead in enumerate(leads, start=1):
        row = [i] + [lead.get(h, "") for h in HEADERS[1:]]
        ws.append(row)

    for col_letter, width in zip("ABCDEFGHIJKLMNOPQRS", COLUMN_WIDTHS):
        ws.column_dimensions[col_letter].width = width

    # Businesses whose site we couldn't read. Deliberately a separate sheet:
    # the Lead Tracker tab stays a clean 1..N ranked call list, and these
    # need a human to look before they're worth a call.
    unchecked = wb.create_sheet("Could Not Verify")
    unchecked.append(UNVERIFIED_HEADERS)
    style_header(unchecked)
    if unverified:
        for row in sorted(unverified, key=lambda r: to_num(r["# Reviews"]), reverse=True):
            unchecked.append([row.get(h, "") for h in UNVERIFIED_HEADERS])
    else:
        unchecked.append(["No leads needed manual verification in this run."])
    for col_letter, width in zip("ABCDEFGH", UNVERIFIED_COLUMN_WIDTHS):
        unchecked.column_dimensions[col_letter].width = width

    summary = wb.create_sheet("Search Summary")
    summary.append([f"Search run: {city}, {state} — {date.today().isoformat()}"])
    summary.append([f"Batch limit: top {limit}, Tier 1 (no real site) ranked above Tier 2 (weak site)"])
    summary.append([f"Candidates found beyond the limit (not included): {dropped}"])
    summary.append([])
    summary.append(["Category", "# Results", "# Qualifying Leads", "# Could Not Verify"])
    for cell in summary[5]:
        cell.font = Font(bold=True)
    for row in stats:
        summary.append(list(row))
    summary.append([])
    summary.append(["Total leads in this batch:", len(leads)])
    summary.append(["Held for manual verification:", len(unverified)])
    summary.column_dimensions["A"].width = 30

    wb.save(output_path)
    print(f"\nSaved {len(leads)} leads (top {limit}, {dropped} more found but not included) to {output_path}")
    if unverified:
        print(
            f"{len(unverified)} business(es) blocked our check and are on the "
            f"'Could Not Verify' tab — open those sites yourself before calling."
        )


def main():
    parser = argparse.ArgumentParser(
        description="Pull a ranked, top-N lead batch (no website or unprofessional website) for a city/state/service into a Lead Tracker sheet."
    )
    parser.add_argument("city", nargs="?", default=None, help='e.g. "Garland"')
    parser.add_argument("state", nargs="?", default=None, help='e.g. "TX"')
    parser.add_argument(
        "service",
        nargs="?",
        default=None,
        help='Service type(s) to search, comma-separated, e.g. "plumber" or "dog walker,pet groomer". '
        "Overrides --industry when given.",
    )
    parser.add_argument(
        "--industry",
        default="trades",
        help="Category preset from categories.json, used only if 'service' is omitted (default: trades). Options: trades, petcare",
    )
    parser.add_argument(
        "--categories-file",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "categories.json"),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="Max leads to keep per batch/run, ranked by tier then review count/rating (default: 25)",
    )
    parser.add_argument("--output", default=None, help="Output .xlsx path")
    parser.add_argument(
        "--explain",
        metavar="URL",
        default=None,
        help="Diagnose one website instead of running a search: shows every check, "
        "pass/fail, and the numbers behind them. Answers 'why did this business land "
        "on my list?'. Needs no API key and costs nothing.",
    )
    parser.add_argument(
        "--no-cross-check",
        action="store_true",
        help="Skip validating 'No Website' leads against OpenStreetMap. The check is "
        "on by default because Google's website field is sometimes empty for a business "
        "that has a real site; it costs nothing but adds a couple of seconds per such lead.",
    )
    parser.add_argument(
        "--debug-log",
        metavar="PATH",
        default=None,
        help="Also write a .jsonl forensic record of every site examined -- including "
        "the ones skipped for having a good site -- with what each check measured. "
        "Use this when reporting a bad result so the checks can be tuned.",
    )
    args = parser.parse_args()

    # Diagnostic mode: no Places search, so no API key and no spend.
    if args.explain:
        explain(args.explain)
        return

    if not args.city or not args.state:
        parser.error("city and state are required (or use --explain URL to diagnose one site)")

    if not GOOGLE_KEY:
        sys.exit(
            "GOOGLE_PLACES_API_KEY is not set. See README.md for how to get one, "
            "then set it as an environment variable before running this script."
        )

    categories = resolve_categories(args.service, args.industry, args.categories_file)
    label = args.service or args.industry
    output_path = (
        args.output
        # Timestamped to the second: re-running the same city/service on the
        # same day is normal (different --limit, or just a fresh pull), and
        # silently overwriting the earlier batch would lose call notes the
        # operator may already have typed into it. No colons -- Windows
        # filenames reject them.
        or f"Leads_{args.city.replace(' ', '_')}_{args.state}_{label.replace(' ', '_').replace(',', '-')}_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.xlsx"
    )

    debug_records = [] if args.debug_log else None
    all_leads, unverified, stats = run(args.city, args.state, categories, debug_records)

    # Validate before ranking, so a corrected lead is ranked on its real tier
    # and a lead that turns out not to be one doesn't occupy a slot in the batch.
    if not args.no_cross_check:
        all_leads, _corrected, _flagged = cross_check_no_website(
            all_leads, args.city, args.state
        )

    kept, dropped = rank_and_trim(all_leads, args.limit)
    write_output(kept, unverified, stats, dropped, args.limit, output_path, args.city, args.state)
    if debug_records is not None:
        write_debug_log(debug_records, args.debug_log)


if __name__ == "__main__":
    main()
