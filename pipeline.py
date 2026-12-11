#!/usr/bin/env python3
"""
Street Watch — job ingestion pipeline (v0.2)
============================================

Pulls REAL current postings from firms' own hiring systems:
  • Greenhouse  (public GET JSON)
  • Ashby       (public GET JSON)
  • Workday     (public POST JSON, paginated)

Filters to Analyst/Associate-level roles (wider titles for market-makers) in
NY+JC / SF / Chicago / Los Angeles / San Diego / New Zealand, de-dupes, flags what's NEW since the last run, writes
street_watch_jobs.json + .csv, and — if SUPABASE_URL + SUPABASE_SERVICE_KEY
are set — upserts every row into a Supabase `jobs` table.

Runs anywhere egress is open (laptop, GitHub Actions, a VM, Supabase edge fn).
It will NOT run inside the Claude workspace (network locked to registries).

    pip install requests
    python pipeline.py
"""
from __future__ import annotations
import csv, json, os, re, sys, time
from datetime import datetime, timezone, timedelta
import requests

UA = {"User-Agent": "street-watch/0.2 (personal job tracker)"}
TIMEOUT = 25

# Boards whose fetch errored this run (e.g. Workday's bot check, which since
# 2026-11-16 answers most requests from CI with a 429 page). Filled by the
# fetchers, read by carry_forward(); see there.
FAILED_BOARDS = set()


def mark_failed(firm):
    FAILED_BOARDS.add(firm)   # set.add is atomic under the GIL; workers call this

# ---------------------------------------------------------------- registries
GREENHOUSE = {   # firm -> board token  (boards-api.greenhouse.io/v1/boards/<token>/jobs)
    "Jane Street": "janestreet", "DRW": "drweng", "IMC Trading": "imc",
    "Virtu Financial": "virtu", "Optiver": "optiverprivate",
    "General Atlantic": "generalatlantic",
    "TPG": "tpgcareers", "Warburg Pincus": "warburgpincusllc",
    "iCapital": "icapitalnetwork", "CAIS": "cais", "BTIG": "btig27",
    "StepStone": "stepstone",                       # confirmed live (private markets)
    "KKR": "stage",                                 # KKR embeds Greenhouse board token "stage"
    "William Blair": "williamblair", "EQT": "eqtpartners",
    "Ducera Partners": "ducerapartners", "LionTree": "liontree",
    # Consulting firms (added 2026-09-17 at client request) — both expose the
    # standard public Greenhouse board JSON on the US host.
    "Mars & Co": "marscousg",                        # NY-area consulting roles only
    "Altman Solon": "altmansolonuslp",               # TMT strategy; US + EU board
    "Solomon Partners": "solomonpartnersprofessionals",  # yellow-tier (advisory)
    # Fintech + fashion batch (added 2026-09-30) — Product/GTM roles only, see
    # PRODUCT_GTM_FIRMS. Stripe/Brex/Chime are also Tech Watch boards.
    "Stripe": "stripe", "Brex": "brex", "Chime": "chime",
    "Galaxy Digital": "galaxydigitalservices",
    "On Holding": "onrunning",
    # Auction houses (added 2026-10-01): luxury segment, see AUCTION_HOUSES.
    "Sotheby's": "sothebys",
    # Venture (added 2026-10-07): Ms Tian's dream firm, see VC_FIRMS.
    "a16z": "a16z",
    # Wave of 2026-10-22 (approved by the user). Fintech: Product/GTM roles
    # (PRODUCT_GTM_FIRMS); fashion: Rent the Runway; VC: same rule as a16z.
    "Block": "block", "Ripple": "ripple", "Carta": "carta", "Gusto": "gusto",
    "Addepar": "addepar1", "Robinhood": "robinhood", "SoFi": "sofi", "Mercury": "mercury",
    "Coinbase": "coinbase", "Affirm": "affirm", "Betterment": "betterment",
    "Rent the Runway": "renttherunway",
    "Bessemer Venture Partners": "bessemerventurepartners", "Battery Ventures": "batteryventures",
    # Los Angeles wave (2026-10-23). IB: Lincoln, B. Riley. Fashion (Product/GTM
    # rule): FIGS ("figs15"), ANINE BING, GOAT, Reformation. David Zwirner is a
    # gallery and takes the auction-house title rule.
    "Lincoln International": "lincolninternational", "B. Riley Securities": "brileysecurities",
    "FIGS": "figs15", "ANINE BING": "aninebing", "GOAT": "goatgroup", "Reformation": "reformation",
    "David Zwirner": "davidzwirnergallery",
    # Bay Area wave (2026-10-23): fintech and fashion, Product/GTM rule.
    # Names match Tech Watch's own entries so it doesn't scan them twice.
    "Upstart": "upstart", "Bill.com": "billcom", "Stitch Fix": "stitchfix",
}
ASHBY = {        # firm -> job board name (api.ashbyhq.com/posting-api/job-board/<name>)
    "Insight Partners": "insight-partners",          # slug is hyphenated (was "insightpartners" = empty)
    "Ramp": "ramp", "Plaid": "plaid", "Rogo": "rogo",
    "Bastion": "bastion",                            # stablecoin infra (jobs.ashbyhq.com/bastion)
    # 2026-10-22: fintech (Product/GTM) and venture firms (VC_FIRMS)
    "Paxos": "paxos", "Column": "column", "Kalshi": "kalshi", "Polymarket": "polymarket",
    "Sequoia Capital": "sequoia", "Lightspeed": "lightspeed", "8VC": "8vc",
    "Y Combinator": "ycombinator",
    # 2026-10-23 (Bay Area fintech, Product/GTM)
    "Kraken": "kraken.com", "Marqeta": "marqeta-inc",
}
LEVER = {        # firm -> slug  (api.lever.co/v0/postings/<slug>)
    "Wealthfront": "wealthfront", "Anchorage Digital": "anchorage",   # 2026-10-23, Product/GTM
}
JAZZHR = {       # firm -> subdomain  (<sub>.applytojob.com/apply, server-rendered list)
    "Union Square Advisors": "unionsquareadvisors",   # SF tech M&A boutique (its Lever board is gone)
}
OLEEO = {        # firm -> (host, [(appcentre, brand, vacancy board), …])  Oleeo / tal.net
    # Each board has an Atom feed (title, link, publish date). L.E.K.'s feed
    # also names the location; Evercore's and Jefferies' don't, so their
    # detail pages are read, for titles that pass the filter only.
    "Evercore": ("evercore.tal.net", [("appcentre-1", 5, 2),     # Students and Graduates
                                      ("appcentre-1", 5, 3)]),   # Experienced Hires
    # Jefferies' Experienced board is behind a bot check ("Quick Check Needed");
    # only the Campus board's feed is open.
    "Jefferies": ("jefferies.tal.net", [("appcentre-ext", 4, 2)]),
    "L.E.K. Consulting": ("lek.tal.net", [("appcentre-2", 2, 3)]),   # Current Openings - Americas
}
JIBE = {         # firm -> careers host  (https://<host>/api/jobs — Jibe/iCIMS front)
    "ZS Associates": "jobs.zs.com",                 # 275 postings, paginated 10/page
    "Susquehanna International Group": "careers.sig.com",  # trading firm; 265 postings
    "Moncler": "jobs.monclergroup.com",             # Moncler + Stone Island, global (~210)
}
PINPOINT = {     # firm -> careers host  (https://<host>/postings.json — Pinpoint ATS)
    "CIL Management Consultants": "careers.cil.com", # small board; Analyst NY/Chicago
    "Skims": "skims.pinpointhq.com",                 # LA fashion (2026-10-23); careers page is a CareerPuck front
}
ORACLE = {       # firm -> (host, siteNumber, siteName)  Oracle Fusion Recruiting (CE)
    # Public REST at /hcmRestApi/resources/latest/recruitingCEJobRequisitions.
    # siteNumber (CX_n) selects the career site; siteName builds the public URL.
    "Lazard": ("icbpjb.fa.ocs.oraclecloud.com", "CX_1", "LazardProfessionalCareers"),
    "Cantor Fitzgerald": ("hdow.fa.us6.oraclecloud.com", "CX_1003", "CX_1003"),  # 85 reqs
    # JPMorgan runs the same Oracle Fusion CE product (added 2026-09-18). ~7,400
    # reqs globally; fetch_oracle's 5000 offset ceiling still covers the whole
    # <=30-day window (by offset ~4800 postings are already >40 days old).
    "JPMorgan Chase": ("jpmc.fa.oraclecloud.com", "CX_1001", "CX_1001"),
}
ICIMS = {        # firm -> host, or a list of hosts  (careers-<x>.icims.com; server-rendered JobCardItems)
    "Stifel": "careers-stifel.icims.com",            # also carries KBW (Stifel co.)
    "TCW Group": "careers-tcw.icims.com",            # LA bond manager (2026-10-23)
    # Bay Area wave (2026-10-23): these firms split roles across portals.
    "Vista Equity Partners": ["careers-vistaequitypartners.icims.com",    # firm roles
                              "careers2-vistaequitypartners.icims.com",   # Vista Value Creation
                              "careers3-vistaequitypartners.icims.com"],  # PE Associate program
    "Analysis Group": ["careers-analysisgroup.icims.com",                 # Analyst / Associate track
                       "professionalcareers-analysisgroup.icims.com"],
    "Cornerstone Research": ["ug-chire.icims.com", "grad-chire.icims.com", "exp-chire.icims.com"],
}
HRMDIRECT = {    # firm -> host  (ClearCompany/HRM Direct; opco.hrmdirect.com/employment)
    "Oppenheimer & Co.": "opco.hrmdirect.com",       # filter by &city=; NY 26 / Chi / SF
}
PAGEUP = {       # firm -> (host, locale)  PageUp People (server-rendered SearchJobs)
    "Macquarie Group": ("recruitment.macquarie.com", "en_US"),  # ~588 reqs, 9/page
}
WORKDAY = {      # firm -> (tenant, datacenter, site)
    "Blackstone":               ("blackstone", "wd1", "Blackstone_Careers"),
    "Apollo Global Management": ("athene",     "wd5", "Apollo_Careers"),
    "Blue Owl Capital":         ("blueowl",    "wd1", "blueowl"),
    "Ares Management":          ("aresmgmt",   "wd1", "External"),
    "Morgan Stanley":           ("ms",         "wd5", "External"),
    "Houlihan Lokey":           ("hl",         "wd1", "Lateral"),
    "Wells Fargo":              ("wf",         "wd1", "WellsFargoJobs"),
    "Moelis & Company":         ("moelis",     "wd1", "Experienced-Hires"),
    "Brookfield Asset Management":("brookfield","wd5", "brookfield"),
    "Oaktree Capital Management":("oaktree",   "wd1", "Oaktree"),
    "Neuberger Berman":         ("nb",         "wd1", "NBCareers"),
    "Deutsche Bank":            ("db",         "wd3", "DBWebsite"),
    "Bank of America":          ("ghr",        "wd1", "Lateral-US"),
    "PGIM":                     ("pru",        "wd5", "PGIM_Careers"),
    "Invesco":                  ("invesco",    "wd1", "IVZ"),
    "Wellington Management":    ("wellington", "wd5", "External"),
    "Guggenheim Securities":    ("guggenheiminvestment", "wd5", "External"),
    "State Street":             ("statestreet","wd1", "Global"),
    "Baird":                    ("baird",      "wd1", "Careers"),
    "BMO":                      ("bmo",        "wd3", "External"),
    "TD Bank":                  ("td",         "wd3", "TD_Bank_Careers"),
    "CIBC":                     ("cibc",       "wd3", "search"),
    "Capital One":              ("capitalone", "wd12","Capital_One"),
    "U.S. Bancorp":             ("usbank",     "wd1", "US_Bank_Careers"),
    "KeyBank":                  ("keybank",    "wd5", "External_Career_Site"),
    "Mizuho":                   ("mizuho",     "wd1", "mizuhoamericas"),   # added 2026-09-24
    "MUFG":                     ("mufgub",     "wd3", "MUFG-Careers"),     # added 2026-10-22
    "Chanel":                   ("cc",         "wd3", "ChanelCareers"),    # fashion, Product/GTM (2026-10-22)
    # Los Angeles asset managers (2026-10-23). PIMCO's careers page is behind
    # Akamai, but its Workday board answers the public CXS API like any other.
    "Capital Group":            ("capgroup",   "wd1", "capitalgroupcareers"),
    "PIMCO":                    ("pimco",      "wd1", "pimco-careers"),    # Newport Beach HQ
    "LPL Financial":            ("lplfinancial","wd1", "External"),        # San Diego HQ (2026-10-23)
    # Green-priority PE firms (added 2026-09-17) — tenant/site read off the live
    # careers redirect and confirmed against the wd/cxs endpoint.
    "Carlyle":                  ("carlyle",    "wd1", "Carlyle"),        # 79 reqs
    "Ardian":                   ("ardian",     "wd103", "ArdianCareers"),# 74 reqs
    # Yellow-priority batch (added 2026-09-17).
    "AllianceBernstein":        ("abglobal",   "wd1", "alliancebernsteincareers"),
    "Hamilton Lane":            ("hamiltonlane","wd108", "search"),
    "Piper Sandler":            ("pipersandler","wd501", "Piper_Sandler_Careers"),  # 57
    # Moved off dead Greenhouse boards to their real Workday tenants (2026-09-18).
    "Sixth Street":             ("sixthstreet", "wd1", "SixthStreetCareers"),  # 15 reqs
    "PJT Partners":             ("pjtpartners", "wd1", "Careers"),             # 52 reqs
    # Fashion (added 2026-09-30) — narrowed server-side by WORKDAY_FACETS.
    "Richemont":                ("richemont",  "wd3", "Richemont"),     # Cartier, VC&A, IWC…
    "Tapestry":                 ("tapestry",   "wd108", "Tapestry_Careers"),  # Coach, Kate Spade
    "Christie's":               ("christies",  "wd3", "Christies_Careers"),   # auction house, ~30 global
    # Bay Area wave (2026-10-23). Visa/LendingClub: fintech; Gap/Levi's:
    # fashion (both Product/GTM); BRG: consulting; Bain Capital: PE.
    "Visa":                     ("visa",       "wd5", "Visa"),           # ~830 global; Foster City HQ
    "LendingClub":              ("lendingclub","wd1", "External"),
    "Gap Inc.":                 ("gapinc",     "wd1", "GAPINC"),         # corporate site; HQ "SF - 2 Folsom"
    "Levi Strauss & Co.":       ("levistraussandco", "wd5", "External"), # narrowed by WORKDAY_FACETS
    "Berkeley Research Group":  ("thinkbrg",   "wd5", "BRG_External_Career_Site"),
    "Bain Capital":             ("baincapital","wd1", "External_Public"),
    # Best-effort tenant/site slugs from public careers URLs — a wrong site just
    # logs an error for that firm and skips it; correct it from the run output.
    # Still to map (custom / not-yet-found ATS): Rothschild, Nomura, UBS, BNP,
    #   SocGen, HPS. (JPMorgan -> Oracle CE above; RBC -> Phenom;
    #   Evercore, Jefferies -> OLEEO; Centerview has no board, only a
    #   reCAPTCHA-gated application form.)
}

# Workday `appliedFacets` for tenants too big to page whole. Workday stops at
# 2000 results (Tapestry reports exactly 2000, mostly US stores), so these
# narrow server-side to the country/states we keep; metro_of still applies.
WORKDAY_FACETS = {
    "Richemont": {"locationCountry": ["bc33aa3152ec42d4995f4791a106ed09"]},   # USA, ~230
    "Tapestry":  {"locationRegionStateProvince": [
        "9819bf0148e54f89adb255aa7bead635",    # New York
        "9b56fe16bdf74b2cbad8b644cdf6015a",    # New Jersey
        "ec3d210e4240442e99a28fa70419aec5",    # California
        "d8bb292ed9fe44a2899a990ad569538c"]},  # Illinois
    # Levi's board is ~1,400 roles, 1,240 of them in stores worldwide; the same
    # four states (Workday's region ids are shared across tenants) leave ~280.
    "Levi Strauss & Co.": {"Location_Region_State_Province": [
        "9819bf0148e54f89adb255aa7bead635", "9b56fe16bdf74b2cbad8b644cdf6015a",
        "ec3d210e4240442e99a28fa70419aec5", "d8bb292ed9fe44a2899a990ad569538c"]},
}
# Workday lists a multi-office role as "2 Locations", which metro_of can't place.
# For these firms the job's detail page is read for its real offices (LPL posts
# most corporate roles as San Diego + Fort Mill + Tempe/Austin). Only rows that
# pass title_ok are looked up, so it costs a handful of requests.
WORKDAY_EXPAND_LOCATIONS = {"LPL Financial"}
_WD_MULTI_LOC_RE = re.compile(r"^\d+ Locations$")

# ---------------------------------------------------------------- filters
METROS = {
    # City-name substrings. NY's state-code is handled separately by _NY_STATE_RE
    # below — a bare "manhattan"/", ny" substring wrongly matched Manhattan, KS
    # ("US-KS-Manhattan") and missed "NY, United States", so the standalone-token
    # regex replaces both.
    "NY + Jersey City": ["new york", "jersey city", "nyc"],
    # Silicon Valley / East Bay added 2026-10-23. Names shared with places
    # elsewhere (Oakland NJ, Berkeley Heights NJ, San José Costa Rica…) are in
    # _BAY_AMBIG_RE below instead and need a California marker.
    "SF / Bay Area":    ["san francisco", "bay area", "palo alto", "menlo park",
                         "mountain view", "san mateo", "redwood city",
                         "cupertino", "emeryville", "foster city"],
    "Chicago":          ["chicago", "illinois"],
    # Los Angeles (added 2026-10-23) includes Orange County (Newport Beach,
    # Irvine, Costa Mesa) so PIMCO and the other OC firms count. Only names
    # that exist nowhere else are plain substrings; Glendale (AZ), Pasadena
    # (TX), Burbank (IL), Long Beach (NY) and Irvine (Scotland) must sit next
    # to a California marker, see _LA_GUARDED_RE.
    "Los Angeles":      ["los angeles", "santa monica", "beverly hills", "century city",
                         "culver city", "el segundo", "west hollywood", "marina del rey",
                         "newport beach", "costa mesa"],
    # San Diego (added 2026-10-23). Carlsbad and Del Mar are matched by
    # _SD_AMBIG_RE below, not here: "carlsbad" alone hits Carlsbad, NM and
    # Karlovy Vary (Carlsbad, CZ), and "del mar" hits Viña del Mar, Chile.
    # "sorrento valley" is the full name, since a bare "sorrento" is Italy.
    "San Diego":        ["san diego", "la jolla", "sorrento valley"],
}
# "Glendale, CA", "Pasadena, California", "US-CA-Irvine", "CA - Burbank".
_LA_GUARDED = r"(?:glendale|pasadena|burbank|long beach|irvine)"
_LA_GUARDED_RE = re.compile(rf"\b{_LA_GUARDED}\b[\s,\-]*(?:ca|calif\.?|california)\b"
                            rf"|\b(?:ca|california)\b[\s,\-]*{_LA_GUARDED}\b", re.I)
# Carlsbad / Del Mar count as San Diego only when nothing places them elsewhere.
_SD_AMBIG_RE = re.compile(r'\b(?:carlsbad|del mar)\b', re.I)
_NOT_SD_RE = re.compile(r'new mexico|\bnm\b|vi[ñn]a del mar|chile|czech|karlovy', re.I)
# Standalone "IL" state code, same idea as _NY_STATE_RE: a bare ", il" substring
# matched "Paris, Ile-de-France" and filed Paris roles under Chicago.
_IL_STATE_RE = re.compile(r'\bil\b', re.I)
# Bay Area cities whose names also exist outside California: they count only
# when the string also says CA/California ("Oakland, NJ", "US-NJ-Oakland",
# "Berkeley Heights, NJ", "Berkeley Square, London", "CR - San Jose, Costa
# Rica" all stay out). "SF" alone is Gap's HQ label ("SF - 2 Folsom").
_BAY_AMBIG_RE = re.compile(r"\b(?:san jos[eé]|santa clara|sunnyvale|oakland|berkeley|burlingame"
                           r"|san carlos)\b(?!\s+(?:heights|square|springs|lake|county|park|township))", re.I)
_CA_STATE_RE = re.compile(r"\bca\b|california", re.I)
_SF_ABBR_RE = re.compile(r"\bsf\b", re.I)
BAY_AREA_CITIES = ("San Francisco", "Palo Alto", "Menlo Park", "Mountain View", "San Mateo",
                   "Redwood City", "San Jose", "Santa Clara", "Sunnyvale", "Cupertino", "Oakland",
                   "Emeryville", "Foster City", "Burlingame", "San Carlos", "Berkeley")


def bay_area_city(loc):
    return bool(_SF_ABBR_RE.search(loc) or (_BAY_AMBIG_RE.search(loc) and _CA_STATE_RE.search(loc)))
# Standalone "NY" state code — matches "New York, NY", "NY, United States" and
# ATS forms like "US-NY-New York", but never "Albany"/"Germany"/"Sunnyvale"
# (the \b boundaries require NY to stand alone between non-word chars).
_NY_STATE_RE = re.compile(r'\bny\b', re.I)
# "consultant" added 2026-09-17 so consulting firms' entry level (Analyst /
# Associate Consultant / Consultant) is captured; senior grades are still cut by
# EXCLUDE (principal/director/…). Banks rarely title junior roles "consultant".
TITLES         = ["analyst", "associate", "consultant"]
TITLES_TRADING = TITLES + ["trader", "trading", "quantitative researcher",
                           "quant researcher", "graduate", "new grad"]
TRADING_FIRMS  = {"Jane Street", "DRW", "IMC Trading", "Virtu Financial",
                  "Optiver", "Citadel Securities", "Susquehanna International Group"}
EXCLUDE = ["intern", "internship", "summer", "vice president", " vp ", " vp,",
           "director", "managing director", " md,", "principal", "head of",
           "co-op", "co op",
           "principle"]   # misspelt "Principal" (Intuit's "Principle Financial Analyst")
# Part-time roles (e.g. JPMorgan's "Part Time (30 Hours) Associate Banker"
# branch postings). "PT" only as a standalone token so it never hits "Opt…".
# "Hours" catches the hour-scheduled branch roles that don't say part time
# ("Associate Banker, 30 Hours, …", TD's "(20 Hours Weekly)").
_PART_TIME_RE = re.compile(r'part[\s-]?time|\bpt\b|\bhours\b', re.I)
# VP-grade (VP, AVP, SVP, SAVP, EVP — incl. "VP/Associate" combos) and "Sr"/
# "Sr." titles. EXCLUDE's " vp " substring missed "-VP", "VP/…" and AVP/SVP.
_SENIOR_RE = re.compile(r'\b(?:a|s|sa|e)?vp\b|\bsr\b|\bsenior\b', re.I)
_VP_RE = re.compile(r'\b(?:a|s|sa|e)?vp\b', re.I)
_SR_RE = re.compile(r'\bsr\b|\bsenior\b', re.I)

STATE_FILE = ".street_watch_state.json"
# State-file key: America/New_York date of the last delivered newsletter.
# (Was "__newsletter_sent__" holding a UTC date: a backup cron GitHub started at
# 7-11pm ET was already "tomorrow" in UTC, so it mailed at night and the real
# 07:30 ET run then skipped — Dec 2026. New key so old UTC values can't block.)
NEWSLETTER_SENT_KEY = "__newsletter_sent_et__"
NEWSLETTER_WINDOW_ET = (7, 12)   # only mail between 07:00 and 11:59 ET (trigger: 07:30)


def _now_et():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:   # no tz database (e.g. Windows without tzdata): EST
        return datetime.now(timezone(timedelta(hours=-5)))


def newsletter_skip_reason(state, now=None):
    """Why this run must NOT mail (None = go ahead). Mails once per ET day and
    only in the morning window, so GitHub's late-running backup crons refresh
    the board without sending a night-time email. NEWSLETTER_FORCE=1 overrides."""
    if os.getenv("NEWSLETTER_FORCE", "") in ("1", "true", "yes"):
        return None
    now = now or _now_et()
    day = now.strftime("%Y-%m-%d")
    if state.get(NEWSLETTER_SENT_KEY) == day:
        return f"already sent today ({day} ET)"
    lo, hi = NEWSLETTER_WINDOW_ET
    if not (lo <= now.hour < hi):
        return f"outside the {lo:02d}:00-{hi:02d}:00 ET send window (now {now:%H:%M} ET)"
    return None


def mark_newsletter_sent(state, now=None):
    state[NEWSLETTER_SENT_KEY] = (now or _now_et()).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- fetchers
def _posted(val):
    """Normalize an ISO timestamp to a YYYY-MM-DD date string, else None.
    (Supabase `posted_date` is a DATE column; nulls are fine.)"""
    if not val or not isinstance(val, str) or len(val) < 10:
        return None
    d = val[:10]
    return d if d[:4].isdigit() and d[4] == "-" else None


_WD_POSTED_RE = re.compile(r'posted\s+(\d+)\s*\+?\s*day', re.I)


def _workday_posted(posted_on):
    """Turn Workday's relative `postedOn` label into an approximate YYYY-MM-DD.
    The CXS list payload never carries an absolute date — only a relative string,
    and only on tenants configured to expose it (MS does; Blackstone omits it):
      "Posted Today" / "Posted Yesterday" / "Posted N Days Ago" /
      "Posted 30+ Days Ago"  — its only bucketed form; everything 0-29 is exact.
    Map Today->0, Yesterday->1, "N Days"->N, and "30+"->31 so anything Workday has
    collapsed into 30+ lands just over the 30-day line and gets aged out. Tenants
    that omit `postedOn` yield None -> row kept (undated), exactly as before."""
    if not posted_on:
        return None
    s = posted_on.strip().lower()
    if "today" in s:
        days = 0
    elif "yesterday" in s:
        days = 1
    else:
        m = _WD_POSTED_RE.search(s)
        if not m:
            return None
        days = int(m.group(1)) + (1 if "+" in s else 0)  # "30+" -> at least 31
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


def fetch_greenhouse(firm, token):
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT); r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  ! greenhouse {firm}: {e}", file=sys.stderr); return []
    out = []
    for j in data.get("jobs", []):
        out.append(dict(firm=firm, id=f"gh-{token}-{j.get('id')}",
                        title=(j.get("title") or "").strip(),
                        location=(j.get("location", {}) or {}).get("name", "").strip(),
                        url=j.get("absolute_url", ""), source="greenhouse",
                        posted_date=_posted(j.get("first_published"))))
    return out


def fetch_ashby(firm, name):
    url = f"https://api.ashbyhq.com/posting-api/job-board/{name}?includeCompensation=false"
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT); r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  ! ashby {firm}: {e}", file=sys.stderr); return []
    out = []
    for j in data.get("jobs", []):
        out.append(dict(firm=firm, id=f"ashby-{name}-{j.get('id')}",
                        title=(j.get("title") or "").strip(),
                        location=(j.get("location") or "").strip(),
                        url=j.get("jobUrl") or j.get("applyUrl", ""), source="ashby",
                        posted_date=_posted(j.get("publishedAt"))))
    return out


def fetch_jibe(firm, host):
    """Jibe/iCIMS-fronted careers sites (e.g. ZS at jobs.zs.com). The board serves
    a clean paginated JSON API at /api/jobs; each row's fields live under `data`,
    with `full_location` a "City, State; City, State" string and a `posted_date`
    ISO timestamp. Public job URL is https://<host>/jobs/<slug>. Pages 10 at a
    time until `totalCount` is reached (guarded so a bad payload can't loop)."""
    base = f"https://{host}/api/jobs"
    out, page, total = [], 1, None
    try:
        while page <= 200:  # hard ceiling; ZS is ~28 pages
            params = {"page": page, "sortBy": "relevance",
                      "descending": "false", "internal": "false"}
            r = requests.get(base, headers=UA, params=params, timeout=TIMEOUT)
            r.raise_for_status()
            data = r.json()
            if total is None:
                total = data.get("totalCount") or data.get("count") or 0
            rows = data.get("jobs", []) or []
            if not rows:
                break
            for row in rows:
                d = row.get("data", row) or {}
                slug = str(d.get("slug") or d.get("req_id") or "")
                loc = (d.get("full_location") or d.get("location_name")
                       or ", ".join(x for x in [d.get("city"), d.get("state"),
                                                d.get("country")] if x)).strip()
                out.append(dict(firm=firm, id=f"jibe-{host}-{slug}",
                                title=(d.get("title") or "").strip(),
                                location=loc,
                                url=f"https://{host}/jobs/{slug}", source="jibe",
                                posted_date=_posted(d.get("posted_date"))))
            page += 1
            if total and page * 10 > total + 10:  # covered the reported total
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! jibe {firm}: {e}", file=sys.stderr)
    return out


def fetch_pinpoint(firm, host):
    """Pinpoint ATS boards (e.g. CIL at careers.cil.com). GET /postings.json
    returns every live posting in one shot under `data`; `location` is a nested
    object (name/city/province) and `url` is the public posting URL. Pinpoint's
    list payload carries no reliable post date, so posted_date is left null (the
    row is kept — same treatment as Workday/Radancy)."""
    out = []
    try:
        r = requests.get(f"https://{host}/postings.json", headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        for p in (r.json() or {}).get("data", []) or []:
            loc = p.get("location") or {}
            loc_str = ", ".join(x for x in [loc.get("name") or loc.get("city"),
                                            loc.get("province")] if x).strip(", ")
            url = p.get("url") or p.get("path") or ""
            slug = url.rstrip("/").rsplit("/", 1)[-1] or str(p.get("id"))
            out.append(dict(firm=firm, id=f"pinpoint-{slug}",
                            title=(p.get("title") or "").strip(),
                            location=loc_str, url=url, source="pinpoint",
                            posted_date=None))
    except Exception as e:
        print(f"  ! pinpoint {firm}: {e}", file=sys.stderr)
    return out


def fetch_oracle(firm, host, site_number, site_name):
    """Oracle Fusion Recruiting (Candidate Experience) — e.g. Lazard. The public
    REST endpoint recruitingCEJobRequisitions returns clean JSON: reqs live under
    items[0].requisitionList with Title / PrimaryLocation / PostedDate / Id, and
    items[0].TotalJobsCount gives the count. Paged by limit/offset. Public URL is
    /hcmUI/CandidateExperience/en/sites/<siteName>/job/<Id>."""
    api = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions")
    LIMIT = 200
    out, offset, total = [], 0, None
    try:
        while offset < 5000:  # hard ceiling
            finder = (f"findReqs;siteNumber={site_number},limit={LIMIT},"
                      f"offset={offset},sortBy=POSTING_DATES_DESC")
            params = {"onlyData": "true",
                      "expand": "requisitionList.secondaryLocations,flexFieldsFacet.values",
                      "finder": finder}
            r = requests.get(api, headers={**UA, "Accept": "application/json"},
                             params=params, timeout=TIMEOUT)
            r.raise_for_status()
            block = (r.json().get("items") or [{}])[0]
            if total is None:
                total = block.get("TotalJobsCount", 0)
            reqs = block.get("requisitionList") or []
            if not reqs:
                break
            for q in reqs:
                rid = q.get("Id")
                out.append(dict(firm=firm, id=f"oracle-{host}-{rid}",
                                title=(q.get("Title") or "").strip(),
                                location=(q.get("PrimaryLocation") or "").strip(),
                                url=(f"https://{host}/hcmUI/CandidateExperience/en/"
                                     f"sites/{site_name}/job/{rid}"),
                                source="oracle",
                                posted_date=_posted(q.get("PostedDate"))))
            offset += LIMIT
            if total and offset >= total:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! oracle {firm}: {e}", file=sys.stderr)
    return out


def fetch_hrmdirect(firm, host):
    """HRM Direct / ClearCompany boards (e.g. Oppenheimer). The list view carries
    no structured location, but ?city=<name> returns only that city's jobs — so we
    query each target city and tag the row with it. Server-rendered HTML (latin-1),
    no bot gate; list has no post date, so posted_date is left null (row kept)."""
    import html as _html
    base = f"https://{host}/employment/job-openings.php"
    item_re = re.compile(r'jobListTitle[^>]*>\s*<a\s+href="([^"]*req=(\d+)[^"]*)"[^>]*>'
                         r'(.*?)</a>', re.S)
    out, seen = [], set()
    # cities map onto the METROS keys the downstream filter understands; Bay
    # Area rows are tagged ", CA" so the shared names (Oakland, Berkeley…) count
    for city in ("New York", "Jersey City", "Chicago") + BAY_AREA_CITIES + ("Los Angeles", "San Diego"):
        label = f"{city}, CA" if city in BAY_AREA_CITIES else city
        try:
            r = requests.get(base, headers=UA,
                             params={"search": "true", "city": city}, timeout=TIMEOUT)
            r.encoding = "latin-1"
            for href, req, title in item_re.findall(r.text):
                if req in seen:
                    continue
                seen.add(req)
                title = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", title))).strip()
                out.append(dict(firm=firm, id=f"hrm-{req}", title=title,
                                location=label,
                                url=f"https://{host}/employment/job-opening.php?req={req}",
                                source="hrmdirect", posted_date=None))
        except Exception as e:
            print(f"  ! hrmdirect {firm} ({city}): {e}", file=sys.stderr)
    return out


_PAGEUP_CARD = re.compile(
    r'article__header__text__title[^>]*>\s*<a[^>]*href="([^"]*JobDetail\?jobId=(\d+))"'
    r'[^>]*>(.*?)</a>(.*?)(?=article__header__text__title|$)', re.S)
_PAGEUP_LOC = re.compile(r'icon-location\.svg[\s\S]*?<p>\s*(.*?)\s*</p>', re.S)
_PAGEUP_DATE = re.compile(r'(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})')


def fetch_pageup(firm, host, locale="en_US"):
    """PageUp People boards (e.g. Macquarie). SearchJobs is server-rendered HTML,
    fixed at 9 cards/page and paged by jobOffset; free-text search is ignored, so
    we page the whole board and let the metro/title filters cut it down. Each card
    yields title, jobId, office location, and a 'DD Mon YYYY' date."""
    import html as _html
    base = f"https://{host}/{locale}/careers/SearchJobs/"
    out, offset, total = [], 0, None
    try:
        while offset < 3000:  # hard ceiling (~330 pages)
            r = requests.get(base, headers={**UA, "X-Requested-With": "XMLHttpRequest"},
                             params={"jobRecordsPerPage": 9, "jobOffset": offset},
                             timeout=TIMEOUT)
            r.raise_for_status()
            html_txt = r.text
            if total is None:
                m = re.search(r'([\d,]+)\s+results', html_txt)
                total = int(m.group(1).replace(",", "")) if m else 0
            cards = _PAGEUP_CARD.findall(html_txt)
            if not cards:
                break
            for href, jid, title, tail in cards:
                lm = _PAGEUP_LOC.search(tail)
                loc = _html.unescape(re.sub(r"<[^>]+>", "", lm.group(1))).strip() if lm else ""
                dm = _PAGEUP_DATE.search(tail)
                posted = None
                if dm:
                    try:
                        posted = datetime.strptime(dm.group(1), "%d %b %Y").strftime("%Y-%m-%d")
                    except Exception:
                        posted = None
                title = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", title))).strip()
                out.append(dict(firm=firm, id=f"pageup-{host}-{jid}", title=title,
                                location=loc,
                                url=f"https://{host}/{locale}/careers/JobDetail?jobId={jid}",
                                source="pageup", posted_date=posted))
            offset += 9
            if total and offset >= total:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! pageup {firm}: {e}", file=sys.stderr)
    return out


_ICIMS_ITEM = re.compile(r'iCIMS_JobCardItem(.*?)(?=iCIMS_JobCardItem|</ul>)', re.S)
# "Location" (Stifel) or "Job Locations" (TCW) label
_ICIMS_LOC = re.compile(r'Locations?</span>\s*<span[^>]*>\s*(.*?)\s*</span>', re.S)
_ICIMS_ANCHOR = re.compile(r'href="([^"]*/jobs/(\d+)/[^"]*)"[^>]*class="iCIMS_Anchor"', re.S)
_ICIMS_TITLE = re.compile(r'<h3[^>]*>\s*(.*?)\s*</h3>', re.S)


def fetch_icims(firm, hosts):
    """iCIMS career portals (e.g. Stifel, which also carries KBW). The in-iframe
    search page is server-rendered HTML: each `iCIMS_JobCardItem` holds a Location
    label + value, and an anchor (`iCIMS_Anchor`) whose <h3> is the title. Paged by
    `pr` (0-indexed, 50/page). No post date in the list, so posted_date is null.
    `hosts` is one portal or a list of them (Vista, Analysis Group…)."""
    if not isinstance(hosts, str):
        return [r for h in hosts for r in fetch_icims(firm, h)]
    import html as _html
    host = hosts
    base = f"https://{host}/jobs/search"
    out, page, seen = [], 0, set()
    try:
        while page < 40:  # hard ceiling (2000 reqs)
            r = requests.get(base, headers=UA,
                             params={"pr": page, "in_iframe": 1}, timeout=TIMEOUT)
            r.raise_for_status()
            items = _ICIMS_ITEM.findall(r.text)
            if not items:
                break
            added = 0
            for chunk in items:
                a = _ICIMS_ANCHOR.search(chunk)
                t = _ICIMS_TITLE.search(chunk)
                if not (a and t):
                    continue
                jid = a.group(2)
                if jid in seen:
                    continue
                seen.add(jid); added += 1
                lm = _ICIMS_LOC.search(chunk)
                loc = _html.unescape(re.sub(r"<[^>]+>", "", lm.group(1))).strip() if lm else ""
                title = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t.group(1)))).strip()
                url = _html.unescape(a.group(1)).split("?")[0]
                out.append(dict(firm=firm, id=f"icims-{host}-{jid}", title=title,
                                location=loc, url=url, source="icims",
                                posted_date=None))
            if added == 0:
                break
            page += 1
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! icims {firm}: {e}", file=sys.stderr)
    return out


def fetch_workday_site(firm, dc, tenant, site):
    """Workday tenants served on the shared myworkdaysite.com host (e.g. Perella
    Weinberg). Identical CXS protocol to fetch_workday, but the URL shape is
    https://<dc>.myworkdaysite.com/{wday/cxs|recruiting}/<tenant>/<site>."""
    host = f"https://{dc}.myworkdaysite.com"
    base = f"{host}/wday/cxs/{tenant}/{site}/jobs"
    LIMIT = 20
    out, offset, total = [], 0, None
    try:
        while True:
            body = {"appliedFacets": {}, "limit": LIMIT, "offset": offset, "searchText": ""}
            r = requests.post(base, headers={**UA, "Content-Type": "application/json"},
                              json=body, timeout=TIMEOUT); r.raise_for_status()
            data = r.json()
            posts = data.get("jobPostings", [])
            if total is None:
                total = data.get("total", 0)
            if not posts:
                break
            for p in posts:
                path = p.get("externalPath", "")
                out.append(dict(firm=firm, id=f"wds-{tenant}-{site}-{path}",
                                title=(p.get("title") or "").strip(),
                                location=(p.get("locationsText") or "").strip(),
                                url=f"{host}/recruiting/{tenant}/{site}{path}",
                                source="workday",
                                posted_date=_workday_posted(p.get("postedOn"))))
            offset += LIMIT
            if offset >= total or len(posts) < LIMIT:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! workday-site {firm}: {e}", file=sys.stderr)
        mark_failed(firm)
    return out


def _retry_after(r, default):
    """Seconds a 429 asks us to wait (Retry-After), capped at 60; else `default`."""
    try:
        return min(60, max(1, int(r.headers.get("Retry-After", ""))))
    except ValueError:
        return default


def fetch_workday(firm, tenant, dc, site, search_text="", relevant=None, facets=None,
                  expand_locations=False):
    """`search_text` narrows the board server-side (Tech Watch passes "data
    engineer"). Workday's search is fuzzy and relevance-sorted, so it can match
    most of a big tenant; with `relevant` (title -> bool) paging stops after
    RELEVANT_MISS pages in a row with no relevant title. (It used to stop at the
    first such page, but the ranking scatters matches: Visa's first 20 results
    had none of its ~20 data engineer roles, Mastercard's ran to row 380.)
    `expand_locations`: see WORKDAY_EXPAND_LOCATIONS."""
    base = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    host = f"https://{tenant}.{dc}.myworkdayjobs.com"
    LIMIT, RELEVANT_MISS = 20, 4
    out, offset, total, misses = [], 0, None, 0
    try:
        while True:
            body = {"appliedFacets": facets or {}, "limit": LIMIT, "offset": offset, "searchText": search_text}
            for attempt in range(4):     # Workday rate-limits bursts (Salesforce, NVIDIA 429s)
                r = requests.post(base, headers={**UA, "Content-Type": "application/json"},
                                  json=body, timeout=TIMEOUT)
                if r.status_code != 429 or attempt == 3:
                    break
                time.sleep(_retry_after(r, 5 * (attempt + 1)))
            r.raise_for_status()
            data = r.json()
            posts = data.get("jobPostings", [])
            # Workday only reports the real `total` on the first page; later pages
            # return total=0. Capture it once and page against that fixed value.
            if total is None:
                total = data.get("total", 0)
            if not posts:
                break
            for p in posts:
                path = p.get("externalPath", "")
                out.append(dict(firm=firm,
                                id=f"wd-{tenant}-{site}-{path}",
                                title=(p.get("title") or "").strip(),
                                location=(p.get("locationsText") or "").strip(),
                                # public URL needs the site segment; host+path alone 404s
                                url=f"{host}/{site}{path}", source="workday",
                                # Workday exposes only a relative `postedOn` label on
                                # tenants configured for it; parse it to an approx date
                                # (None when the tenant omits it — row kept as before).
                                posted_date=_workday_posted(p.get("postedOn"))))
            offset += LIMIT
            if relevant:
                misses = 0 if any(relevant(p.get("title") or "") for p in posts) else misses + 1
                if misses >= RELEVANT_MISS:
                    break
            # Stop when we've reached the first-page total, or the page came back
            # short (last page) — a belt-and-suspenders guard if `total` is wrong.
            if offset >= total or len(posts) < LIMIT:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! workday {firm}: {e}", file=sys.stderr)
        mark_failed(firm)
    if expand_locations:
        for row in out:
            if not _WD_MULTI_LOC_RE.match(row["location"]) or not title_ok(firm, row["title"]):
                continue
            try:
                r = requests.get(f"{host}/wday/cxs/{tenant}/{site}{row['url'].split(site, 1)[1]}",
                                 headers=UA, timeout=TIMEOUT)
                r.raise_for_status()
                info = r.json().get("jobPostingInfo") or {}
                locs = [info.get("location")] + (info.get("additionalLocations") or [])
                row["location"] = "; ".join(x for x in locs if x) or row["location"]
            except Exception as e:
                print(f"  ! workday {firm} locations: {e}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- Goldman Sachs (higher.gs)
# Goldman runs its careers site (higher.gs.com) as a Next.js + Apollo app. The
# results page POSTs GraphQL op "GetRoles" to a separate gateway host (NOT
# higher.gs.com/graphql, which 404s). Confirmed 2026-09-23 from the live site:
#   • variables.searchQueryInput = {page:{pageSize,pageNumber}, sort, filters,
#     experiences, searchTerm}; pageSize must be < 500 (100 works). pageNumber is
#     0-BASED (starting at 1 silently skips the first page).
#   • Each item: roleId ("154399_GS_MID_CAREER"), jobTitle, corporateTitle
#     ("Analyst"/"Associate"/…), locations[{city,state,country,primary}], status.
#   • Public role URL is https://higher.gs.com/roles/<numeric prefix of roleId>.
# No posted date is exposed, so posted_date stays None (first_seen tracks age).
GS_GRAPHQL = "https://api-higher.gs.com/gateway/api/v1/graphql"
GS_ROLE_URL = "https://higher.gs.com/roles/{numeric_id}"
GS_GETROLES_QUERY = """
query GetRoles($searchQueryInput: RoleSearchQueryInput!) {
  roleSearch(searchQueryInput: $searchQueryInput) {
    totalCount
    items {
      roleId
      jobTitle
      corporateTitle
      status
      locations { primary state country city }
    }
  }
}
""".strip()


def fetch_goldman(firm="Goldman Sachs", search_text="", page_size=100, max_pages=30):
    """Goldman Sachs via the higher.gs.com GraphQL gateway. Returns rows in the
    same shape as the other fetchers, or whatever it got so far on error."""
    import uuid
    headers = {**UA, "Content-Type": "application/json", "Accept": "*/*",
               "Origin": "https://higher.gs.com", "Referer": "https://higher.gs.com/",
               "x-higher-session-id": str(uuid.uuid4())}
    out, page = [], 0
    try:
        while page < max_pages:
            body = {"operationName": "GetRoles", "query": GS_GETROLES_QUERY,
                    "variables": {"searchQueryInput": {
                        "page": {"pageSize": page_size, "pageNumber": page},
                        "sort": {"sortStrategy": "RELEVANCE", "sortOrder": "DESC"},
                        "filters": [],
                        "experiences": ["EARLY_CAREER", "PROFESSIONAL"],
                        "searchTerm": search_text}}}
            r = requests.post(GS_GRAPHQL, json=body, timeout=TIMEOUT,
                              headers={**headers, "x-higher-request-id": str(uuid.uuid4())})
            r.raise_for_status()
            payload = r.json()
            if payload.get("errors"):
                print(f"  ! goldman GraphQL errors: {str(payload['errors'])[:160]}",
                      file=sys.stderr)
                break
            data = ((payload.get("data") or {}).get("roleSearch")) or {}
            roles = data.get("items") or []
            for role in roles:
                if role.get("status") not in (None, "POSTED"):
                    continue
                rid = str(role.get("roleId") or "")
                numeric = rid.split("_")[0]
                loc = role.get("locations") or []
                primary = next((l for l in loc if l.get("primary")), (loc[0] if loc else {}))
                loc_str = ", ".join(x for x in [primary.get("city"), primary.get("state"),
                                                primary.get("country")] if x)
                # corporateTitle carries the seniority ("Analyst"/"Associate"); fold it
                # into the title text so the level filter catches junior roles.
                title = (role.get("jobTitle") or "").strip()
                corp = (role.get("corporateTitle") or "").strip()
                out.append(dict(firm=firm, id=f"gs-{rid}",
                                title=f"{title} ({corp})" if corp and corp.lower() not in title.lower() else title,
                                location=loc_str,
                                url=GS_ROLE_URL.format(numeric_id=numeric),
                                source="goldman", posted_date=None))
            if len(roles) < page_size or (page + 1) * page_size >= (data.get("totalCount") or 0):
                break
            page += 1
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! goldman {firm}: {e}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- Citadel Securities
# Citadel Securities runs a WordPress careers site behind Cloudflare. The listing
# loads via admin-ajax (action=careers_listing_filter) and returns JSON whose
# `content` is an HTML fragment of cards. Plain requests get a Cloudflare "Just a
# moment" 403, so this fetcher uses `cloudscraper` (pip install cloudscraper) to
# solve the JS challenge. If cloudscraper isn't installed or the challenge can't
# be solved, it logs and returns [] (graceful) — nothing else breaks.
CS_AJAX = "https://www.citadelsecurities.com/wp-admin/admin-ajax.php"
CS_SECTIONS = "323,325,324,326"   # WP taxonomy IDs for the job categories (all)
# The fragment renders each card as an <a ...> whose attributes are split across
# lines, so match the whole card anchor first, then pull fields out of it.
CS_CARD_RE = re.compile(r'<a\b([^>]*?careers-listing-card[^>]*?)>(.*?)</a>', re.S)
CS_HREF_RE = re.compile(r'href="([^"]+)"')
CS_POS_RE = re.compile(r'data-position="([^"]*)"')
CS_LOC_RE = re.compile(r'careers-listing-card__location">\s*(.*?)\s*</div>', re.S)


def fetch_citadel(firm="Citadel Securities"):
    try:
        import cloudscraper
    except Exception:
        print("  ! citadel: cloudscraper not installed (pip install cloudscraper) — skipping",
              file=sys.stderr)
        return []
    import html as _html
    out = []
    try:
        s = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "desktop": True})
        body = {"action": "careers_listing_filter", "selected-job-sections": CS_SECTIONS,
                "current_page": "1", "per_page": "500", "sort_order": "DESC"}
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Referer": "https://www.citadelsecurities.com/careers/open-opportunities/"}
        r = s.post(CS_AJAX, headers=headers, data=body, timeout=45)
        r.raise_for_status()
        data = r.json()
        content = data.get("content", "") or ""
        for attrs, inner in CS_CARD_RE.findall(content):
            href = CS_HREF_RE.search(attrs)
            pos = CS_POS_RE.search(attrs)
            loc = CS_LOC_RE.search(inner)
            if not (href and pos):
                continue
            url = href.group(1).strip()
            title = _html.unescape(pos.group(1)).strip()
            loc_str = _html.unescape(re.sub(r"\s+", " ", loc.group(1))).strip() if loc else ""
            slug = url.rstrip("/").rsplit("/", 1)[-1]
            out.append(dict(firm=firm, id=f"cs-{slug}", title=title, location=loc_str,
                            url=url, source="citadel", posted_date=None))
    except Exception as e:
        print(f"  ! citadel {firm}: {e}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- Radancy/TMP
# Several banks run the Radancy ("TalentBrew") careers platform: the endpoint
# {host}/search-jobs/results returns JSON whose `results` is an HTML card
# fragment. The free-text Location param isn't honored, so we narrow by metro
# *keyword* and let the normal metro/title filters do the real work. Card themes
# differ between tenants (Citi uses sr-job-item, Barclays uses job-title--link),
# but all share a /job/ href, a data-job-id, and a "job-location" element — so
# one generic parser handles them. Plain requests work (no bot gate).
WORKDAY_SITE = {  # firm -> (dc, tenant, site)  Workday on the myworkdaysite.com host
    # Same CXS protocol as WORKDAY, but the URL shape is
    # https://<dc>.myworkdaysite.com/{wday/cxs|recruiting}/<tenant>/<site>.
    "Perella Weinberg Partners": ("wd1", "pwp", "PWP_Experienced_Opportunities"),
}
RADANCY_HEAD_RE = re.compile(r"<h[1-4][^>]*>(.*?)</h[1-4]>", re.S | re.I)
RADANCY = {              # firm -> host
    "Citi":       "jobs.citi.com",
    "Barclays":   "search.jobs.barclays",
    "ING":        "careers.ing.com",
    "BlackRock":  "careers.blackrock.com",   # yellow-tier; ~151 NY hits
    # Citizens' careers site looked Phenom at first glance but is actually Radancy
    # (/search-jobs/ + SetSearchRequestGeoLocation) — same platform as Citi et al.
    "Citizens Financial Group": "jobs.citizensbank.com",
    "Santander": "www.santandercareers.com",          # added 2026-10-22; ~100 US reqs
    "Intuit": "jobs.intuit.com",                      # 2026-10-23; Mountain View HQ, Product/GTM
}
PHENOM = {               # firm -> (host, country, lang)  Phenom People careers
    # Phenom serves job search from POST https://<host>/widgets with
    # ddoKey="refineSearch". No cookie/CSRF/tenant handshake is needed when the
    # POST goes to the firm's own careers host (tenant is keyed off Host); the
    # docs' "Tenant not identified" only happens on the generic /api/apps/* paths.
    # Response: {refineSearch:{totalHits, data:{jobs:[…]}}}; each job carries a
    # real ISO postedDate, so the 30-day filter applies. RBC/PNC/Truist/Regions
    # all front Workday underneath, so applyUrl is a myworkdayjobs deep link.
    "RBC Capital Markets":     ("jobs.rbc.com",       "ca", "en_ca"),
    "Truist Securities":       ("careers.truist.com", "us", "en_us"),
    "Regions Securities":      ("careers.regions.com","us", "en_us"),
    # FT's old Workday board (wd5/Primary-External-1) is dead (total=0); its live
    # listings are on Phenom at careers.franklintempleton.com (201 reqs).
    "Franklin Templeton":      ("careers.franklintempleton.com", "us", "en_us"),
    # Fashion, Product/GTM (added 2026-10-22). Saks Global = Saks, Neiman
    # Marcus and Bergdorf Goodman (careers site branded Exemplar Luxury Group).
    "PVH":                     ("careers.pvh.com", "us", "en_us"),
    "Saks Global":             ("careers.exemplarluxurygroup.com", "us", "en_us"),
    "The RealReal":            ("careers.therealreal.com", "us", "en_us"),   # 2026-10-23, Product/GTM
    # Oliver Wyman shares Marsh McLennan's global board (~1,900 roles across
    # Marsh, Mercer, Guy Carpenter); PHENOM_KEYWORDS narrows it to the firm.
    "Oliver Wyman":            ("careers.marsh.com", "global", "en_global"),
}
# Phenom keyword search for shared boards; rows are then kept only when the
# title names the firm (every Oliver Wyman title starts "Oliver Wyman –").
PHENOM_KEYWORDS = {"Oliver Wyman": "Oliver Wyman"}
EIGHTFOLD = {            # firm -> (host, domain, location query)  Eightfold AI careers
    # HSBC moved off its Avature board (mycareer.hsbc.com now only holds
    # pipeline/talent-pool cards) to Eightfold (2026-09-24). A "United States"
    # location query returns every US req (~60); metro_of narrows it down.
    "HSBC": ("portal.careers.hsbc.com", "hsbc.com", "United States"),
}
EIGHTFOLD_PCSX = {       # firm -> (host, domain, location)  Eightfold's newer "pcsx" search
    # /api/apply/v2/jobs answers 403 "Not authorized for PCSX" on these tenants;
    # /api/pcsx/search works once the careers page has set a session cookie.
    "Kering":       ("careers.kering.com",      "kering.com",      "United States"),  # ~200 US
    "Estée Lauder": ("careers.elcompanies.com", "elcompanies.com", "United States"),  # ~700 US
    "PayPal":       ("paypal.eightfold.ai",     "paypal.com",      "United States"),  # 2026-10-23; ~190 US
}
SUCCESSFACTORS = {       # firm -> host  SAP SuccessFactors Career Site Builder
    "Prada": "jobs.pradagroup.com",
    "Scotiabank": "jobs.scotiabank.com",             # added 2026-10-22; ~80 reqs in her metros
}
JOBVITE = {              # firm -> company slug  (jobs.jobvite.com/<slug>/jobs/viewall)
    "Fashionphile": "fashionphilecareers",           # added 2026-10-23; Carlsbad HQ, ~30 reqs
}
BAMBOOHR = {             # firm -> subdomain  (<sub>.bamboohr.com/careers/list)
    "Phillips": "phillipsauctioneers",               # auction house, ~10 global
    "Bonhams": "bonhams",                            # auction house, ~10 global
    "Doyle": "doyle",                                # NY auction house, small board
    "Hotchkis & Wiley": "hwcm",                      # LA value manager (2026-10-23)
}
PAYLOCITY = {            # firm -> company GUID  (recruiting.paylocity.com/recruiting/jobs/All/<guid>)
    "Freeman's | Hindman": "7f667f0a-f178-4020-a9dc-7979f0175f37",  # merged 2023; Chicago, Philly, NY…
}
# Heritage Auctions (Dallas) isn't wired: ha.com sits behind a DataDome bot
# check and no public ATS board was found (2026-10-01).
RADANCY_METRO_KW = (["new york", "jersey city", "chicago", "bay area"]
                    + [c.lower() for c in BAY_AREA_CITIES]   # Bay Area cities added 2026-10-23
                    + ["los angeles", "irvine", "newport beach", "san diego"])
# Radancy ships two card themes: a classic one (BlackRock/Barclays/ING) where the
# location + date <span>s sit INSIDE the /job/ anchor, and Citi's sr-job-item theme
# where they sit AFTER it. Splitting on the anchor and reading each card's window
# (anchor start -> next anchor start) handles both — and, crucially, keeps the
# location/date out of the title (the old single cross-card regex folded them into
# the classic-theme title and read the *next* card's location).
RADANCY_ANCHOR_RE = re.compile(r'<a\b([^>]*?/job/[^>]*?)>(.*?)</a>', re.S)
RADANCY_HREF_RE = re.compile(r'href="([^"]+)"')
RADANCY_JID_RE = re.compile(r'data-job-id="(\d+)"')
# "sr-job-location" contains the substring "job-location", so this one class regex
# matches both themes.
RADANCY_LOC_RE = re.compile(r'class="[^"]*job-location[^"]*"[^>]*>\s*(.*?)\s*</', re.S)
# Only the classic theme exposes a posted date, as MM/DD/YYYY. Absent -> null.
RADANCY_DATE_RE = re.compile(r'job-date-posted[^"]*"[^>]*>\s*(\d{1,2}/\d{1,2}/\d{4})')
RADANCY_SPAN_STRIP = re.compile(
    r'<span\b[^>]*class="[^"]*(?:job-location|job-date-posted)[^"]*"[^>]*>.*?</span>', re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def fetch_radancy(firm, host, source, keywords=None):
    import html as _html
    base = f"https://{host}/search-jobs/results"
    out, seen = [], set()
    try:
        for kw in keywords or RADANCY_METRO_KW:
            page = 1
            while page <= 15:
                params = {"ActiveFacetID": 0, "CurrentPage": page, "RecordsPerPage": 100,
                          "Keywords": kw, "SortCriteria": 0, "SearchType": 5,
                          "SearchResultsModuleName": "Search Results"}
                r = requests.get(base, headers={**UA, "X-Requested-With": "XMLHttpRequest"},
                                 params=params, timeout=TIMEOUT)
                r.raise_for_status()
                frag = (r.json() or {}).get("results", "") or ""
                anchors = list(RADANCY_ANCHOR_RE.finditer(frag))
                if not anchors:
                    break
                for i, a in enumerate(anchors):
                    attrs, inner = a.group(1), a.group(2)
                    hm = RADANCY_HREF_RE.search(attrs)
                    if not hm:
                        continue
                    href = hm.group(1).strip()
                    jm = RADANCY_JID_RE.search(attrs)
                    jid = jm.group(1) if jm else href.rstrip("/").rsplit("/", 1)[-1]
                    if jid in seen:
                        continue
                    seen.add(jid)
                    # card window ends at the next /job/ anchor (or a bounded tail)
                    end = anchors[i + 1].start() if i + 1 < len(anchors) else a.end() + 800
                    window = frag[a.start():end]
                    # title = anchor inner minus any nested location/date spans
                    title_src = RADANCY_SPAN_STRIP.sub("", inner)
                    # some hosts (Schwab) put the title in a heading and add req-id /
                    # "Save for Later" text to the anchor; the heading alone is the title
                    hd = RADANCY_HEAD_RE.search(inner)
                    if hd:
                        title_src = hd.group(1)
                    title = _html.unescape(re.sub(r"\s+", " ", _TAG_RE.sub("", title_src))).strip()
                    lm = RADANCY_LOC_RE.search(window)
                    loc_str = (_html.unescape(re.sub(r"\s+", " ", _TAG_RE.sub("", lm.group(1)))).strip()
                               if lm else "")
                    dm = RADANCY_DATE_RE.search(window)
                    posted = None
                    if dm:
                        try:
                            posted = datetime.strptime(dm.group(1), "%m/%d/%Y").strftime("%Y-%m-%d")
                        except Exception:
                            posted = None
                    url = href if href.startswith("http") else f"https://{host}{href}"
                    out.append(dict(firm=firm, id=f"{source}-{jid}", title=title,
                                    location=loc_str, url=url, source=source,
                                    posted_date=posted))
                if len(anchors) < 100:
                    break
                page += 1
                time.sleep(0.25)
    except Exception as e:
        print(f"  ! {source} {firm}: {e}", file=sys.stderr)
    return out


def fetch_phenom(firm, host, country="us", lang="en_us", agency=False, keywords="",
                 selected=None):
    """Phenom People careers boards (e.g. RBC, PNC, Truist, Regions). Job search
    is a POST to https://<host>/widgets with ddoKey="refineSearch"; the response
    nests the page under refineSearch.data.jobs with refineSearch.totalHits for
    pagination. Phenom's keyword field doesn't reliably narrow by location, so we
    page the whole board and let the metro/title filters cut it down. Each job has
    cityStateCountry, an ISO postedDate, and an applyUrl (a Workday deep link for
    these tenants); we drop a trailing '/apply' so the link lands on the JD.
    `selected` is a facet filter, e.g. {"country": ["New Zealand"]}, for global
    boards too big to page whole (BCG ~900)."""
    base = f"https://{host}/widgets"
    lang_short = lang.split("_")[0]
    out, offset, total, SIZE = [], 0, None, 100
    try:
        while offset < 6000:  # hard ceiling
            body = {"lang": lang, "deviceType": "desktop", "country": country,
                    "ddoKey": "refineSearch", "sortBy": "", "subsearch": "",
                    "from": offset, "jobs": True, "counts": True,
                    "all_fields": ["category", "state", "city", "type", "country",
                                   "subCategory", "seqNo"],
                    "pageName": "search-results", "size": SIZE, "clearAll": False,
                    "jdsource": "facets", "isSliderEnable": False,
                    "isMultiLingual": False, "pageId": "", "siteType": "external",
                    "keywords": keywords, "global": True, "selected_fields": selected or {},
                    "locationData": {}, "sort": {}, "esreqid": ""}
            r = requests.post(base, headers={**UA, "Content-Type": "application/json"},
                              json=body, timeout=TIMEOUT)
            r.raise_for_status()
            rs = (r.json() or {}).get("refineSearch") or {}
            if total is None:
                total = rs.get("totalHits") or 0
            jobs = (rs.get("data") or {}).get("jobs") or []
            if not jobs:
                break
            for j in jobs:
                seq = j.get("jobSeqNo") or j.get("jobId") or j.get("reqId")
                loc = (j.get("cityStateCountry") or j.get("cityState")
                       or ", ".join(x for x in [j.get("city"), j.get("state"),
                                                j.get("country")] if x)).strip()
                # Agency boards' applyUrl is an opaque apply portal, not the JD.
                url = "" if agency else (j.get("applyUrl") or "").strip()
                if url.endswith("/apply"):
                    url = url[:-6]
                if not url:
                    url = f"https://{host}/{country}/{lang_short}/job/{seq}"
                title = (j.get("title") or "").strip()
                out.append(dict(firm=firm, id=f"phenom-{host}-{seq}",
                                title=_tagged(title, j.get("type")) if agency else title,
                                location=loc, url=url, source="phenom",
                                posted_date=_posted(j.get("postedDate")
                                                    or j.get("dateCreated"))))
            offset += SIZE
            if total and offset >= total:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! phenom {firm}: {e}", file=sys.stderr)
    return out


def fetch_eightfold(firm, host, domain, location, query=None):
    """Eightfold AI careers (e.g. HSBC). GET https://<host>/api/apply/v2/jobs
    with domain/location/start/num; the server caps num at 10, so we page by 10
    up to `count`. A role can list several locations, so they're joined — any
    one of them in a metro keeps the row. t_create is a Unix timestamp. `query`
    narrows big boards server-side (Tech Watch passes "data engineer")."""
    base = f"https://{host}/api/apply/v2/jobs"
    out, start, total = [], 0, None
    try:
        while start < 2000:  # hard ceiling
            r = requests.get(base, headers=UA, timeout=TIMEOUT,
                             params={"domain": domain, "location": location,
                                     "start": start, "num": 10,
                                     **({"query": query} if query else {})})
            r.raise_for_status()
            d = r.json() or {}
            if total is None:
                total = d.get("count") or 0
            jobs = d.get("positions") or []
            if not jobs:
                break
            for j in jobs:
                locs = j.get("locations") or [j.get("location") or ""]
                ts = j.get("t_create")
                posted = (datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
                          if isinstance(ts, (int, float)) else None)
                out.append(dict(firm=firm, id=f"eightfold-{host}-{j.get('id')}",
                                title=(j.get("name") or "").strip(),
                                location="; ".join(dict.fromkeys(l for l in locs if l)),
                                url=j.get("canonicalPositionUrl")
                                    or f"https://{host}/careers/job/{j.get('id')}",
                                source="eightfold", posted_date=posted))
            start += 10
            if start >= total:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! eightfold {firm}: {e}", file=sys.stderr)
    return out


def fetch_eightfold_pcsx(firm, host, domain, location, microsite=None):
    """Eightfold "pcsx" search (Kering, Estée Lauder). A bare request gets 403;
    GETting /careers first sets the session cookie the API wants. 10 per page;
    postedTs is a Unix timestamp. `microsite` picks one brand on a shared tenant
    (BNZ sits on NAB's board; without it the search comes back empty)."""
    ms = {"microsite": microsite} if microsite else {}
    s = requests.Session(); s.headers.update(UA)
    out, start, total = [], 0, None
    try:
        s.get(f"https://{host}/careers", params={"location": location, **ms}, timeout=TIMEOUT)
        while start < 2000:  # hard ceiling
            r = s.get(f"https://{host}/api/pcsx/search", timeout=TIMEOUT,
                      headers={"Accept": "application/json", "Referer": f"https://{host}/careers"},
                      params={"domain": domain, "query": "", "location": location,
                              "start": start, **ms})
            r.raise_for_status()
            d = (r.json() or {}).get("data") or {}
            if total is None:
                total = d.get("count") or 0
            jobs = d.get("positions") or []
            if not jobs:
                break
            for j in jobs:
                ts = j.get("postedTs")
                out.append(dict(firm=firm, id=f"eightfold-{host}-{j.get('id')}",
                                title=(j.get("name") or "").strip(),
                                location="; ".join(j.get("standardizedLocations") or j.get("locations") or []),
                                url=f"https://{host}" + (j.get("positionUrl") or f"/careers/job/{j.get('id')}"),
                                source="eightfold",
                                posted_date=(datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
                                             if isinstance(ts, (int, float)) else None)))
            start += 10
            if start >= total:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! eightfold-pcsx {firm}: {e}", file=sys.stderr)
    return out


# LVMH lists every maison's openings (Sephora, Tiffany, Louis Vuitton, Dior…) on
# lvmh.com, whose /api/search proxies an Algolia multi-query. Store roles are
# ~90% of the US board, so `functionFilter:-Retail` drops them server-side.
LVMH_SEARCH = "https://www.lvmh.com/api/search"


def fetch_lvmh(firm="LVMH", country="United States"):
    out, page, pages = [], 0, 1
    try:
        while page < min(pages, 50):
            body = {"queries": [{"indexName": "PRD-en-us-timestamp-desc", "params": {
                "filters": "category:job", "query": "", "hitsPerPage": 100, "page": page,
                "facetFilters": [[f"countryRegionFilter:{country}"], ["functionFilter:-Retail"]]}}]}
            r = requests.post(LVMH_SEARCH, json=body, timeout=TIMEOUT,
                              headers={**UA, "Content-Type": "application/json",
                                       "Referer": "https://www.lvmh.com/en/join-us/our-job-offers"})
            r.raise_for_status()
            res = (r.json().get("results") or [{}])[0]
            pages = res.get("nbPages") or 0
            for h in res.get("hits") or []:
                ts = h.get("publicationTimestamp")
                name, maison = (h.get("name") or "").strip(), (h.get("maison") or "").strip()
                out.append(dict(firm=firm, id=f"lvmh-{h.get('objectID') or h.get('atsId')}",
                                # the maison is the real employer, so keep it visible
                                title=f"{name} ({maison})" if maison and maison != firm else name,
                                location=", ".join(x for x in [h.get("city"), h.get("regionState"),
                                                               h.get("countryRegion")] if x),
                                url=h.get("link") or "", source="lvmh",
                                posted_date=(datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
                                             if isinstance(ts, (int, float)) else None)))
            page += 1
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! lvmh: {e}", file=sys.stderr)
    return out


_SF_ROW = re.compile(r'<tr class="data-row">(.*?)</tr>', re.S)
_SF_LINK = re.compile(r'<a href="(/job/[^"]*?/(\d+)/)"[^>]*class="jobTitle-link">(.*?)</a>', re.S)
_SF_LOC = re.compile(r'<span class="jobLocation">\s*(.*?)\s*</span>', re.S)


def fetch_bamboohr(firm, sub):
    """BambooHR's public careers list. It gives no post date, so rows can't be aged."""
    try:
        r = requests.get(f"https://{sub}.bamboohr.com/careers/list", headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  ! bamboohr {firm}: {e}", file=sys.stderr); return []
    out = []
    for j in data.get("result", []):
        loc = j.get("location") or {}
        where = ", ".join(x for x in (loc.get("city"), loc.get("state")) if x)
        if j.get("isRemote"):
            where = f"{where} (Remote)" if where else "Remote"
        out.append(dict(firm=firm, id=f"bamboo-{sub}-{j.get('id')}",
                        title=(j.get("jobOpeningName") or "").strip(), location=where,
                        url=f"https://{sub}.bamboohr.com/careers/{j.get('id')}",
                        source="bamboohr", posted_date=None))
    return out


def fetch_paylocity(firm, guid):
    """Paylocity's careers page embeds every posting in `window.pageData`."""
    try:
        r = requests.get(f"https://recruiting.paylocity.com/recruiting/jobs/All/{guid}",
                         headers=UA, timeout=TIMEOUT); r.raise_for_status()
        m = re.search(r"window\.pageData\s*=\s*(\{.*?\});\s*\n", r.text, re.S)
        data = json.loads(m.group(1)) if m else {}
    except Exception as e:
        print(f"  ! paylocity {firm}: {e}", file=sys.stderr); return []
    out = []
    for j in data.get("Jobs", []):
        loc = j.get("JobLocation") or {}
        where = ", ".join(x for x in (loc.get("City"), loc.get("State")) if x) or j.get("LocationName") or ""
        if j.get("IsRemote"):
            where = f"{where} (Remote)" if where else "Remote"
        out.append(dict(firm=firm, id=f"paylocity-{j.get('JobId')}",
                        title=(j.get("JobTitle") or "").strip(), location=where,
                        url=f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{j.get('JobId')}",
                        source="paylocity", posted_date=_posted(j.get("PublishedDate"))))
    return out


_JV_ROW = re.compile(r'<a href="(/[^"/]+/job/(\w+))"[^>]*>\s*<div class="jv-job-list-name">(.*?)</div>'
                     r'\s*<div class="ml-auto jv-job-list-location">(.*?)</div>\s*</a>', re.S)
_JV_PLACE = re.compile(r'"addressLocality":\s*"([^"]*)",\s*"addressRegion":\s*"([^"]*)"')


def fetch_jobvite(firm, slug):
    """Jobvite careers site: /jobs/viewall is one server-rendered list. A
    multi-office role shows only "N Locations", so its job page is read for the
    JSON-LD addresses (that page also carries datePosted; the list has none)."""
    import html as _html
    clean = lambda s: _html.unescape(re.sub(r"\s+", " ", _TAG_RE.sub("", s))).strip()
    try:
        r = requests.get(f"https://jobs.jobvite.com/{slug}/jobs/viewall", headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        print(f"  ! jobvite {firm}: {e}", file=sys.stderr); return []
    out = []
    for href, jid, title, loc in _JV_ROW.findall(r.text):
        title, loc, posted = clean(title), clean(loc), None
        if re.match(r"^\d+ Locations$", loc) and title_ok(firm, title):
            try:
                d = requests.get(f"https://jobs.jobvite.com{href}", headers=UA, timeout=TIMEOUT).text
                loc = "; ".join(", ".join(p) for p in _JV_PLACE.findall(d)) or loc
                m = re.search(r'"datePosted":\s*"([^"]+)"', d)
                posted = _posted(m.group(1)) if m else None
            except Exception as e:
                print(f"  ! jobvite {firm} {jid}: {e}", file=sys.stderr)
        out.append(dict(firm=firm, id=f"jobvite-{slug}-{jid}", title=title, location=loc,
                        url=f"https://jobs.jobvite.com{href}", source="jobvite", posted_date=posted))
    return out


_JAZZ_ITEM = re.compile(r'<h3[^>]*list-group-item-heading[^>]*>\s*<a href="([^"]*/apply/([A-Za-z0-9]+)/[^"]*)">'
                        r'\s*(.*?)\s*</a>.*?fa-map-marker[^>]*></i>\s*([^<]*)', re.S)


def fetch_jazzhr(firm, sub):
    """JazzHR's public list (<sub>.applytojob.com/apply): title, link and
    location per role, one server-rendered page, no post date."""
    import html as _html
    try:
        r = requests.get(f"https://{sub}.applytojob.com/apply/", headers=_BROWSER_UA, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        print(f"  ! jazzhr {firm}: {e}", file=sys.stderr); return []
    return [dict(firm=firm, id=f"jazz-{sub}-{jid}", title=_html.unescape(title).strip(),
                 location=_html.unescape(loc).strip(), url=href, source="jazzhr", posted_date=None)
            for href, jid, title, loc in _JAZZ_ITEM.findall(r.text)]


_OLEEO_ENTRY = re.compile(r"<entry\b.*?<id>(.*?)</id>.*?<title>(.*?)</title>.*?<published>(.*?)</published>"
                          r"(.*?)</entry>", re.S)
_OLEEO_OPP = re.compile(r"/opp/(\d+)")
_OLEEO_FEED_LOC = re.compile(r"Location:\s*([^<]+)")
_OLEEO_PAGE_LOC = re.compile(r">\s*Location\s*(?:&nbsp;|\s|<[^>]+>)*([^<&]+)")


def fetch_oleeo(firm, host, boards, relevant=None):
    """Oleeo (tal.net) job boards: Evercore, Jefferies, L.E.K. Each board's
    Atom feed lists title, link and publish date; when the feed has no
    "Location:" line, the posting page's Location field is read, but only for
    titles `relevant` keeps (Evercore's boards are mostly London/VP roles)."""
    import html as _html
    out, seen = [], set()
    for app, brand, board in boards:
        feed = f"https://{host}/vx/mobile-0/{app}/brand-{brand}/candidate/jobboard/vacancy/{board}/feed"
        try:
            r = requests.get(feed, headers=_BROWSER_UA, timeout=TIMEOUT); r.raise_for_status()
            r.encoding = "utf-8"
        except Exception as e:
            print(f"  ! oleeo {firm} board {board}: {e}", file=sys.stderr); continue
        for link, title, published, body in _OLEEO_ENTRY.findall(r.text):
            m = _OLEEO_OPP.search(link)
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            title = _html.unescape(title).strip()
            lm = _OLEEO_FEED_LOC.search(body)
            loc = _html.unescape(lm.group(1)).strip() if lm else ""
            if not loc and (relevant is None or relevant(title)):
                try:
                    page = requests.get(link, headers=_BROWSER_UA, timeout=TIMEOUT).text
                    pm = _OLEEO_PAGE_LOC.search(page)
                    loc = _html.unescape(pm.group(1)).strip() if pm else ""
                    time.sleep(0.25)
                except Exception as e:
                    print(f"  ! oleeo {firm} {m.group(1)}: {e}", file=sys.stderr)
            # Evercore's Location field can name the wrong office ("Experienced
            # Analyst - Industrials Advisory - Chicago, IL" says New York), so a
            # metro city at the end of the title wins.
            tail = title.rsplit(" - ", 1)[-1] if " - " in title else ""
            if tail and metro_of(tail):
                loc = tail
            out.append(dict(firm=firm, id=f"oleeo-{host.split('.')[0]}-{m.group(1)}", title=title,
                            location=loc, url=link, source="oleeo", posted_date=_posted(published)))
    return out


RAGO_URL = "https://www.ragoarts.com/contact/opportunities"


def fetch_rago(firm="Rago | Wright"):
    """Rago/Wright list openings on a CMS page, not an ATS. The page's Inertia
    `data-page` JSON holds text blocks: an <h3> title, then a "Location(s) –" line."""
    import html as _html
    try:
        r = requests.get(RAGO_URL, headers=UA, timeout=TIMEOUT); r.raise_for_status()
        m = re.search(r'data-page="([^"]+)"', r.text)
        page = json.loads(_html.unescape(m.group(1))) if m else {}
    except Exception as e:
        print(f"  ! rago {firm}: {e}", file=sys.stderr); return []
    texts = []
    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("text"), str):
                texts.append(_html.unescape(o["text"]).replace("\xa0", " "))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(page)
    out, title = [], None
    for t in texts:
        h = re.search(r"<h3[^>]*>(.*?)</h3>", t, re.S)
        if h:
            title = re.sub(r"<[^>]+>", "", h.group(1)).strip()
            continue
        loc = re.search(r"Locations?\s*[–:-]\s*([^<\n]+)", t)
        if title and loc:
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
            out.append(dict(firm=firm, id=f"rago-{slug}", title=title,
                            location=loc.group(1).strip(), url=RAGO_URL,
                            source="ragoarts", posted_date=None))
            title = None
    return out


# ---------------------------------------------------------------- staffing agencies
# Banks and big employers fill many contract/temp seats (ops, KYC, risk, FP&A)
# through staffing agencies, and those roles are posted only on the AGENCY's
# board — usually without naming the client (added 2026-10-05). Each agency is
# searched per keyword per metro; title_ok() then keeps finance-field roles only.
AGENCY_KEYWORDS = ("analyst", "associate")
ROBERT_HALF_CITIES = ("new-york-ny", "chicago-il", "san-francisco-ca", "los-angeles-ca",
                      "san-diego-ca")
RANDSTAD_CITIES = ("new-york/new-york", "illinois/chicago", "california/san-francisco",
                   "california/san-jose",   # South Bay: the SF search stops short of it
                   "california/los-angeles", "california/san-diego")
# Robert Half's SF search already reaches the South and East Bay, and Michael
# Page has no San Jose page (both checked 2026-10-23).
MICHAEL_PAGE_CITIES = ("new-york", "chicago", "san-francisco", "los-angeles", "san-diego")
ASTON_CARTER_HOST = "careers.astoncarter.com"   # Allegis's finance brand, on Phenom
AGENCY_FIRMS = {"Robert Half", "Randstad", "Michael Page", "Aston Carter"}
# Agency sites serve full pages to browser user agents, so send a plain one.
_BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"}


def _agency_tag(kind):
    """Normalise an agency's employment type to Contract / Contract-to-hire /
    Direct hire, shown on the title so agency rows read differently on the board."""
    k = (kind or "").lower()
    if re.search(r"to[\s-]*(?:perm|hire|regular)", k):
        return "Contract-to-hire"
    if re.search(r"contract|temp", k):
        return "Contract"
    if re.search(r"perm|full|direct|regular", k):
        return "Direct hire"
    return None


def _tagged(title, kind):
    tag = _agency_tag(kind)
    return f"{title} · {tag}" if tag else title


def fetch_robert_half(firm="Robert Half", searches=None, country="us"):
    """roberthalf.com/<country>/en/jobs/<city>/<keyword>?pagenumber=N embeds 25 results
    per page as a \\x22-escaped JSON string; `found` is the total. `searches` is a
    list of (city slug, keyword slug); city "all" searches the whole country (Tech
    Watch; the New Zealand site, country "nz")."""
    out, seen = [], set()
    for city, kw in searches or [(c, k) for c in ROBERT_HALF_CITIES for k in AGENCY_KEYWORDS]:
        page, found = 1, None
        while page <= 20:
            try:
                r = requests.get(f"https://www.roberthalf.com/{country}/en/jobs/{city}/{kw}",
                                 params={"pagenumber": page}, headers=_BROWSER_UA, timeout=TIMEOUT)
                r.raise_for_status()
            except Exception as e:
                print(f"  ! robert half {city}/{kw}: {e}", file=sys.stderr); break
            t = (r.text.replace("\\x22", '"').replace("\\x26", "&").replace("\\u002D", "-")
                 .replace("\\/", "/"))
            if found is None:
                m = re.search(r'"found":"?(\d+)', t)
                found = int(m.group(1)) if m else 0
            recs = re.findall(r'"unique_job_number":"([^"]+)","jobtitle":"([^"]*)"(.*?)"boiler_plate"', t, re.S)
            for jid, title, rest in recs:
                if jid in seen:
                    continue
                seen.add(jid)
                g = lambda k: (re.search(rf'"{k}":"([^"]*)"', rest) or [None, ""])[1]
                loc = ", ".join(x for x in (g("city"), g("stateprovince")) if x)
                if g("remote") == "Yes":
                    loc = f"{loc} (Remote)" if loc else "Remote"
                out.append(dict(firm=firm, id=f"roberthalf-{jid}", title=_tagged(title.strip(), g("emptype")),
                                location=loc, url=g("job_detail_url"), source="roberthalf",
                                posted_date=_posted(g("date_posted"))))
            if not recs or page * 25 >= found:
                break
            page += 1; time.sleep(0.3)
    return out


def fetch_randstad(firm="Randstad", paths=None, relevant=None, max_pages=20):
    """randstadusa.com/jobs/<state>/<city>/q-<keyword>/page-N/ embeds 30 results
    per page as plain JSON objects; `totalSize` is the total. `paths` overrides
    the search paths (Tech Watch uses the nationwide "q-data-engineer"). National
    results are relevance-sorted and trail off into unrelated jobs, so paging
    stops at the first page where no title passes `relevant`."""
    out, seen = [], set()
    for sp in paths or [f"{c}/q-{k}" for c in RANDSTAD_CITIES for k in AGENCY_KEYWORDS]:
        page, total = 1, None
        while page <= max_pages:
            path = f"https://www.randstadusa.com/jobs/{sp}/" + (f"page-{page}/" if page > 1 else "")
            try:
                r = requests.get(path, headers=_BROWSER_UA, timeout=TIMEOUT)
                # Search pages come back "410 Gone" yet carry the full result
                # list, so only a 5xx or other 4xx counts as a failure.
                if r.status_code != 410:
                    r.raise_for_status()
            except Exception as e:
                print(f"  ! randstad {sp}: {e}", file=sys.stderr); break
            if total is None:
                m = re.search(r'"totalSize":(\d+)', r.text)
                total = int(m.group(1)) if m else 0
            recs = re.findall(r'\{"application_id":[^{}]*?"job_title":"[^{}]*?"reference_number":"[^"]*"\}', r.text)
            titles = []
            for raw in recs:
                try:
                    j = json.loads(raw)
                except Exception:
                    continue
                titles.append(j.get("job_title") or "")
                jid = j.get("reference_number") or j.get("job_id")
                if not jid or jid in seen:
                    continue
                seen.add(jid)
                out.append(dict(firm=firm, id=f"randstad-{jid}",
                                title=_tagged((j.get("job_title") or "").strip(), j.get("employment_type")),
                                location=", ".join(x for x in (j.get("city"), j.get("region")) if x),
                                url=j.get("url") or "", source="randstad",
                                posted_date=_posted(j.get("launch_date"))))
            if not recs or page * 30 >= total or (relevant and not any(map(relevant, titles))):
                break
            page += 1; time.sleep(0.3)
    return out


_MP_TILE = re.compile(r'<div about="(/job-detail/[^"]+/ref/([^"]+))" class="job-tile[^"]*">(.*?)</li>', re.S)


def fetch_michael_page(firm="Michael Page", paths=None):
    """michaelpage.com/jobs/<keyword>/<city>?page=N is server-rendered job tiles
    (title, location, Permanent/Temporary). No post date on the tile. `paths`
    overrides the searches; a bare keyword ("data-engineer") searches the US."""
    import html as _html
    out, seen = [], set()
    for sp in paths or [f"{k}/{c}" for c in MICHAEL_PAGE_CITIES for k in AGENCY_KEYWORDS]:
        for page in range(0, 15):
            try:
                r = requests.get(f"https://www.michaelpage.com/jobs/{sp}",
                                 params={"page": page} if page else None,
                                 headers=_BROWSER_UA, timeout=TIMEOUT)
                if r.status_code == 404:   # no results / paged past the end
                    break
                r.raise_for_status()
            except Exception as e:
                print(f"  ! michael page {sp}: {e}", file=sys.stderr); break
            new = 0
            for href, ref, body in _MP_TILE.findall(r.text):
                if ref in seen:
                    continue
                seen.add(ref); new += 1
                title = re.search(r"<h3>\s*<a[^>]*>(.*?)</a>", body, re.S)
                loc = re.search(r'job-location">.*?</i>\s*(.*?)\s*</div>', body, re.S)
                kind = re.search(r'job-contract-type">.*?</i>\s*(.*?)\s*</div>', body, re.S)
                clean = lambda m: _html.unescape(_TAG_RE.sub("", m.group(1))).strip() if m else ""
                out.append(dict(firm=firm, id=f"michaelpage-{ref}",
                                title=_tagged(clean(title), clean(kind)), location=clean(loc),
                                url=f"https://www.michaelpage.com{href}", source="michaelpage",
                                posted_date=None))
            if not new:
                break
            time.sleep(0.3)
    return out


def fetch_aston_carter(firm="Aston Carter"):
    """Aston Carter's Phenom board (~1.3k US jobs) is small enough to page whole;
    links go to the job description, and the Phenom `type` becomes the tag."""
    return fetch_phenom(firm, ASTON_CARTER_HOST, agency=True)


def fetch_successfactors(firm, host, locations=("New York", "Chicago") + BAY_AREA_CITIES
                                               + ("Los Angeles", "San Diego")):
    """SAP SuccessFactors Career Site Builder (e.g. jobs.pradagroup.com). The
    /search/ page is server-rendered; one query per metro via `locationsearch`,
    paged by `startrow` (25/page). No post date in the list."""
    import html as _html
    out, seen = [], set()
    try:
        for loc in locations:
            for start in range(0, 500, 25):
                r = requests.get(f"https://{host}/search/", headers=UA, timeout=TIMEOUT,
                                 params={"q": "", "locationsearch": loc, "startrow": start})
                r.raise_for_status()
                rows = _SF_ROW.findall(r.text)
                added = 0
                for row in rows:
                    a = _SF_LINK.search(row)
                    if not a or a.group(2) in seen:
                        continue
                    seen.add(a.group(2)); added += 1
                    lm = _SF_LOC.search(row)
                    out.append(dict(firm=firm, id=f"sf-{host}-{a.group(2)}",
                                    title=_html.unescape(re.sub(r"\s+", " ", a.group(3))).strip(),
                                    location=_html.unescape(lm.group(1)).strip() if lm else "",
                                    url=f"https://{host}{a.group(1)}", source="successfactors",
                                    posted_date=None))
                if added == 0 or len(rows) < 25:
                    break
                time.sleep(0.25)
    except Exception as e:
        print(f"  ! successfactors {firm}: {e}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- New Zealand
# Ms Tian can also work in New Zealand (added 2026-10-11). Global firms already
# on the board (Goldman, Macquarie, Citi, HSBC…) list their Auckland/Wellington
# roles in the same feeds, so metro_of's "New Zealand" bucket picks those up.
# The firms below were found for NZ specifically and are kept to their NZ roles
# only (NZ_FIRMS): several also post US or Australian roles. They live in their
# own registries so Tech Watch, which reuses the Street Watch ones, skips them.
# Not wired (see README): Westpac NZ, Kiwibank, Forsyth Barr, Milford, Fisher
# Funds, Murray & Co (no public board, or Seek only; Seek's robots.txt forbids
# its search API); ASB (Snaphire board, robots.txt disallows all bots); PwC NZ,
# McKinsey, Michael Page NZ, Robert Walters NZ (bot-blocked from scripts).
NZ_ASHBY = {"Xero": "xero", "Airwallex": "airwallex"}
NZ_BAMBOOHR = {"Sharesies": "sharesies"}
NZ_WORKDAY = {"Heartland Bank": ("heartland", "wd3", "External")}
NZ_ORACLE = {"NZ Super Fund": ("fa-esmc-saasfaprod1.fa.ocs.oraclecloud.com", "CX_1", "CX_1")}
NZ_SUCCESSFACTORS = {"ANZ": "careers.anz.com"}            # locationsearch "NZ"
NZ_EIGHTFOLD_PCSX = {"BNZ": ("nab.eightfold.ai", "nab.com.au", "New Zealand", "bnz")}
NZ_PHENOM = {"BCG": ("careers.bcg.com", "global", "en_global")}   # country facet below
NZ_LEVER = {"KPMG NZ": "kpmgnz"}
NZ_SMARTRECRUITERS = {"Deloitte NZ": "DeloitteNZ"}
NZ_ELMO = {"Jarden": "jardengroup"}                       # <sub>.elmotalent.com.au
NZ_QJUMPERS = {"Craigs Investment Partners": "craigsip"}  # <sub>.qjumpersjobs.co
ROBERT_HALF_NZ_SEARCHES = [("all", k) for k in AGENCY_KEYWORDS]
NZ_GLOBAL = {"Xero", "Airwallex", "BCG"}   # offices worldwide: keep rows that name NZ
NZ_FIRMS = ({*NZ_ASHBY, *NZ_BAMBOOHR, *NZ_WORKDAY, *NZ_ORACLE, *NZ_SUCCESSFACTORS,
             *NZ_EIGHTFOLD_PCSX, *NZ_PHENOM, *NZ_LEVER, *NZ_SMARTRECRUITERS, *NZ_ELMO,
             *NZ_QJUMPERS})
# Big 4 boards are mostly audit, tax and tech implementation. Only their deals,
# strategy and economics teams match her finance roles, so rows are kept by the
# team the firm files them under.
_BIG4_TEAM_RE = re.compile(r"deal|corporate finance|transaction|valuation|restructur|m&a"
                           r"|strategy|economic|financial services", re.I)


def fetch_lever(firm, slug, team_re=None):
    """Lever's public postings API. createdAt is epoch ms; `team_re` keeps only
    rows whose team/department matches (Big 4 boards)."""
    try:
        r = requests.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"},
                         headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  ! lever {firm}: {e}", file=sys.stderr); return []
    out = []
    for j in data:
        cat = j.get("categories") or {}
        if team_re and not team_re.search(f"{cat.get('team') or ''} {cat.get('department') or ''}"):
            continue
        ts = j.get("createdAt")
        out.append(dict(firm=firm, id=f"lever-{slug}-{j.get('id')}",
                        title=(j.get("text") or "").strip(),
                        location=", ".join(x for x in [cat.get("location"), j.get("country")] if x),
                        url=j.get("hostedUrl", ""), source="lever",
                        posted_date=(datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d")
                                     if isinstance(ts, (int, float)) else None)))
    return out


def fetch_smartrecruiters(firm, company, team_re=None):
    """SmartRecruiters' public postings API, 100 per page. `team_re` filters on
    the department label, as in fetch_lever."""
    out, offset, total = [], 0, None
    try:
        while offset < 2000:
            r = requests.get(f"https://api.smartrecruiters.com/v1/companies/{company}/postings",
                             params={"limit": 100, "offset": offset}, headers=UA, timeout=TIMEOUT)
            r.raise_for_status()
            d = r.json()
            total = d.get("totalFound") or 0
            for j in d.get("content") or []:
                dept = (j.get("department") or {}).get("label") or ""
                if team_re and not team_re.search(dept):
                    continue
                loc = j.get("location") or {}
                out.append(dict(firm=firm, id=f"sr-{company}-{j.get('id')}",
                                title=(j.get("name") or "").strip(),
                                location=", ".join(x for x in [loc.get("city"), loc.get("country", "").upper()] if x),
                                url=f"https://jobs.smartrecruiters.com/{company}/{j.get('id')}",
                                source="smartrecruiters", posted_date=_posted(j.get("releasedDate"))))
            offset += 100
            if offset >= total:
                break
            time.sleep(0.25)
    except Exception as e:
        print(f"  ! smartrecruiters {firm}: {e}", file=sys.stderr)
    return out


_ELMO_CARD = re.compile(r'<a class="e-clickable[^"]*"[^>]*href="(/careers/default/job/view/(\d+))"[^>]*>'
                        r'\s*(.*?)\s*</a>(.*?)glyphicon-map-marker.*?col-xs-10">\s*(.*?)\s*</div>', re.S)


def fetch_elmo(firm, sub):
    """ELMO Talent careers board (Jarden), one server-rendered page. The date on
    each card is the closing date, so rows go in undated."""
    import html as _html
    try:
        r = requests.get(f"https://{sub}.elmotalent.com.au/careers/default/jobs", headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        print(f"  ! elmo {firm}: {e}", file=sys.stderr); return []
    return [dict(firm=firm, id=f"elmo-{sub}-{jid}", title=_html.unescape(title).strip(),
                 location=_html.unescape(loc).strip(),
                 url=f"https://{sub}.elmotalent.com.au{href}", source="elmo", posted_date=None)
            for href, jid, title, _, loc in _ELMO_CARD.findall(r.text)]


_QJ_CARD = re.compile(r'<a href="(/jobs/details/[^"]*?-(\d+))"[^>]*>.*?<h4>\s*(.*?)\s*</h4>'
                      r'.*?location-icon">\s*(.*?)\s*</strong>', re.S)


def fetch_qjumpers(firm, sub):
    """QJumpers (NZ ATS) careers page: every open role on one server-rendered
    page, no post date."""
    import html as _html
    try:
        r = requests.get(f"https://{sub}.qjumpersjobs.co/", headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        print(f"  ! qjumpers {firm}: {e}", file=sys.stderr); return []
    return [dict(firm=firm, id=f"qj-{sub}-{jid}", title=_html.unescape(title).strip(),
                 location=_html.unescape(loc).strip(),
                 url=f"https://{sub}.qjumpersjobs.co{href}", source="qjumpers", posted_date=None)
            for href, jid, title, loc in _QJ_CARD.findall(r.text)]


def nz_tasks():
    """Every New Zealand source, as fetch tasks; collect() files the rows under
    "New Zealand"."""
    return ([task("NZ Ashby", f, "ashby", fetch_ashby, nm) for f, nm in NZ_ASHBY.items()]
            + [task("NZ BambooHR", f, sub, fetch_bamboohr, sub) for f, sub in NZ_BAMBOOHR.items()]
            + [task("NZ Workday", f, f"workday:{dc}", fetch_workday, t, dc, s)
               for f, (t, dc, s) in NZ_WORKDAY.items()]
            + [task("NZ Oracle", f, host, fetch_oracle, host, num, name)
               for f, (host, num, name) in NZ_ORACLE.items()]
            + [task("NZ SuccessF.", f, host, fetch_successfactors, host, locations=("NZ",))
               for f, host in NZ_SUCCESSFACTORS.items()]
            + [task("NZ Eightfold", f, host, fetch_eightfold_pcsx, host, domain, loc, microsite=ms)
               for f, (host, domain, loc, ms) in NZ_EIGHTFOLD_PCSX.items()]
            + [task("NZ Phenom", f, host, fetch_phenom, host, country, lang,
                    selected={"country": ["New Zealand"]})
               for f, (host, country, lang) in NZ_PHENOM.items()]
            + [task("NZ Lever", f, "lever", fetch_lever, slug, _BIG4_TEAM_RE) for f, slug in NZ_LEVER.items()]
            + [task("NZ SmartRecr.", f, "smartrecruiters", fetch_smartrecruiters, co, _BIG4_TEAM_RE)
               for f, co in NZ_SMARTRECRUITERS.items()]
            + [task("NZ ELMO", f, sub, fetch_elmo, sub) for f, sub in NZ_ELMO.items()]
            + [task("NZ QJumpers", f, sub, fetch_qjumpers, sub) for f, sub in NZ_QJUMPERS.items()]
            + [task("NZ agency", "Robert Half", "roberthalf", fetch_robert_half,
                    ROBERT_HALF_NZ_SEARCHES, country="nz")])


# NZ "Senior Analyst/Associate/Consultant" titles are kept only when the posting
# asks for 3 years' experience or less (user, 2026-10-11): NZ deals teams give
# "Senior Associate" about two years in. Postings that state no number are left
# out, as are ones whose description can't be read.
NZ_SENIOR_MAX_YEARS = 3
_NUM = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
_WORDNUM = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten".split())}
# The lookbehind stops "1.5 years" reading as 5 and "135 years" as 35.
_YEARS_RE = re.compile(r"(?<![\d.,])" + _NUM + r"\s*\+?\s*(?:plus\s*)?(?:(?:-|\u2013|\u2014|to)\s*" + _NUM
                       + r"\s*\+?\s*(?:plus\s*)?)?(?:years?|yrs?)\b", re.I)


def _years_num(mt):
    n = mt.group(1).lower()
    return int(n) if n.isdigit() else _WORDNUM[n]


def min_years(text):
    """Smallest experience ask in a description ("2-4 years", "3+ yrs", "at
    least two years of experience"); only numbers with "experience" close by
    count, so "50 years in New Zealand" is ignored. None when nothing is stated."""
    found = []
    for mt in _YEARS_RE.finditer(text or ""):
        near = text[max(0, mt.start() - 80):mt.end() + 80].lower()
        if "experience" not in near:
            continue
        n = _years_num(mt)
        if n <= 15:
            found.append(n)
    return min(found) if found else None


# Both boards leave out roles that require more than this many years, so "5+"
# and "5-8 years" go (user, 2026-11-02: they have 2-3 years, so acceptance odds
# from 5 up are low). Postings that state no number, or can't be read, stay.
MAX_REQUIRED_YEARS = 4
YEARS_CACHE_KEY = "__required_years__"   # state-file key: posting id -> its required_years()
_PREFERRED_HEAD_RE = re.compile(r"(?:preferred|desired|bonus|additional|nice[\s-]to[\s-]have)\s+"
                                r"(?:qualifications?|skills?|experience|requirements?|points?)"
                                r"|nice[\s-]to[\s-]haves?\b|bonus points", re.I)
_REQUIRED_HEAD_RE = re.compile(r"(?:minimum|basic|required|must[\s-]have)\s+"
                               r"(?:qualifications?|skills?|experience|requirements?)"
                               r"|\brequirements\b|what you(?:'|\u2019)?(?:ll| will)? (?:need|bring)", re.I)
_YEARS_LOCAL_PREF_RE = re.compile(r"prefer|ideally|desired|\ba plus\b|nice to have|bonus", re.I)
# "up to 7 years", "within 6 years of graduating", "in the last 10 years": a
# ceiling or a time window, not an ask.
_YEARS_NOT_ASK_RE = re.compile(r"(?:up to|less than|fewer than|under|no more than|maximum of|max|within"
                               r"|last|past|next|after|every|than)\s*$", re.I)
_YEARS_AFTER_RE = re.compile(r"^[^.;:\u2022]{0,80}?\b(?:experience|expertise)\b", re.I)
_YEARS_BEFORE_RE = re.compile(r"\bexperience\b[^.;\u2022]{0,20}$", re.I)
_YEARS_BLURB_RE = re.compile(r"\b(?:we have|we bring|we've|our|firm|company|founded|history)\b[^.;:\u2022]{0,40}$", re.I)
_YEARS_ALT_RE = re.compile(r"alternatively|will accept|in lieu|may substitute", re.I)


def required_years(text):
    """Years of experience a description requires, read from its largest ask:
    "6+ years overall, 3+ in Snowflake" is 6, "5-8 years" is 5. Asks under a
    preferred heading or worded as preferred don't count, and "7 years, or 5
    with a Master's" is 5. None when nothing is stated."""
    text = text or ""
    heads = sorted([(m.start(), True) for m in _PREFERRED_HEAD_RE.finditer(text)]
                   + [(m.start(), False) for m in _REQUIRED_HEAD_RE.finditer(text)])
    best, prev_end, group = None, 0, None
    for mt in _YEARS_RE.finditer(text):
        n, before, after = _years_num(mt), text[max(0, mt.start() - 60):mt.start()], text[mt.end():mt.end() + 100]
        # the wording around an ask only counts up to the sentence or bullet edge
        clause = re.split(r"[.;:•]", before)[-1]
        if (n > 15 or _YEARS_NOT_ASK_RE.search(before.rstrip(" ,(")) and not re.search(r"(?:more|greater) than\s*$", before, re.I)
                or _YEARS_BLURB_RE.search(before)
                or not (_YEARS_AFTER_RE.search(after) or _YEARS_BEFORE_RE.search(before))
                or _YEARS_LOCAL_PREF_RE.search(re.split(r"[.;:•]", after)[0][:25]) or _YEARS_LOCAL_PREF_RE.search(clause[-25:])
                or next((p for at, p in reversed(heads) if at < mt.start()), False)):
            continue
        # consecutive asks joined by "or" are alternatives: the easier one counts
        if group is not None and (_YEARS_ALT_RE.search(before) or (
                mt.start() - prev_end <= 150 and re.search(r"\bor\b", text[prev_end:mt.start()], re.I))):
            group = min(group, n)
        else:
            best = group if best is None else max(best, group if group is not None else best)
            group = n
        prev_end = mt.end()
    if group is not None:
        best = group if best is None else max(best, group)
    return best


# ---------------------------------------------------------------- pay ranges
# Pay read from the description (added 2026-11-07). NY, CA, CO, WA and others
# require a range in the posting, so most roles in our metros state one. Kept
# per posting in the state file next to the experience answer, so each
# description is fetched once. Stored on the row as pay_min / pay_max (whole
# dollars) and pay_period ("year" | "hour"). NZ rows get none: their "$" is NZD.
PAY_CACHE_KEY = "__pay__"   # state-file key: posting id -> [min, max, period] or None
_AMT = r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:\.\d{2})?\s*([kK]\b)?"
_CUR = r"(?:US\s?\$|USD\s*\$?|\$)"
_PAY_RANGE_RE = re.compile(
    _CUR + r"\s?" + _AMT + r"(?:\s*(?:USD|per year|/\s?(?:yr|year)|annually|per hour|/\s?(?:hr|hour)))?"
    r"\s*(?:-|–|—|to|and)\s*" + _CUR + r"?\s?" + _AMT)
_PAY_ONE_RE = re.compile(_CUR + r"\s?" + _AMT)
_PAY_WORDS_RE = re.compile(r"salary|base|pay\b|pay range|compensation|wage|\brange\b|annual|per year"
                           r"|hourly|per hour|\bOTE\b|earn", re.I)
# a range for something other than base pay (fund and deal sizes are caught by
# _PAY_SCALE_RE, since they come in millions and billions)
_PAY_NOT_RE = re.compile(r"bonus|commission|incentive|relocation|stipend|sign[\s-]?on|tuition|401|"
                         r"reimburse|allowance", re.I)
_PAY_SCALE_RE = re.compile(r"^\s*(?:\+\s*)?(?:million|billion|mm|bn|m\b|b\b|trillion)", re.I)
_HOURLY_RE = re.compile(r"per hour|/\s?(?:hr|hour)\b|hourly|an hour|\bhr\b", re.I)


def _amount(num, k):
    v = float(num.replace(",", ""))
    return v * 1000 if k else v


def pay_range(text):
    """(min, max, period) of the base pay a description states, or None.
    "$85,000 - $105,000", "$85K–$105K", "USD 120,000 to 150,000", "$40.00 -
    $55.00 per hour". Several ranges (one per city) widen to their outer
    bounds. Amounts with no pay wording nearby, bonus/relocation ranges and
    fund sizes ("$5-10 billion") are ignored. Only the first cluster of pay
    figures counts (the first one and those of the same period within
    PAY_CLUSTER chars after it): a page read as plain HTML can list other
    roles' pay in a "similar jobs" panel further down (Michael Page)."""
    text = text or ""
    found = []   # (position, lo, hi, period)

    def add(lo, hi, before, after, pos):
        clause = re.split(r"[.;\n•]\s", before)[-1]   # "...plus a bonus. Base pay: $X" is pay
        if _PAY_SCALE_RE.match(after) or _PAY_NOT_RE.search(clause[-45:]):
            return
        if re.match(r"\s*\(?(?:CAD|GBP|EUR|AUD|NZD|SGD|HKD|CHF|JPY|INR)\b", after):
            return   # another currency (a Toronto range next to the US one)
        if re.search(r"save job", before[-90:], re.I):
            return   # a "similar jobs" card on a page read as plain HTML (Michael Page)
        if not _PAY_WORDS_RE.search(before[-300:] + " " + after[:40]):
            return
        is_hr = bool(_HOURLY_RE.search(after[:30])) or hi < 300
        if is_hr:
            if 12 <= lo <= hi <= 300:
                found.append((pos, lo, hi, "hour"))
        elif 30000 <= lo <= hi <= 1_000_000 and hi <= lo * 4:
            found.append((pos, lo, hi, "year"))

    spans = []
    for m in _PAY_RANGE_RE.finditer(text):
        k1, k2 = m.group(2), m.group(4)
        lo, hi = float(m.group(1).replace(",", "")), float(m.group(3).replace(",", ""))
        # "$85-105K" / "$85K-105": a k on one side applies to both
        if (k1 or k2) and lo < 1000 and hi < 1000:
            lo, hi = lo * 1000, hi * 1000
        else:
            lo, hi = _amount(m.group(1), k1), _amount(m.group(3), k2)
        if lo > hi:
            lo, hi = hi, lo
        spans.append(m.span())
        add(lo, hi, text[max(0, m.start() - 300):m.start()], text[m.end():m.end() + 60], m.start())
    # single figures, only when no range is stated: "base salary of $95,000",
    # "Minimum Salary: $150,000 … Maximum Salary: $175,000". Benefit caps
    # ("life insurance 3x base salary up to $400k") are not pay.
    for m in ([] if found else _PAY_ONE_RE.finditer(text)):
        if any(a <= m.start() < b for a, b in spans):
            continue
        v = _amount(m.group(1), m.group(2))
        before = text[max(0, m.start() - 60):m.start()]
        if (re.search(r"salary|base pay|compensation|pay rate|hourly rate|wage|\brange\b", before, re.I)
                and not re.search(r"up to\s*$|insurance|coverage|\d+x\b|times\b|limit|match", before, re.I)):
            add(v, v, before, text[m.end():m.end() + 60], m.start())
    if not found:
        return None
    found.sort()
    first, period = found[0][0], found[0][3]
    near = [f for f in found if f[3] == period and f[0] - first <= PAY_CLUSTER]
    return int(min(f[1] for f in near)), int(max(f[2] for f in near)), period


PAY_CLUSTER = 800   # chars: a per-city list of ranges sits together


def attach_pay(jobs, state):
    """Copy each posting's cached pay onto its row (None when not stated)."""
    cache = state.get(PAY_CACHE_KEY) or {}
    for j in jobs:
        p = None if j.get("metro") == NZ_METRO else cache.get(j["id"])
        j["pay_min"], j["pay_max"], j["pay_period"] = p if p else (None, None, None)


def drop_over_experience(jobs, state):
    """Leave out roles requiring more than MAX_REQUIRED_YEARS. Each description
    is read once and its answer kept in the state file, since a run would
    otherwise re-fetch hundreds of postings; an unreadable one (no text, or too
    little to be the posting, like a bot-check page) is retried next run. The
    same read fills the pay cache (pay_range), and attach_pay puts it on the rows."""
    from concurrent.futures import ThreadPoolExecutor
    cache = state.get(YEARS_CACHE_KEY) or {}
    pay = state.get(PAY_CACHE_KEY) or {}
    todo = [j for j in jobs if j["id"] not in cache or j["id"] not in pay]

    def read(j):
        text = job_text(j)
        return j["id"], required_years(text), pay_range(text), len(text) > 200

    with ThreadPoolExecutor(12) as ex:
        for jid, yrs, p, readable in ex.map(read, todo):
            if readable:
                cache[jid] = yrs
                pay[jid] = list(p) if p else None
    state[YEARS_CACHE_KEY] = {j["id"]: cache[j["id"]] for j in jobs if j["id"] in cache}
    state[PAY_CACHE_KEY] = {j["id"]: pay[j["id"]] for j in jobs if j["id"] in pay}
    attach_pay(jobs, state)
    kept = []
    for j in jobs:
        yrs = cache.get(j["id"])
        if yrs is not None and yrs > MAX_REQUIRED_YEARS:
            print(f"  Over {MAX_REQUIRED_YEARS} yrs: {j['firm']} | {j['title'][:60]} -> {yrs}+ yrs -> drop")
        else:
            kept.append(j)
    print(f"Experience check: read {len(todo)} new descriptions, dropped {len(jobs) - len(kept)} of {len(jobs)}")
    return kept


def _html_text(h):
    import html as _html
    h = re.sub(r"<(script|style|noscript|svg|head)[\s\S]*?</\1>", " ", h or "", flags=re.I)
    for _ in range(2):   # some feeds escape their HTML once more
        h = _html.unescape(_TAG_RE.sub(" ", h))
    return re.sub(r"\s+", " ", h).strip()


def job_text(r):
    """A posting's description, from the ATS's detail endpoint where there is
    one (as api/_jd.js does), else the page's JSON-LD or text. "" on failure."""
    jid, url = r.get("id", ""), r.get("url", "")
    try:
        m = re.match(r"gh-(.+)-(\d+)$", jid)
        if m:
            j = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{m[1]}/jobs/{m[2]}",
                             headers=UA, timeout=TIMEOUT).json()
            return _html_text(j.get("content"))
        m = re.match(r"ashby-(.+)-([0-9a-f-]{36})$", jid)
        if m:
            jobs = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{m[1]}",
                                headers=UA, timeout=TIMEOUT).json().get("jobs") or []
            job = next((x for x in jobs if x.get("id") == m[2]), {})
            return job.get("descriptionPlain") or _html_text(job.get("descriptionHtml"))
        m = re.match(r"lever-(.+)-([0-9a-f-]{36})$", jid)
        if m:
            d = requests.get(f"https://api.lever.co/v0/postings/{m[1]}/{m[2]}",
                             headers=UA, timeout=TIMEOUT).json()
            return " ".join([d.get("descriptionPlain") or ""] + [
                f"{l.get('text', '')} {_html_text(l.get('content'))}" for l in d.get("lists") or []])
        m = re.match(r"sr-(.+)-(\d+)$", jid)
        if m:
            d = requests.get(f"https://api.smartrecruiters.com/v1/companies/{m[1]}/postings/{m[2]}",
                             headers=UA, timeout=TIMEOUT).json()
            secs = ((d.get("jobAd") or {}).get("sections") or {}).values()
            return _html_text(" ".join(x.get("text") or "" for x in secs))
        m = re.match(r"bamboo-(.+)-(\d+)$", jid)
        if m:
            d = requests.get(f"https://{m[1]}.bamboohr.com/careers/{m[2]}/detail",
                             headers=UA, timeout=TIMEOUT).json()
            return _html_text(((d.get("result") or {}).get("jobOpening") or {}).get("description"))
        m = re.match(r"eightfold-(.+)-(\d+)$", jid)
        if m:   # pcsx tenants (BNZ, Kering…): needs the careers-page cookie first
            sess = requests.Session(); sess.headers.update(UA)
            ms = next(({"microsite": v[3]} for v in NZ_EIGHTFOLD_PCSX.values() if v[0] == m[1]), {})
            sess.get(f"https://{m[1]}/careers", params=ms, timeout=TIMEOUT)
            domain = next((v[1] for reg in (NZ_EIGHTFOLD_PCSX, EIGHTFOLD_PCSX, EIGHTFOLD)
                           for v in reg.values() if v[0] == m[1]), "")
            d = sess.get(f"https://{m[1]}/api/pcsx/position_details", timeout=TIMEOUT,
                         params={"position_id": m[2], "domain": domain, "hl": "en", **ms}).json()
            return _html_text((d.get("data") or {}).get("jobDescription"))
        host = re.match(r"https?://([^/]+)(/.*)?$", url or "")
        if host and re.search(r"myworkday(jobs|site)\.com$", host[1]):
            parts = [x for x in (host[2] or "").split("/") if x]
            i = parts.index("job")
            if host[1].endswith("myworkdaysite.com"):
                tenant, site = parts[i - 2], parts[i - 1]
            else:
                tenant, site = host[1].split(".")[0], parts[i - 1]
            d = requests.get(f"https://{host[1]}/wday/cxs/{tenant}/{site}/job/{'/'.join(parts[i + 1:])}",
                             headers={**UA, "Accept": "application/json"}, timeout=TIMEOUT).json()
            return _html_text((d.get("jobPostingInfo") or {}).get("jobDescription"))
        if host and host[1].endswith("oraclecloud.com"):
            m = re.search(r"/sites/([^/]+)/job/(\d+)", url)
            d = requests.get(f"https://{host[1]}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails",
                             params={"onlyData": "true", "expand": "all",
                                     "finder": f'ById;Id="{m[2]}",siteNumber={m[1]}'},
                             headers={**UA, "Accept": "application/json"}, timeout=TIMEOUT).json()
            it = (d.get("items") or [{}])[0]
            return _html_text(" ".join(it.get(k) or "" for k in (
                "ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")))
        if url:
            page = requests.get(url, headers=_BROWSER_UA, timeout=TIMEOUT).text
            for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
                try:
                    data = json.loads(block.strip())
                except Exception:
                    continue
                for d in data if isinstance(data, list) else [data]:
                    if isinstance(d, dict) and d.get("description"):
                        return _html_text(d["description"])
            return _html_text(page)
    except Exception as e:
        print(f"  ! job text {jid}: {e}", file=sys.stderr)
    return ""


# New Zealand roles must be TEMPORARY (user, 2026-10-11): fixed or max term,
# contract or contract-to-hire, parental-leave cover, secondment, casual.
# Permanent roles, and postings that don't say, are left out. A title or an
# explicit "Worker type:/Job type:" label decides first; otherwise the
# description's wording does. Robert Half's NZ rows carry their own type tag.
_TEMP_TITLE_RE = re.compile(r"fixed[\s-]?term|\bftc\b|max(?:imum)?[\s-]?term|\bcontract\b|contract[\s-]to[\s-]hire"
                            r"|temporar|\btemp\b|\bcasual\b|secondment|(?:parental|maternity)(?: leave)? cover"
                            r"|\d+[\s-]?months?\b", re.I)
_TYPE_LABEL_RE = re.compile(r"(?:worker|job|work|employment|contract) type\s*:?\s*(permanent|fixed|maximum|max|"
                            r"temporary|temp|contract|casual|secondment)", re.I)
_TEMP_TEXT_RE = re.compile(r"fixed[\s-]?term|\bftc\b|maximum[\s-]term|(?:parental|maternity)(?: leave)? cover"
                           r"|secondment|temporary (?:role|position|contract|assignment|opportunity)"
                           r"|\d+[\s-]?months? (?:contract|role|position|opportunity|assignment)"
                           r"|contract (?:role|position|opportunity|assignment)|casual (?:role|position|employ)", re.I)
_PERM_TEXT_RE = re.compile(r"permanent[,\s]+(?:full|part)[\s-]?time|permanent (?:role|position|opportunity|job)"
                           r"|direct hire", re.I)


def nz_temp_ok(r):
    title = r["title"]
    if r["id"].endswith("-nzen"):            # Robert Half NZ: " · Contract" / " · Direct hire"
        ok = bool(re.search(r"· contract", title, re.I))
        why = "agency tag"
    elif _TEMP_TITLE_RE.search(title):
        ok, why = True, "title"
    else:
        text = job_text(r)
        lab = _TYPE_LABEL_RE.search(text)
        if lab:
            ok, why = lab.group(1).lower() != "permanent", f"label {lab.group(1)}"
        elif _TEMP_TEXT_RE.search(text):
            ok, why = True, f"text '{_TEMP_TEXT_RE.search(text).group(0)}'"
        elif _PERM_TEXT_RE.search(text):
            ok, why = False, "text permanent"
        else:
            ok, why = False, "type not stated" if text else "description unreadable"
    print(f"  NZ temp check: {r['firm']} | {title[:60]} -> {why} -> {'keep' if ok else 'drop'}")
    if ok and not r["id"].endswith("-nzen") and not _TEMP_TITLE_RE.search(title):
        r["title"] = f"{title} · Temporary"   # so the board shows why it's there
    return ok


def nz_senior_ok(r):
    yrs = min_years(job_text(r))
    ok = yrs is not None and yrs <= NZ_SENIOR_MAX_YEARS
    print(f"  NZ senior check: {r['firm']} | {r['title'][:60]} -> "
          f"{'no years stated' if yrs is None else f'{yrs}+ yrs'} -> {'keep' if ok else 'drop'}")
    return ok


# ---------------------------------------------------------------- filter/dedupe
def metro_of(loc):
    l = loc.lower()
    for m, needles in METROS.items():
        if any(n in l for n in needles):
            return m
    if bay_area_city(loc):
        return "SF / Bay Area"
    if _NY_STATE_RE.search(loc):
        return "NY + Jersey City"
    if _IL_STATE_RE.search(loc):
        return "Chicago"
    if _LA_GUARDED_RE.search(loc):
        return "Los Angeles"
    if _SD_AMBIG_RE.search(loc) and not _NOT_SD_RE.search(loc):
        return "San Diego"
    if is_nz(loc):
        return NZ_METRO
    return None


# New Zealand is one bucket for the whole country (added 2026-10-11): the
# market is small and most of its finance roles sit in Auckland and Wellington.
NZ_METRO = "New Zealand"
_NZ_NAMED_RE = re.compile(r"new zealand|aotearoa|\bnz\b", re.I)
_NZ_CITY_RE = re.compile(r"auckland|wellington|christchurch|tauranga|dunedin|queenstown"
                         r"|palmerston north|new plymouth|whangarei|invercargill|rotorua", re.I)
# Wellington, FL / Queenstown, MD / Christchurch, Dorset / Wellington Street,
# Toronto: a bare city name only counts when nothing else in the string places
# it outside New Zealand ("City, ST" US state codes included).
_NOT_NZ_RE = re.compile(r"united states|\busa?\b|florida|kansas|colorado|ohio|texas|utah|maryland"
                        r"|united kingdom|\buk\b|england|dorset|australia|\bau\b|\bnsw\b"
                        r"|sydney|melbourne|brisbane|perth|canada|ontario|toronto"
                        r"|wellington (?:street|st\b|road|rd\b|ave)", re.I)
_US_STATE_RE = re.compile(r",\s*(?!NZ\b)[A-Z]{2}\b")
_AU_RE = re.compile(r"australia|\bau\b|\bnsw\b|\bvic\b|\bqld\b|sydney|melbourne|brisbane"
                    r"|perth|adelaide|canberra", re.I)


def is_nz(loc):
    return bool(_NZ_NAMED_RE.search(loc) or (_NZ_CITY_RE.search(loc) and not _NOT_NZ_RE.search(loc)
                                               and not _US_STATE_RE.search(loc)))


def nz_metro(firm, loc):
    """Metro for an NZ_FIRMS row: New Zealand or nothing. NZ-headquartered firms
    label offices by suburb ("Newmarket - 277"), so anything not in Australia
    counts; the global ones (NZ_GLOBAL) must name New Zealand or an NZ city."""
    if is_nz(loc):
        return NZ_METRO
    if (firm not in NZ_GLOBAL and loc and not _AU_RE.search(loc) and not _NOT_NZ_RE.search(loc)
            and not _US_STATE_RE.search(loc) and not metro_of(loc)):
        return NZ_METRO
    return None


# Fintech + fashion firms (added 2026-09-30): Ms Tian wants Product and
# go-to-market roles there, not analyst/associate banking titles. Seniority cuts
# (EXCLUDE, _SENIOR_RE, part-time) still apply; store/boutique roles (the bulk
# of every luxury board) and engineering/design are dropped.
PRODUCT_GTM_FIRMS = {
    "LVMH", "Richemont", "Kering", "Estée Lauder", "Tapestry", "Moncler", "Prada",
    "On Holding",
    "Stripe", "Brex", "Chime", "Ramp", "Plaid", "Rogo", "Bastion", "Galaxy Digital",
    "Xero", "Airwallex", "Sharesies",                    # New Zealand fintech
    "Christie's", "Sotheby's", "Phillips", "Bonhams", "Doyle",
    "Freeman's | Hindman", "Rago | Wright",
    # 2026-10-22
    "Block", "Ripple", "Carta", "Gusto", "Addepar", "Robinhood", "SoFi", "Mercury",
    "Coinbase", "Affirm", "Betterment", "Paxos", "Column", "Kalshi", "Polymarket",
    "PVH", "Saks Global", "Rent the Runway", "Chanel",
    # 2026-10-23 (Los Angeles)
    "Skims", "FIGS", "ANINE BING", "GOAT", "Reformation", "David Zwirner",
    "Fashionphile",                                      # 2026-10-23, Carlsbad luxury resale
    # 2026-10-23 (Bay Area)
    "Visa", "PayPal", "Intuit", "Wealthfront", "Upstart", "LendingClub", "Marqeta", "Bill.com",
    "Kraken", "Anchorage Digital",
    "Gap Inc.", "Levi Strauss & Co.", "The RealReal", "Stitch Fix",
}
# Auction houses also keep analyst/associate titles (client success, finance
# services), since they sit between finance and luxury, plus their entry-level
# cataloguer and sale/department coordinator seats.
AUCTION_HOUSES = {"Christie's", "Sotheby's", "Phillips", "Bonhams", "Doyle", "Freeman's | Hindman",
                  "Rago | Wright",
                  "David Zwirner"}   # galleries take the same rule (2026-10-23)
# Venture firms (a16z, added 2026-10-07) keep analyst/associate titles AND
# Product/GTM ones (growth, partnerships, marketing). a16z prefixes every title
# with its internal level ("Partner 16, …"), which is not a seniority signal.
VC_FIRMS = {"a16z", "Sequoia Capital", "Lightspeed", "8VC", "Y Combinator",   # more added 2026-10-22
            "Bessemer Venture Partners", "Battery Ventures"}
VC_MAX_AGE_DAYS = 90   # dream firm: roles stay open longer and she wants them all (user, 2026-10-07)
AUCTION_TITLES = TITLES + ["cataloguer", "cataloger", "coordinator"]
_PRODUCT_GTM_RE = re.compile(
    r"\bproduct\b|go[\s-]to[\s-]market|\bgtm\b|business development|\bpartnerships?\b"
    r"|\bpartner (?:manager|success|marketing)|account (?:executive|manager)|\bsales\b"
    r"|\bgrowth\b|\bmarketing\b|merchandis|\bwholesale\b|\bcommercial\b|\bplanner\b"
    r"|revenue operations|\brevops\b|business operations|\bbizops\b"
    r"|strategy (?:&|and) operations|customer success|investor relations", re.I)
_PRODUCT_GTM_EXCLUDE_RE = re.compile(
    r"client advis|sales (?:associate|advisor|support|professional|lead|and service|& service)"
    r"|beauty advisor|\bstore\b|boutique|\bstock\b|key ?holder|cashier|visual merchandis"
    r"|sales assistant|merchandise operations"           # department-store floor (Saks, Bergdorf)
    r"|\bsupervisor\b"                                   # store shift leads (Reformation, Skims)
    r"|retail sales"                                     # store sales floor (Fashionphile)
    r"|executive assistant"                              # admin seat on a GTM team (Intuit)
    r"|\bartist\b|ambassador|engineer|designer|\bstaff\b|\blead\b|group product|counsel"
    r"|seasonal|day of auction|\btemporary\b|\btemp\b|fixed[\s-]term|freelance"
    # GTM-adjacent support functions that aren't Product/GTM work themselves
    r"|recruit|sourcer|talent acquisition|people (?:business )?partner|accountant"
    r"|compliance|technical account|support specialist", re.I)


# Account Executive roles are quota-carrying senior sales seats, and fintech
# "Specialist" and fintech/fashion "Manager" titles are too senior for her
# (user, 2026-10-01).
_ACCOUNT_EXEC_RE = re.compile(r"account exec", re.I)
_SPECIALIST_RE = re.compile(r"specialist", re.I)
_MANAGER_RE = re.compile(r"(?<!assistant )(?<!associate )manager", re.I)  # Assistant/Associate Manager stay
# Broker-dealers whose boards are mostly advisor seats (added 2026-10-23): their
# "Business Development Associate" recruits advisors, and Associate Advisor /
# Financial Representative / branch Client Service Associate roles are sales or
# advisor-support seats, not analyst work.
ADVISOR_NETWORK_FIRMS = {"LPL Financial"}
_ADVISOR_SEAT_RE = re.compile(r"business development|advis|financial (?:representative|consultant)"
                              r"|client service associate|wealth associate|banking service", re.I)


# Agency boards list every field (IT help desk, payroll, clinical…), so agency
# roles must also be in a finance field. Accounting/AP/payroll seats are left out.
_AGENCY_FIELD_RE = re.compile(
    r"financ|fp&a|\binvestment|\bcredit\b|\brisk\b|compliance|\bkyc\b|\baml\b|anti[\s-]money"
    r"|regulatory|\boperations\b|treasury|\bfunds?\b|portfolio|\btrade\b|trading|settlement"
    r"|reconciliation|valuation|\bbank|\bloan|lending|wealth|capital markets|equity|m&a|\bdeal"
    r"|underwrit|business analyst|\bresearch\b|strategy|\bpricing\b|\baudit|asset management", re.I)
_AGENCY_EXCLUDE_RE = re.compile(
    r"payroll|help ?desk|service desk|desktop|\bit\b|accounts (?:payable|receivable)|billing"
    r"|collections?\b|\bhr\b|human resources|recruit|clinical|medical|warehouse|supply chain"
    r"|procurement|inventory|\btax\b|counsel|salesforce|\berp\b|workday|functional consultant"
    r"|\blead\b|(?<!assistant )(?<!associate )manager"
    r"|regulatory affairs|biomarker|laborator|\blab\b|\bcmc\b", re.I)
# Agency searches are radius-based (White Plains, Newburgh, North Chicago, South
# San Francisco…), so an agency row's city must itself be a metro city.
_AGENCY_CITIES = {
    "new york": "NY + Jersey City", "new york city": "NY + Jersey City", "nyc": "NY + Jersey City",
    "manhattan": "NY + Jersey City", "jersey city": "NY + Jersey City",
    "chicago": "Chicago",
    **{c.lower(): "SF / Bay Area" for c in BAY_AREA_CITIES},
    **{c: "Los Angeles" for c in METROS["Los Angeles"]},
    "san diego": "San Diego", "la jolla": "San Diego", "carlsbad": "San Diego",
    "del mar": "San Diego", "sorrento valley": "San Diego",
}


def agency_metro(loc):
    if _LA_GUARDED_RE.match(loc.replace("(Remote)", "").strip()):   # "Pasadena, CA" but not "Long Beach, NY"
        return "Los Angeles"
    m = _AGENCY_CITIES.get(loc.split(",")[0].replace("(Remote)", "").strip().lower())
    if m == "SF / Bay Area" and _BAY_AMBIG_RE.search(loc) and not _CA_STATE_RE.search(loc):
        return None   # Oakland, NJ / Berkeley, MO…
    return m


def title_ok(firm, title, nz=False, allow_senior=False):
    """`nz`: a New Zealand row, where "Graduate" titles count too (NZ firms hire
    entry level through graduate programmes; user, 2026-10-11). `allow_senior`
    lets "Senior"/"Sr" through (VP grades never) so collect() can check the
    posting's experience ask instead (nz_senior_ok)."""
    t = title.lower()
    senior = _VP_RE if allow_senior else _SENIOR_RE
    if any(x in t for x in EXCLUDE) or _PART_TIME_RE.search(title) or senior.search(title):
        return False
    if _ACCOUNT_EXEC_RE.search(title):
        return False
    if firm in ADVISOR_NETWORK_FIRMS and _ADVISOR_SEAT_RE.search(title):
        return False
    titles = TITLES + ["graduate"] if nz else TITLES
    if firm in AGENCY_FIRMS:
        return (bool(_AGENCY_FIELD_RE.search(title)) and not _AGENCY_EXCLUDE_RE.search(title)
                and any(k in t for k in titles))
    if _SPECIALIST_RE.search(title) and segment_of(firm) == "fintech":
        return False
    if _MANAGER_RE.search(title) and segment_of(firm) in ("fintech", "fashion"):
        return False
    if firm in VC_FIRMS:
        return any(k in t for k in TITLES) or (
            bool(_PRODUCT_GTM_RE.search(title)) and not _PRODUCT_GTM_EXCLUDE_RE.search(title))
    if firm in PRODUCT_GTM_FIRMS:
        if _PRODUCT_GTM_EXCLUDE_RE.search(title):
            return False
        return bool(_PRODUCT_GTM_RE.search(title)) or (firm in AUCTION_HOUSES and any(k in t for k in AUCTION_TITLES))
    kws = TITLES_TRADING if firm in TRADING_FIRMS else TITLES
    if firm in NZ_FIRMS and _FIRM_CAT.get(firm) == "Banks":
        kws = ["analyst", "associate"]   # an NZ bank "Consultant" is a branch role
    if nz:
        kws = kws + ["graduate"]
    return any(k in t for k in kws)


MAX_AGE_DAYS = 30


def age_ok(posted_date, max_days=None):
    """Drop listings we KNOW are older than MAX_AGE_DAYS. Rows with no post date
    (Workday/Citi/Citadel/Radancy) can't be aged, so they're kept — we only
    exclude ones proven stale (from Greenhouse `first_published` / Ashby
    `publishedAt`)."""
    if not posted_date:
        return True
    try:
        d = datetime.strptime(posted_date[:10], "%Y-%m-%d").date()
    except Exception:
        return True
    return (datetime.now(timezone.utc).date() - d).days <= (max_days or MAX_AGE_DAYS)


# ---------------------------------------------------------------- parallel fetch
# Each run checks several hundred boards. Done one after another that took
# 35-60 min, nearly all of it waiting on slow sites, so the newsletter missed
# 9am (2026-11-18). Boards are now fetched FETCH_WORKERS at a time. A task's
# `key` names the server it hits; at most KEY_LIMITS[key prefix] (else
# DEFAULT_KEY_LIMIT) tasks share a key at once, so one ATS host never sees a
# burst bigger than it did from a sequential run times that limit. Workday is
# keyed per data center (wd1, wd5, ...), the shared hosts that send the 429s.
FETCH_WORKERS = int(os.environ.get("FETCH_WORKERS") or 12)
KEY_LIMITS = {"workday": 3, "wdsite": 2, "greenhouse": 6, "ashby": 4, "lever": 4,
              "smartrecruiters": 3}
DEFAULT_KEY_LIMIT = 2


def task(family, firm, key, fn, *args, **kw):
    """One board fetch for run_parallel: fn(firm, *args, **kw) -> rows."""
    return (family, firm, key, lambda: fn(firm, *args, **kw))


def run_parallel(tasks, workers=None):
    """Run fetch tasks on a thread pool, honouring the per-key limits. Returns
    every row in task order (the same order the old sequential loops produced,
    so de-dupe keeps the same first copy). Logs each board's row count and time
    as it finishes, then the slowest boards."""
    import threading
    from collections import defaultdict
    # Keys must be strings: a registry's first value is sometimes a list.
    pending = [(i, (fam, firm, key if isinstance(key, str) else repr(key), fn))
               for i, (fam, firm, key, fn) in enumerate(tasks)]
    results, active = [None] * len(tasks), defaultdict(int)
    cond = threading.Condition()

    def cap(key):
        return KEY_LIMITS.get(key.split(":")[0], DEFAULT_KEY_LIMIT)

    def worker():
        while True:
            with cond:
                while True:
                    if not pending:
                        return
                    pick = next((n for n, (_, t) in enumerate(pending) if active[t[2]] < cap(t[2])), None)
                    if pick is not None:
                        break
                    cond.wait()
                i, (family, firm, key, thunk) = pending.pop(pick)
                active[key] += 1
            t0 = time.monotonic()
            try:
                rows = thunk() or []
            except Exception as e:          # fetchers catch their own errors; belt and braces
                print(f"  ! {family} {firm}: {e}", file=sys.stderr, flush=True)
                rows = []
            secs = time.monotonic() - t0
            print(f"  {family:<16}{firm:<30}{len(rows):>5}{secs:>7.1f}s", flush=True)
            with cond:
                active[key] -= 1
                results[i] = (rows, secs, f"{family} {firm}")
                cond.notify_all()

    start = time.monotonic()
    threads = [threading.Thread(target=worker, daemon=True)
               for _ in range(min(workers or FETCH_WORKERS, len(tasks)) or 1)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    # A scheduler bug must fail the run, never pass off a partial board list as
    # complete (trends would read every missing role as taken down).
    missing = [t[1] for t, r in zip(tasks, results) if r is None]
    if missing:
        raise RuntimeError(f"run_parallel: {len(missing)} boards never ran: {missing[:10]}")
    slow = sorted(results, key=lambda r: -r[1])[:10]
    print(f"Fetched {len(tasks)} boards in {time.monotonic() - start:.0f}s. Slowest: "
          + ", ".join(f"{name} {secs:.0f}s" for _, secs, name in slow), flush=True)
    return [row for r in results if r for row in r[0]]


def _phenom_kw(f, host, country, lang):
    """Phenom fetch with PHENOM_KEYWORDS' server-side search + title check."""
    kw = PHENOM_KEYWORDS.get(f, "")
    rows = fetch_phenom(f, host, country, lang, keywords=kw)
    return [r for r in rows if kw.lower() in r["title"].lower()] if kw else rows


def collect():
    print("Fetching boards…", flush=True)
    T = ([task("Greenhouse", f, "greenhouse", fetch_greenhouse, tok) for f, tok in GREENHOUSE.items()]
         + [task("Ashby", f, "ashby", fetch_ashby, nm) for f, nm in ASHBY.items()]
         + [task("Jibe", f, host, fetch_jibe, host) for f, host in JIBE.items()]
         + [task("Pinpoint", f, host, fetch_pinpoint, host) for f, host in PINPOINT.items()]
         + [task("Oracle", f, host, fetch_oracle, host, num, name) for f, (host, num, name) in ORACLE.items()]
         + [task("HRM Direct", f, host, fetch_hrmdirect, host) for f, host in HRMDIRECT.items()]
         + [task("PageUp", f, host, fetch_pageup, host, locale) for f, (host, locale) in PAGEUP.items()]
         + [task("iCIMS", f, host, fetch_icims, host) for f, host in ICIMS.items()]
         + [task("Workday", f, f"workday:{dc}", fetch_workday, t, dc, s, facets=WORKDAY_FACETS.get(f),
                 expand_locations=f in WORKDAY_EXPAND_LOCATIONS) for f, (t, dc, s) in WORKDAY.items()]
         + [task("Workday site", f, f"wdsite:{dc}", fetch_workday_site, dc, t, s)
            for f, (dc, t, s) in WORKDAY_SITE.items()]
         + [task("Goldman", "Goldman Sachs", "goldman", fetch_goldman),
            task("Citadel", "Citadel Securities", "citadel", fetch_citadel)]
         + [task("Radancy", f, host, fetch_radancy, host, f.lower().split()[0]) for f, host in RADANCY.items()]
         + [task("Phenom", f, host, _phenom_kw, host, country, lang)
            for f, (host, country, lang) in PHENOM.items()]
         + [task("Eightfold", f, host, fetch_eightfold, host, domain, loc)
            for f, (host, domain, loc) in EIGHTFOLD.items()]
         + [task("Eightfold pcsx", f, host, fetch_eightfold_pcsx, host, domain, loc)
            for f, (host, domain, loc) in EIGHTFOLD_PCSX.items()]
         + [task("SuccessFactors", f, host, fetch_successfactors, host) for f, host in SUCCESSFACTORS.items()]
         + [task("Jobvite", f, "jobvite", fetch_jobvite, slug) for f, slug in JOBVITE.items()]
         + [task("BambooHR", f, sub, fetch_bamboohr, sub) for f, sub in BAMBOOHR.items()]
         + [task("Paylocity", f, "paylocity", fetch_paylocity, guid) for f, guid in PAYLOCITY.items()]
         + [task("Lever", f, "lever", fetch_lever, slug) for f, slug in LEVER.items()]
         + [task("JazzHR", f, sub, fetch_jazzhr, sub) for f, sub in JAZZHR.items()]
         + [task("Oleeo", f, host, fetch_oleeo, host, boards, relevant=lambda t, f=f: title_ok(f, t))
            for f, (host, boards) in OLEEO.items()]
         + [("Rago", "Rago | Wright", "rago", fetch_rago),
            task("LVMH", "LVMH", "lvmh", fetch_lvmh)]
         + [task("Agency", f, f.lower().replace(" ", ""), fetch)
            for f, fetch in (("Robert Half", fetch_robert_half), ("Randstad", fetch_randstad),
                             ("Michael Page", fetch_michael_page), ("Aston Carter", fetch_aston_carter))]
         + nz_tasks())
    raw = run_parallel(T)
    # `raw` (every posting each feed returned, before our filters) lets the
    # trends tracker tell a role the firm took down from one we filtered out.
    return filter_rows(raw), raw


def filter_rows(raw):
    """Metro + title + age filters and de-dupe; returns the board's rows."""
    kept, seen = [], set()
    for r in raw:
        if r["firm"] in NZ_FIRMS:
            m = nz_metro(r["firm"], r["location"])
        elif r["firm"] in AGENCY_FIRMS:
            # Robert Half's NZ site (ids end "-nzen"): the whole country is the metro
            m = NZ_METRO if r["id"].endswith("-nzen") else agency_metro(r["location"])
        else:
            m = metro_of(r["location"])
        if (not m or r["id"] in seen
                or not age_ok(r.get("posted_date"), VC_MAX_AGE_DAYS if r["firm"] in VC_FIRMS else None)):
            continue
        nz = m == NZ_METRO
        # NZ titles are judged without their temp wording ("12 Month FTC",
        # "Contract"), which the Product/GTM rule would otherwise reject.
        t = _TEMP_TITLE_RE.sub(" ", r["title"]).strip(" -|·,()") if nz else r["title"]
        ok = title_ok(r["firm"], t, nz=nz)
        if (not ok and nz and _SR_RE.search(t)
                and title_ok(r["firm"], t, nz=True, allow_senior=True)):
            ok = nz_senior_ok(r)
        if ok and nz:
            ok = nz_temp_ok(r)
        if ok:
            seen.add(r["id"]); r["metro"] = m; kept.append(r)
    return kept


# ---------------------------------------------------------------- supabase
# columns added 2026-11-07 (schema_pay_reposts.sql); a push to a table that
# doesn't have them yet retries without them
NEW_JOB_COLS = ("pay_min", "pay_max", "pay_period", "repost_count", "orig_first_seen")


def push_supabase(rows, table="jobs", apps_table="applications", max_age_days=None, prune_firms=(),
                  keep_firms=()):
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY")
    if not (url and key):
        print("Supabase env not set — skipping DB upsert."); return
    endpoint = f"{url}/rest/v1/{table}?on_conflict=id"
    headers = {"apikey": key, "Authorization": f"Bearer {key}",
               "Content-Type": "application/json",
               "Prefer": "resolution=merge-duplicates,return=minimal"}
    # Stamp every row from THIS run with one shared timestamp. The upsert writes
    # updated_at on both inserts and merge-duplicates, so after the push every
    # currently-live listing carries `run_ts` while anything left over from an
    # earlier run keeps its older timestamp — that's how the reconcile below
    # spots the roles a firm has since delisted.
    run_ts = datetime.now(timezone.utc).isoformat()
    # upsert in chunks — a network/HTTP failure here must not crash the run
    # (the JSON/CSV are already written; a daily cron should exit cleanly).
    strip = False   # set once the table turns out to lack the 2026-11-07 columns
    for i in range(0, len(rows), 200):
        chunk = [{**r, "updated_at": run_ts} for r in rows[i:i+200]]
        try:
            for attempt in (0, 1):
                body = [{k: v for k, v in c.items() if k not in NEW_JOB_COLS} for c in chunk] if strip else chunk
                r = requests.post(endpoint, headers=headers, data=json.dumps(body), timeout=TIMEOUT)
                # PGRST204: a column we send isn't in the table yet (schema_pay_reposts.sql
                # not run). Push without the new columns rather than lose the day.
                if r.status_code == 400 and "PGRST204" in r.text and not strip:
                    print("  ! new columns missing — run schema_pay_reposts.sql; pushing without them",
                          file=sys.stderr)
                    strip = True
                    continue
                break
        except Exception as e:
            print(f"  ! supabase request failed: {e}", file=sys.stderr); continue
        if r.status_code >= 300:
            print(f"  ! supabase {r.status_code}: {r.text[:200]}", file=sys.stderr)
        else:
            print(f"  upserted {len(chunk)} rows")

    # Un-flag "new" on every row this run didn't refresh. The upsert only rewrites
    # is_new for live listings, so a role that was new on an earlier day and then
    # dropped out of the pull (delisted but kept for its tracker entry, or its
    # firm's fetch came back empty) kept is_new=true forever and showed up under
    # "New today" weeks later. No trigger touches updated_at, so the reconcile
    # below still sees these rows as stale.
    try:
        p = requests.patch(f"{url}/rest/v1/{table}",
                           headers={**headers, "Prefer": "return=minimal"},
                           params={"is_new": "eq.true", "updated_at": f"lt.{run_ts}"},
                           data=json.dumps({"is_new": False}), timeout=TIMEOUT)
        if p.status_code >= 300:
            print(f"  ! supabase clear is_new {p.status_code}: {p.text[:150]}", file=sys.stderr)
    except Exception as e:
        print(f"  ! supabase clear is_new failed: {e}", file=sys.stderr)

    # Reconcile: drop listings that have vanished from a firm's source since we
    # last saw them (delisted / filled). A row is stale if its firm appeared in
    # THIS run but the row itself wasn't refreshed (updated_at < run_ts). We only
    # prune firms that returned at least one row this run, so a transient fetch
    # failure — which yields zero rows for that firm — can never wipe its whole
    # board. This is what finally ages out undated Workday/Radancy/iCIMS/etc.
    # rows: their posted_date is null, so the DATED purge below can never reach
    # them, and before this a delisted Workday role lingered on the dashboard
    # indefinitely.
    #
    # Never delete a job that has a tracker entry: applications.job_id is
    # `on delete cascade`, so pruning a delisted/filtered/aged-out role would
    # silently erase the user's application record with it. If the lookup
    # fails we skip both deletes rather than risk it.
    try:
        a = requests.get(f"{url}/rest/v1/{apps_table}", headers=headers,
                         params={"select": "job_id"}, timeout=TIMEOUT)
        a.raise_for_status()
        tracked = sorted({x["job_id"] for x in a.json() if x.get("job_id")})
    except Exception as e:
        print(f"  ! applications lookup failed, skipping prune: {e}", file=sys.stderr)
        return
    keep = ({"id": "not.in.(" + ",".join(json.dumps(i) for i in tracked) + ")"}
            if tracked else {})
    # prune_firms: firms whose feed worked but whose every role a late filter
    # dropped, so they have no row here yet their old rows should still go.
    # keep_firms: boards that errored this run (partly fetched at best) — skip.
    for firm in sorted(({r["firm"] for r in rows} | set(prune_firms)) - set(keep_firms)):
        try:
            d = requests.delete(f"{url}/rest/v1/{table}",
                                headers={**headers, "Prefer": "return=minimal"},
                                params={"firm": f"eq.{firm}", "updated_at": f"lt.{run_ts}",
                                        **keep},
                                timeout=TIMEOUT)
            if d.status_code >= 300:
                print(f"  ! supabase reconcile {firm} {d.status_code}: {d.text[:150]}",
                      file=sys.stderr)
        except Exception as e:
            print(f"  ! supabase reconcile {firm} failed: {e}", file=sys.stderr)

    # Purge stale DATED listings so the DB honors the <=MAX_AGE_DAYS rule. Only
    # rows with a posted_date older than the cutoff are removed — undated rows
    # (Workday/Citi/Citadel/Radancy) have null posted_date, which never matches
    # `lt`, so they're left untouched. Filtered delete, never a blanket wipe.
    # VC_FIRMS get their own longer window (VC_MAX_AGE_DAYS).
    today = datetime.now(timezone.utc).date()
    vc = "(" + ",".join(json.dumps(f) for f in sorted(VC_FIRMS)) + ")"
    for firm_q, days in ((f"not.in.{vc}", max_age_days or MAX_AGE_DAYS),
                         (f"in.{vc}", VC_MAX_AGE_DAYS)):
        cutoff = (today - timedelta(days=days)).isoformat()
        try:
            d = requests.delete(f"{url}/rest/v1/{table}",
                                headers={**headers, "Prefer": "return=minimal"},
                                params={"posted_date": f"lt.{cutoff}", "firm": firm_q, **keep},
                                timeout=TIMEOUT)
            if d.status_code < 300:
                print(f"  purged listings posted before {cutoff} (firm {firm_q[:7]})")
            else:
                print(f"  ! supabase purge {d.status_code}: {d.text[:150]}", file=sys.stderr)
        except Exception as e:
            print(f"  ! supabase purge failed: {e}", file=sys.stderr)


def flag_taken_down(raw, today, table="jobs", apps_table="applications"):
    """Mark tracked roles the firm has taken down (added 2026-11-07).

    Tracked roles stay in the jobs table after they leave the board (so the
    tracker keeps them). Here each one is checked against `raw`, everything the
    feeds returned today before our filters: a role whose firm's feed worked
    but which is no longer in it, under its id or (for boards that re-key)
    its firm/title/location, gets taken_down_on = today. One that comes back
    is cleared. Returns every tracked row with taken_down_on set, plus its
    status, for the newsletter; [] if Supabase isn't set up or the column is
    missing (schema_pay_reposts.sql not run)."""
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY")
    if not (url and key):
        return []
    h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
         "Prefer": "return=minimal"}
    raw_ids = {r["id"] for r in raw}
    raw_keys = {_repost_key(r) for r in raw if r.get("title") and r.get("location") is not None}
    ok_firms = {r["firm"] for r in raw}
    try:
        a = requests.get(f"{url}/rest/v1/{apps_table}", headers=h,
                         params={"select": "job_id,status"}, timeout=TIMEOUT)
        a.raise_for_status()
        status = {x["job_id"]: x["status"] for x in a.json() if x.get("job_id")}
        rows, ids = [], sorted(status)
        for i in range(0, len(ids), 100):
            q = requests.get(f"{url}/rest/v1/{table}", headers=h, timeout=TIMEOUT, params={
                "select": "id,firm,title,location,url,metro,taken_down_on",
                "id": "in.(" + ",".join(json.dumps(x) for x in ids[i:i + 100]) + ")"})
            q.raise_for_status()
            rows += q.json()
    except Exception as e:
        print(f"  takedown check skipped ({type(e).__name__}: run schema_pay_reposts.sql if the column is missing)",
              file=sys.stderr)
        return []
    down, back = [], []
    for j in rows:
        if j["firm"] not in ok_firms:
            continue   # feed failed today: can't tell
        listed = j["id"] in raw_ids or _repost_key({**j, "location": j.get("location") or ""}) in raw_keys
        if not listed and not j.get("taken_down_on"):
            down.append(j["id"]); j["taken_down_on"] = today
        elif listed and j.get("taken_down_on"):
            back.append(j["id"]); j["taken_down_on"] = None
    for ids_, val in ((down, today), (back, None)):
        for i in range(0, len(ids_), 100):
            try:
                p = requests.patch(f"{url}/rest/v1/{table}", headers=h, timeout=TIMEOUT,
                                   params={"id": "in.(" + ",".join(json.dumps(x) for x in ids_[i:i + 100]) + ")"},
                                   data=json.dumps({"taken_down_on": val}))
                if p.status_code >= 300:
                    print(f"  ! takedown flag {p.status_code}: {p.text[:150]}", file=sys.stderr)
            except Exception as e:
                print(f"  ! takedown flag failed: {e}", file=sys.stderr)
    if down or back:
        print(f"  tracked roles taken down today: {len(down)}; back up: {len(back)}")
    return [{**j, "status": status.get(j["id"])} for j in rows if j.get("taken_down_on")]


def pay_label(j):
    """"$85k–$105k", "$95k", "$30–44/hr" or "" (same format as the boards)."""
    lo, hi, per = j.get("pay_min"), j.get("pay_max"), j.get("pay_period")
    if not lo:
        return ""
    if per == "hour":
        return f"${lo}/hr" if lo == hi else f"${lo}–{hi}/hr"
    k = lambda v: f"${round(v / 1000)}k"
    return k(lo) if lo == hi else f"{k(lo)}–{k(hi)}"


_TAKEN_STATUS = {"interested": "you hadn't applied yet", "applied": "you applied", "interview": "you're interviewing"}


def takedowns_html(gone, ink, soft, line, accent, label_font, body_font):
    """Newsletter block: tracked roles the firm took down since the last digest."""
    if not gone:
        return ""
    items = "".join(
        f'<div style="padding:6px 0;border-bottom:1px solid {line}">'
        f'<span style="font-family:{label_font};font-size:10px;letter-spacing:.06em;text-transform:uppercase;'
        f'color:{accent}">{_esc(j["firm"])}</span> '
        f'<span style="font-family:{body_font};font-size:14px;font-weight:600;color:{ink}">{_esc(j["title"])}</span>'
        f'<span style="font-family:{body_font};font-size:12.5px;color:{soft}"> · {_TAKEN_STATUS[j["status"]]}</span></div>'
        for j in gone[:10])
    n_int = sum(j["status"] == "interested" for j in gone)
    head = (f"{n_int} role{'s' if n_int != 1 else ''} you saved came down before you applied"
            if n_int else "Postings you applied to have closed")
    return (f'<tr><td style="padding:14px 34px 4px"><div style="border:1px solid {line};border-left:3px solid {accent};'
            f'border-radius:10px;padding:8px 14px 10px">'
            f'<div style="font-family:{label_font};font-size:11px;letter-spacing:.1em;text-transform:uppercase;'
            f'color:{accent};padding-bottom:4px">⚠ Taken down · {_esc(head)}</div>{items}</div></td></tr>')


def takedowns_text(gone):
    if not gone:
        return []
    lines = ["", "Taken down (tracked roles the firm removed):"]
    lines += [f"  • {j['firm']} — {j['title']} · {_TAKEN_STATUS[j['status']]}" for j in gone[:10]]
    return lines


def takedowns_for_digest(taken, today):
    """Tracked roles taken down since the last digest (Monday also covers
    Sunday, whose digest is a rest note), Interested ones first."""
    d = datetime.strptime(today, "%Y-%m-%d")
    since = (d - timedelta(days=1 if d.weekday() == 0 else 0)).strftime("%Y-%m-%d")
    rank = {"interested": 0, "applied": 1, "interview": 2}
    return sorted((j for j in taken or [] if (j.get("taken_down_on") or "") >= since
                   and j.get("status") in rank),
                  key=lambda j: (rank[j["status"]], j["firm"], j["title"]))


# ---------------------------------------------------------------- hiring trends
# Per day, per (firm, metro): how many roles were posted, how many the firm took
# down, and how many are live. The running record lives in TRENDS_FILE
# (committed by the workflow) and each day's rows are mirrored to the Supabase
# `hiring_trends` table (schema_trends.sql) for the dashboard's Trends view.
#
# The day's numbers are measured against the board as it stood at the end of
# the PREVIOUS day (`baseline`), so the backup crons / manual re-runs that fire
# later the same day just recompute the same day instead of double-counting.
#   • new     — on the board with first_seen == today. Not counted for a firm's
#               first day in the pipeline, so wiring up a new firm doesn't read
#               as a hiring spike.
#   • removed — on yesterday's board and gone from the firm's own feed today.
#               A role that's still listed but no longer passes our filters (a
#               new title rule, aged past MAX_AGE_DAYS) leaves the board without
#               counting as a takedown.
#   • active  — on the board at the end of the day.
# If a firm's feed is down today (0 rows), its roles are carried forward from
# yesterday rather than counted as taken down.
TRENDS_FILE = ".street_watch_trends.json"


def registered_firms():
    """Every firm the pipeline currently scrapes."""
    regs = (GREENHOUSE, ASHBY, JIBE, PINPOINT, ORACLE, HRMDIRECT, PAGEUP, ICIMS,
            WORKDAY, WORKDAY_SITE, RADANCY, PHENOM, EIGHTFOLD, EIGHTFOLD_PCSX, SUCCESSFACTORS,
            JOBVITE, BAMBOOHR, PAYLOCITY, LEVER, JAZZHR, OLEEO)
    return ({f for reg in regs for f in reg} | AGENCY_FIRMS | NZ_FIRMS
            | {"Goldman Sachs", "Citadel Securities", "LVMH", "Rago | Wright"})


def update_trends(trends, board, listed, ok_firms, today, registered):
    """Fold today's board into `trends` (mutated) and return today's rows.

    board      today's filtered roles (dicts with id/firm/metro/first_seen)
    listed     ids still present in the firms' feeds today (before filters)
    ok_firms   firms whose feed returned at least one posting today
    registered firms still scraped — roles of a dropped firm are forgotten,
               not counted as taken down
    """
    snap = trends.get("snapshot")
    if snap and snap["date"] < today:
        trends["baseline"] = snap
    base = trends.get("baseline")
    if base and base["date"] >= today:
        base = None
    firms = trends.setdefault("firms", {})       # firm -> first day its feed worked
    for f in ok_firms:
        firms.setdefault(f, today)

    counts, ids = {}, {}
    def bump(firm, metro, i):
        counts.setdefault((firm, metro), [0, 0, 0])[i] += 1

    for j in board:
        ids[j["id"]] = [j["firm"], j["metro"]]
        bump(j["firm"], j["metro"], 2)
        if base and j.get("first_seen") == today and firms.get(j["firm"], today) < today:
            bump(j["firm"], j["metro"], 0)
    for jid, (firm, metro) in (base["ids"] if base else {}).items():
        if jid in ids or firm not in registered:
            continue
        if firm not in ok_firms:                 # feed down today — assume still up
            ids[jid] = [firm, metro]; bump(firm, metro, 2)
        elif jid not in listed:
            bump(firm, metro, 1)

    trends["snapshot"] = {"date": today, "ids": ids}
    trends.setdefault("days", {})[today] = {
        f"{firm}|{metro}": c for (firm, metro), c in sorted(counts.items())}
    return trend_rows(today, trends["days"][today])


def trend_rows(day, counts):
    rows = []
    for key, (n, r, a) in counts.items():
        firm, metro = key.split("|", 1)
        rows.append({"day": day, "firm": firm, "metro": metro,
                     "new_count": n, "removed_count": r, "active_count": a})
    return rows


def push_trends(day_rows, table="hiring_trends"):
    """Replace the given days' rows in Supabase `table`. Non-fatal."""
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY")
    if not (url and key) or not day_rows:
        return
    headers = {"apikey": key, "Authorization": f"Bearer {key}",
               "Content-Type": "application/json", "Prefer": "return=minimal"}
    endpoint = f"{url}/rest/v1/{table}"
    for day in sorted({r["day"] for r in day_rows}):
        rows = [r for r in day_rows if r["day"] == day]
        try:
            # delete-then-insert so a firm/metro that emptied out since an
            # earlier same-day run doesn't keep a stale row
            d = requests.delete(endpoint, headers=headers, params={"day": f"eq.{day}"},
                                timeout=TIMEOUT)
            if d.status_code >= 300:
                print(f"  ! trends clear {day} {d.status_code}: {d.text[:150]}", file=sys.stderr)
                continue
            p = requests.post(endpoint, headers=headers, data=json.dumps(rows), timeout=TIMEOUT)
            if p.status_code >= 300:
                print(f"  ! trends push {day} {p.status_code}: {p.text[:150]}", file=sys.stderr)
            else:
                print(f"  trends {day}: {len(rows)} rows")
        except Exception as e:
            print(f"  ! trends push {day} failed: {e}", file=sys.stderr)


# ---------------------------------------------------------------- saved searches
# Named filter sets saved from the dashboard (Supabase `saved_searches`). New
# roles matching one are called out at the top of the newsletter. The matching
# mirrors matchesSearch() in dashboard/src/App.jsx; firm types come from the
# same firm_categories.json the dashboard uses.
_CATS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "firm_categories.json")
try:
    _FIRM_CAT = {firm: cat
                 for cat, firms in json.load(open(_CATS_FILE, encoding="utf-8")).items()
                 if not cat.startswith("_") for firm in firms}
except Exception:
    _FIRM_CAT = {}
# Role buttons. Analyst/Associate for finance; Product/GTM/IR for the fintech
# and fashion segments (keep in sync with LEVEL_RE in App.jsx).
_LEVEL_RE = {
    "analyst": re.compile(r"\banalyst", re.I),
    "associate": re.compile(r"\bassociate", re.I),
    "product": re.compile(r"\bproduct\b|merchandis|\bplanner\b", re.I),
    "gtm": re.compile(r"\bsales\b|account (?:executive|manager)|partner|business development"
                      r"|go[\s-]to[\s-]market|\bgtm\b|marketing|customer success|wholesale"
                      r"|commercial|\bgrowth\b|revenue operations|strategy (?:&|and) operations", re.I),
    "ir": re.compile(r"investor relations", re.I),
}


def segment_of(firm):
    """Dashboard segment: "fashion", "fintech" or "finance" (everything else)."""
    cat = _FIRM_CAT.get(firm)
    return {"Fashion & Luxury": "fashion", "Fintech": "fintech"}.get(cat, "finance")


def _matches_search(j, f):
    if f.get("metro") not in (None, "", "all") and j.get("metro") != f["metro"]:
        return False
    if f.get("segment") not in (None, "", "all") and segment_of(j["firm"]) != f["segment"]:
        return False
    if f.get("category") not in (None, "", "all") and _FIRM_CAT.get(j["firm"], "Other") != f["category"]:
        return False
    lvl = _LEVEL_RE.get(f.get("level") or "")
    if lvl and not lvl.search(j.get("title") or ""):
        return False
    needle = (f.get("q") or "").strip().lower()
    if needle and needle not in f"{j['firm']} {j['title']}".lower():
        return False
    return True


def saved_search_hits(new_jobs, table="saved_searches", matches=None):
    """[(name, [matching new jobs])] for every saved search with a hit. Never
    raises — a missing table or network error just means no section."""
    matches = matches or _matches_search
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY")
    if not (url and key and new_jobs):
        return []
    try:
        r = requests.get(f"{url}/rest/v1/{table}",
                         headers={"apikey": key, "Authorization": f"Bearer {key}"},
                         params={"select": "name,filters", "order": "created_at"}, timeout=TIMEOUT)
        r.raise_for_status()
        searches = r.json()
    except Exception as e:
        print(f"  ! saved searches unavailable: {e}", file=sys.stderr)
        return []
    hits = []
    for srch in searches:
        found = [j for j in new_jobs if matches(j, srch.get("filters") or {})]
        if found:
            hits.append((srch.get("name") or "Saved search", found))
    return hits


# ---------------------------------------------------------------- newsletter
def trend_summary(trends, today, span=7):
    """The newsletter's "hiring pulse": roles posted / taken down over the last
    `span` days (ending today), today's own numbers, and the firms that grew or
    shrank most. None when there's no trend history yet."""
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=span - 1)).strftime("%Y-%m-%d")
    days = {d: c for d, c in (trends or {}).get("days", {}).items() if start <= d <= today}
    if not days:
        return None
    firms, posted, removed = {}, 0, 0
    for counts in days.values():
        for key, (n, r, _a) in counts.items():
            f = firms.setdefault(key.split("|", 1)[0], [0, 0])
            f[0] += n; f[1] += r; posted += n; removed += r
    today_counts = days.get(today, {}).values()
    moves = [(f, n - r, n, r) for f, (n, r) in firms.items() if n or r]
    return {
        "span": span, "posted": posted, "removed": removed,
        "has_today": today in days,
        "today_posted": sum(c[0] for c in today_counts),
        "today_removed": sum(c[1] for c in today_counts),
        "growing": sorted((m for m in moves if m[1] > 0), key=lambda m: (-m[1], m[0]))[:3],
        "shrinking": sorted((m for m in moves if m[1] < 0), key=lambda m: (m[1], m[0]))[:3],
    }


def _trends_url(dash_url):
    return dash_url + ("&" if "?" in dash_url else "?") + "view=trends"


def _signed(n):
    return f"+{n}" if n > 0 else (f"\u2212{-n}" if n < 0 else "0")


def _pulse_html(p, dash_url):
    """Hiring-pulse block for the HTML digest (dashboard light palette; the
    posted/taken-down blue and pink match the Trends chart)."""
    if not p:
        return ""
    INK, SOFT, LINE2, BG2 = "#2a1620", "#9c7683", "#ecd9c9", "#f3ecdb"
    GREEN, ROSE, LIP, POSTED, REMOVED = "#17392a", "#cf5f89", "#c0392b", "#1f73c2", "#d9467c"
    SERIF = "'Fraunces', Georgia, 'Times New Roman', serif"
    MONO = "'IBM Plex Mono', ui-monospace, 'Courier New', monospace"
    SANS = "'IBM Plex Sans', -apple-system, Segoe UI, Arial, sans-serif"
    net = p["posted"] - p["removed"]

    def tile(num, label, color, edge):
        return (f'<td style="background:{BG2};border:1px solid {LINE2};border-left:4px solid {edge};'
                f'border-radius:12px;padding:9px 14px">'
                f'<div style="font-family:{SERIF};font-size:22px;line-height:1;color:{color}">{num}</div>'
                f'<div style="font-family:{MONO};font-size:9px;letter-spacing:.1em;text-transform:uppercase;'
                f'color:{SOFT};padding-top:4px">{label}</div></td>')

    def movers(title, items, color):
        if not items:
            return ""
        cells = "".join(
            f'<tr><td style="padding:3px 0;font-family:{SANS};font-size:13.5px;color:{INK}">{_esc(f)}</td>'
            f'<td align="right" width="56" style="padding:3px 0 3px 10px;font-family:{SANS};font-size:13.5px;'
            f'font-weight:600;color:{color};white-space:nowrap">{_signed(d)}</td>'
            f'<td align="right" width="120" style="padding:3px 0 3px 10px;font-family:{MONO};font-size:10.5px;'
            f'color:{SOFT};white-space:nowrap">{n} in · {r} out</td></tr>'
            for f, d, n, r in items)
        return (f'<tr><td style="padding:12px 0 3px;font-family:{MONO};font-size:10px;letter-spacing:.12em;'
                f'text-transform:uppercase;color:{SOFT}">{title}</td></tr>'
                f'<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{cells}</table></td></tr>')

    today_line = (
        f'<tr><td style="padding:10px 0 0;font-family:{SANS};font-size:13px;color:{SOFT}">'
        f'Today\u2019s pull: <b style="color:{POSTED}">{p["today_posted"]} posted</b> · '
        f'<b style="color:{REMOVED}">{p["today_removed"]} taken down</b></td></tr>'
    ) if p["has_today"] else ""
    return f"""
<tr><td style="padding:18px 34px 4px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:1px solid {LINE2}">
  <tr><td style="padding:18px 0 10px">
    <a href="{_esc(_trends_url(dash_url))}" style="font-family:{MONO};font-size:11px;letter-spacing:.16em;text-transform:uppercase;color:{ROSE};text-decoration:none">✿ Hiring pulse · last {p["span"]} days →</a>
  </td></tr>
  <tr><td><table role="presentation" cellpadding="0" cellspacing="0"><tr>
    {tile(p["posted"], "Posted", INK, POSTED)}<td style="width:8px"></td>
    {tile(p["removed"], "Taken down", INK, REMOVED)}<td style="width:8px"></td>
    {tile(_signed(net), "Net", GREEN if net > 0 else LIP if net < 0 else INK, LINE2)}
  </tr></table></td></tr>
  {today_line}
  {movers("Growing", p["growing"], GREEN)}
  {movers("Pulling back", p["shrinking"], LIP)}
  </table>
</td></tr>"""


# ---------------------------------------------------------------- recruiter nudge
# Both newsletters end with recruiter outreach from the private recruiter list
# (schema_recruiters.sql): on Mondays three people to contact this week, and
# any day the follow-ups that have come due. The repo and its Actions logs are
# public, so nothing here prints names, only counts.
_OPEN_OUTREACH = {"none", "emailed", "follow_up", "replied", "call"}


def recruiter_nudge(watch, today):
    """{"picks": [...], "due": [...]} for `watch` ("street" | "tech"), or None
    if Supabase isn't configured or the recruiter tables don't exist yet."""
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY")
    if not (url and key):
        return None
    h = {"apikey": key, "Authorization": f"Bearer {key}"}
    sk = "tech_score" if watch == "tech" else "street_score"

    def get(path):
        r = requests.get(f"{url}/rest/v1/{path}", headers=h, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()
    try:
        firms = {f["id"]: f for f in get("recruiter_firms?select=id,name,type&limit=5000")}
        contacts = get(f"recruiter_contacts?select=id,name,title,firm_id,{sk}&{sk}=not.is.null&order={sk}.desc&limit=5000")
        outreach = {o["contact_id"]: o for o in
                    get(f"recruiter_outreach?select=contact_id,status,next_date&watch=eq.{watch}&limit=5000")}
    except Exception as e:
        print(f"  recruiter nudge skipped ({type(e).__name__})", file=sys.stderr)
        return None
    by_id = {c["id"]: c for c in contacts}
    def card(c, o=None):
        f = firms.get(c["firm_id"], {})
        return dict(name=c["name"], title=c.get("title") or "", firm=f.get("name", ""),
                    contingency=(f.get("type") or "").lower().startswith("contingency"),
                    next_date=(o or {}).get("next_date"))
    due = sorted((o for o in outreach.values()
                  if o.get("next_date") and o["next_date"] <= today and o["status"] in _OPEN_OUTREACH
                  and o["contact_id"] in by_id), key=lambda o: o["next_date"])
    picks = []
    if datetime.strptime(today, "%Y-%m-%d").weekday() == 0:   # Mondays
        pool, firms_seen = [], set()
        for c in contacts:   # best first, one person per firm, never contacted
            if c["firm_id"] in firms_seen or (outreach.get(c["id"]) or {}).get("status", "none") != "none":
                continue
            firms_seen.add(c["firm_id"]); pool.append(c)
            if len(pool) >= 30:
                break
        if pool:   # rotate through the top 30 week by week so the names change
            start = (datetime.strptime(today, "%Y-%m-%d").isocalendar()[1] * 3) % len(pool)
            picks = [card(c) for c in (pool[start:] + pool[:start])[:3]]
    return dict(picks=picks, due=[card(by_id[o["contact_id"]], o) for o in due[:6]])


def _recruiters_html(nudge, link, ink, soft, line, accent, label_font, body_font):
    """Recruiter block for an HTML digest, in the calling newsletter's colors."""
    if not nudge or not (nudge["picks"] or nudge["due"]):
        return ""
    def rows(title, items, due=False):
        if not items:
            return ""
        cells = "".join(
            f'<tr><td style="padding:4px 0;font-family:{body_font};font-size:13.5px;color:{ink}">'
            f'<b>{_esc(r["name"])}</b> · {_esc(r["firm"])}'
            f'<div style="font-size:12px;color:{soft}">{_esc(r["title"])}'
            f'{" · contingency firm" if r["contingency"] and not due else ""}'
            f'{" · due " + _esc(r["next_date"]) if due else ""}</div></td></tr>'
            for r in items)
        return (f'<tr><td style="padding:10px 0 3px;font-family:{label_font};font-size:10px;letter-spacing:.12em;'
                f'text-transform:uppercase;color:{soft}">{title}</td></tr>'
                f'<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{cells}</table></td></tr>')
    return f"""
<tr><td style="padding:18px 34px 4px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:1px solid {line}">
  <tr><td style="padding:18px 0 4px">
    <a href="{_esc(link)}" style="font-family:{label_font};font-size:11px;letter-spacing:.16em;text-transform:uppercase;color:{accent};text-decoration:none">Recruiter outreach →</a>
  </td></tr>
  {rows("Three to contact this week", nudge["picks"])}
  {rows("Follow-ups due", nudge["due"], due=True)}
  <tr><td style="padding:8px 0 0;font-family:{body_font};font-size:12px;color:{soft}">Open a name on the Recruiters page to draft an email and log it.</td></tr>
  </table>
</td></tr>"""


def _recruiters_text(nudge, link):
    if not nudge or not (nudge["picks"] or nudge["due"]):
        return []
    lines = ["", "RECRUITER OUTREACH"]
    if nudge["picks"]:
        lines.append("Three to contact this week:")
        lines += [f"  • {r['name']} · {r['firm']} ({r['title']})" for r in nudge["picks"]]
    if nudge["due"]:
        lines.append("Follow-ups due:")
        lines += [f"  • {r['name']} · {r['firm']} (due {r['next_date']})" for r in nudge["due"]]
    lines.append(f"Recruiters page: {link}")
    return lines


def _recruiters_link(board_url):
    return board_url + ("&" if "?" in board_url else "?") + "view=recruiters"


def _pulse_text(p, dash_url):
    if not p:
        return []
    lines = ["", f"HIRING PULSE — last {p['span']} days",
             f"  {p['posted']} posted · {p['removed']} taken down · net {_signed(p['posted'] - p['removed'])}"]
    if p["has_today"]:
        lines.append(f"  Today's pull: {p['today_posted']} posted · {p['today_removed']} taken down")
    for title, items in (("Growing", p["growing"]), ("Pulling back", p["shrinking"])):
        if items:
            lines.append(f"  {title}: " + ", ".join(f"{f} {_signed(d)}" for f, d, _n, _r in items))
    lines.append(f"  Trends: {_trends_url(dash_url)}")
    return lines


def _newsletter_html(new_jobs, total, today, dash_url, hits=(), pulse=None, recruiters=None, gone=()):
    """Build an inbox-friendly HTML digest of today's NEW roles, styled to match
    the dashboard's editorial theme (soft pink + cream + forest green, Fraunces
    serif with italic-rose accents, IBM Plex Mono eyebrows/labels).

    Grouped by metro, capped so a big day doesn't produce a wall of text — the
    email is a teaser whose job is to make the reader click through. All styling
    is inline so Gmail/Outlook render it without stripping; the Fraunces/Plex
    web fonts load via <link> where supported and fall back to Georgia serif /
    system monospace everywhere else. Light-only: email dark-mode is unreliable,
    so we ship the dashboard's light palette."""
    # dashboard palette (light)
    BG, PANEL, BG2 = "#f7d7e0", "#fdf7ee", "#f3ecdb"
    INK, SOFT, LINE, LINE2 = "#2a1620", "#9c7683", "#e9c3d1", "#ecd9c9"
    GREEN, ON_GREEN, ROSE, LIP = "#17392a", "#fdf3e2", "#cf5f89", "#c0392b"
    SERIF = "'Fraunces', Georgia, 'Times New Roman', serif"
    MONO = "'IBM Plex Mono', ui-monospace, 'Courier New', monospace"
    SANS = "'IBM Plex Sans', -apple-system, Segoe UI, Arial, sans-serif"

    CAP = 40  # most rows we list inline; the rest roll up into a "+N more" line
    shown = new_jobs[:CAP]
    rows = []
    cur = None
    for j in shown:
        if j["metro"] != cur:
            cur = j["metro"]
            rows.append(
                f'<tr><td style="padding:20px 0 7px;font-family:{MONO};font-size:11px;'
                f'letter-spacing:.16em;text-transform:uppercase;color:{ROSE}">'
                f'✿ {_esc(cur)}</td></tr>')
        title = _esc(j["title"])
        firm = _esc(j["firm"])
        loc = _esc(" · ".join(x for x in (j.get("location") or "", pay_label(j)) if x))
        rows.append(
            f'<tr><td style="padding:9px 0;border-bottom:1px solid {LINE2}">'
            f'<div style="font-family:{MONO};font-size:9.5px;letter-spacing:.08em;'
            f'text-transform:uppercase;color:{ROSE};padding-bottom:3px">{firm}</div>'
            f'<a href="{_esc(j["url"])}" style="font-family:{SERIF};font-weight:600;'
            f'font-size:16px;line-height:1.25;color:{INK};text-decoration:none">{title}</a>'
            f'<div style="font-family:{SANS};font-size:12.5px;color:{SOFT};padding-top:2px">{loc}</div>'
            f'</td></tr>')
    more = len(new_jobs) - len(shown)
    if more > 0:
        rows.append(
            f'<tr><td style="padding:14px 0 2px;font-family:{SERIF};font-style:italic;'
            f'font-size:15px;color:{SOFT}">…and {more} more new role{"s" if more != 1 else ""} '
            f'waiting on the board.</td></tr>')

    # saved-search callouts, above the full list
    pins = []
    for name, found in hits:
        pins.append(
            f'<tr><td style="padding:14px 0 6px;font-family:{MONO};font-size:11px;'
            f'letter-spacing:.12em;text-transform:uppercase;color:{GREEN}">'
            f'★ {_esc(name)} · {len(found)} new</td></tr>')
        for j in found[:8]:
            pins.append(
                f'<tr><td style="padding:6px 0;border-bottom:1px solid {LINE2}">'
                f'<span style="font-family:{MONO};font-size:9.5px;letter-spacing:.08em;'
                f'text-transform:uppercase;color:{ROSE}">{_esc(j["firm"])}</span> '
                f'<a href="{_esc(j["url"])}" style="font-family:{SERIF};font-weight:600;font-size:15px;'
                f'color:{INK};text-decoration:none">{_esc(j["title"])}</a>'
                f'<span style="font-family:{SANS};font-size:12px;color:{SOFT}"> · {_esc(j.get("location") or "")}</span>'
                f'</td></tr>')
        if len(found) > 8:
            pins.append(f'<tr><td style="padding:6px 0;font-family:{SERIF};font-style:italic;'
                        f'font-size:14px;color:{SOFT}">…and {len(found) - 8} more below.</td></tr>')
    pinned_block = (
        f'<tr><td style="padding:14px 34px 4px"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="background:#e4efe7;border:1px dashed {GREEN};border-radius:14px">'
        f'<tr><td style="padding:4px 16px 12px"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0">{"".join(pins)}</table></td></tr></table></td></tr>'
    ) if pins else ""

    n = len(new_jobs)
    if n:
        intro = f"{n} fresh opening{'s' if n != 1 else ''} landed since yesterday — a quick look below."
        cta = "Open the dashboard →"
    else:
        intro = "No new roles overnight, but the board is still warm — worth a peek."
        cta = "Browse the board →"
    fonts = ("https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,600;"
             "1,9..144,600&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap")
    return f"""\
<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only">
<link rel="stylesheet" href="{fonts}">
</head><body style="margin:0;background:{BG};padding:26px 12px;font-family:{SANS}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;background:{PANEL};border-radius:18px;overflow:hidden;border:1px solid {LINE};box-shadow:0 8px 24px rgba(42,22,32,.10)">

<tr><td style="padding:32px 34px 8px;background:linear-gradient(135deg,#f8dde8 0%,{PANEL} 60%)">
  <div style="font-family:{MONO};font-size:11px;letter-spacing:.24em;text-transform:uppercase;color:{ROSE};padding-bottom:8px">✿ Morning Digest</div>
  <div style="font-family:{SERIF};font-weight:600;font-size:38px;line-height:1.05;color:{INK};letter-spacing:-.01em">Street <em style="font-style:italic;color:{ROSE}">Watch</em></div>
  <div style="font-family:{SANS};font-size:14px;color:{SOFT};padding-top:8px">{today}</div>
</td></tr>

<tr><td style="padding:18px 34px 0;font-family:{SERIF};font-style:italic;font-size:19px;color:{INK}">
  Good morning, Ms Tian ✿
</td></tr>

<tr><td style="padding:12px 34px 2px">
  <table role="presentation" cellpadding="0" cellspacing="0"><tr>
    <td style="background:{BG2};border:1px solid {LIP};border-radius:14px;padding:10px 18px;text-align:center">
      <div style="font-family:{SERIF};font-size:26px;line-height:1;color:{LIP}">{n}</div>
      <div style="font-family:{MONO};font-size:9.5px;letter-spacing:.1em;text-transform:uppercase;color:{SOFT};padding-top:4px">New today</div>
    </td>
    <td style="width:10px"></td>
    <td style="background:{BG2};border:1px solid {LINE2};border-radius:14px;padding:10px 18px;text-align:center">
      <div style="font-family:{SERIF};font-size:26px;line-height:1;color:{GREEN}">{total}</div>
      <div style="font-family:{MONO};font-size:9.5px;letter-spacing:.1em;text-transform:uppercase;color:{SOFT};padding-top:4px">Live on board</div>
    </td>
  </tr></table>
</td></tr>

<tr><td style="padding:14px 34px 4px;font-family:{SERIF};font-style:italic;font-size:17px;color:{INK}">
  {intro}
</td></tr>
{pinned_block}
{takedowns_html(gone, INK, SOFT, LINE2, LIP, MONO, SANS)}

<tr><td style="padding:2px 34px 8px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{''.join(rows)}</table></td></tr>
{_pulse_html(pulse, dash_url)}
{_recruiters_html(recruiters, _recruiters_link(dash_url), INK, SOFT, LINE2, ROSE, MONO, SANS)}

<tr><td style="padding:18px 34px 34px" align="center">
  <a href="{_esc(dash_url)}" style="display:inline-block;background:{GREEN};color:{ON_GREEN};font-family:{SANS};font-weight:600;font-size:15px;text-decoration:none;padding:14px 32px;border-radius:999px">{cta}</a>
</td></tr>
</table>
<div style="font-family:{MONO};font-size:10.5px;letter-spacing:.06em;color:{SOFT};padding:18px 0 0">STREET WATCH · sent automatically after the daily job pull</div>
</td></tr></table></body></html>"""


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _newsletter_text(new_jobs, total, today, dash_url, hits=(), pulse=None, recruiters=None, gone=()):
    """Plain-text alternative part — what non-HTML clients (and spam filters)
    read. Keeps the digest legible without any markup."""
    lines = [f"Street Watch — {today} morning digest", "", "Good morning, Ms Tian", ""]
    n = len(new_jobs)
    if n:
        lines.append(f"{n} new role{'s' if n != 1 else ''} since yesterday ({total} live on the board).")
    else:
        lines.append(f"No new roles overnight — {total} still live on the board.")
    lines.append("")
    for name, found in hits:
        lines.append(f"★ {name} — {len(found)} new")
        for j in found[:8]:
            lines.append(f"  • {j['firm']} — {j['title']} · {j.get('location') or ''}\n    {j['url']}")
        lines.append("")
    cur = None
    for j in new_jobs[:40]:
        if j["metro"] != cur:
            cur = j["metro"]; lines.append(f"[{cur}]")
        loc = " · ".join(x for x in (j.get("location") or "", pay_label(j)) if x)
        lines.append(f"  • {j['firm']} — {j['title']} · {loc}\n    {j['url']}")
    more = n - min(n, 40)
    if more > 0:
        lines.append(f"  …and {more} more new role{'s' if more != 1 else ''}.")
    lines += takedowns_text(gone)
    lines += _pulse_text(pulse, dash_url)
    lines += _recruiters_text(recruiters, _recruiters_link(dash_url))
    lines += ["", f"Open the dashboard: {dash_url}"]
    return "\n".join(lines)


# Sunday is a rest day: no roles, just a warm note. Anything found on Sunday is
# held back and folded into Monday's digest (see send_newsletter's Monday case).
SUNDAY_MESSAGE = (
    "Good morning, Ms Tian — have a lovely Sunday doing your favourite thing. "
    "You deserve to relax a bit \U0001f642"
)


def _sunday_html(today, dash_url):
    """A single-note Sunday email: the dashboard theme, none of the roles."""
    BG, PANEL = "#f7d7e0", "#fdf7ee"
    INK, SOFT, LINE = "#2a1620", "#9c7683", "#e9c3d1"
    GREEN, ON_GREEN, ROSE = "#17392a", "#fdf3e2", "#cf5f89"
    SERIF = "'Fraunces', Georgia, 'Times New Roman', serif"
    MONO = "'IBM Plex Mono', ui-monospace, 'Courier New', monospace"
    SANS = "'IBM Plex Sans', -apple-system, Segoe UI, Arial, sans-serif"
    fonts = ("https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,600;"
             "1,9..144,600&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap")
    return f"""\
<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only">
<link rel="stylesheet" href="{fonts}">
</head><body style="margin:0;background:{BG};padding:26px 12px;font-family:{SANS}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;background:{PANEL};border-radius:18px;overflow:hidden;border:1px solid {LINE};box-shadow:0 8px 24px rgba(42,22,32,.10)">

<tr><td style="padding:32px 34px 8px;background:linear-gradient(135deg,#f8dde8 0%,{PANEL} 60%)">
  <div style="font-family:{MONO};font-size:11px;letter-spacing:.24em;text-transform:uppercase;color:{ROSE};padding-bottom:8px">✿ Sunday</div>
  <div style="font-family:{SERIF};font-weight:600;font-size:38px;line-height:1.05;color:{INK};letter-spacing:-.01em">Street <em style="font-style:italic;color:{ROSE}">Watch</em></div>
  <div style="font-family:{SANS};font-size:14px;color:{SOFT};padding-top:8px">{today}</div>
</td></tr>

<tr><td style="padding:24px 34px 8px;font-family:{SERIF};font-style:italic;font-size:22px;line-height:1.4;color:{INK}">
  {SUNDAY_MESSAGE}
</td></tr>

<tr><td style="padding:8px 34px 6px;font-family:{SERIF};font-size:16px;color:{SOFT}">
  No roundup today — I'll gather anything that comes in and bring it to you tomorrow morning.
</td></tr>

<tr><td style="padding:18px 34px 34px" align="center">
  <a href="{_esc(dash_url)}" style="display:inline-block;background:{GREEN};color:{ON_GREEN};font-family:{SANS};font-weight:600;font-size:15px;text-decoration:none;padding:14px 32px;border-radius:999px">Peek at the board →</a>
</td></tr>
</table>
<div style="font-family:{MONO};font-size:10.5px;letter-spacing:.06em;color:{SOFT};padding:18px 0 0">STREET WATCH · Sundays are for resting</div>
</td></tr></table></body></html>"""


def _sunday_text(today, dash_url):
    return "\n".join([
        f"Street Watch — {today}",
        "",
        SUNDAY_MESSAGE,
        "",
        "No roundup today — I'll gather anything that comes in and bring it to you tomorrow morning.",
        "",
        f"The board is always here: {dash_url}",
    ])


def send_newsletter(jobs, today, trends=None, taken=None):
    """Email a morning digest of today's NEW roles over SMTP (Gmail or any host).

    Opt-in and non-fatal: if the SMTP env isn't set we skip quietly, and any
    send error is logged but never crashes the daily run. Set
    NEWSLETTER_SEND_EMPTY=1 to still send on a zero-new day (default: skip).

    Env:
      SMTP_HOST      e.g. smtp.gmail.com          (required)
      SMTP_PORT      587 STARTTLS / 465 SSL       (default 587)
      SMTP_USER      login username / from addr   (required)
      SMTP_PASSWORD  password or app-password     (required)
      NEWSLETTER_TO  recipients, comma/semicolon-separated (required)
      NEWSLETTER_FROM  From header (default: SMTP_USER)
      DASHBOARD_URL    CTA link (default the Vercel site)

    `trends` (the update_trends record) feeds the "hiring pulse" section; if
    omitted it's read from TRENDS_FILE, so a re-send shows the same numbers.
    """
    import smtplib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    from email.utils import formataddr

    host = os.getenv("SMTP_HOST")
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    to = os.getenv("NEWSLETTER_TO")
    if not (host and user and password and to):
        print("Newsletter SMTP env not set (SMTP_HOST/SMTP_USER/SMTP_PASSWORD/NEWSLETTER_TO) — skipping email.")
        return
    port = int(os.getenv("SMTP_PORT") or "587")  # empty-string env (unset CI var) -> default
    sender = os.getenv("NEWSLETTER_FROM") or formataddr(("Street Watch", user))
    dash_url = os.getenv("DASHBOARD_URL") or "https://street-watch.vercel.app"
    recipients = [a.strip() for a in re.split(r"[,;]", to) if a.strip()]

    # Weekday drives what we send (from the UTC date the daily run stamps roles with):
    #   Sunday  -> a rest-day note only, no roles (Sunday's finds are held back).
    #   Monday  -> today's new roles PLUS Sunday's (which we skipped yesterday).
    #   else    -> just today's new roles.
    weekday = datetime.strptime(today, "%Y-%m-%d").weekday()  # Mon=0 … Sun=6

    if weekday == 6:  # Sunday
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "Street Watch — enjoy your Sunday, Ms Tian ✿"
        msg["From"] = sender
        msg["To"] = ", ".join(recipients)
        msg.attach(MIMEText(_sunday_text(today, dash_url), "plain", "utf-8"))
        msg.attach(MIMEText(_sunday_html(today, dash_url), "html", "utf-8"))
        if _smtp_send(host, port, user, password, recipients, msg):
            print(f"  newsletter sent to {len(recipients)} recipient(s) (Sunday rest note)")
            return True
        return False

    if weekday == 0:  # Monday — fold in Sunday's held-back roles by first_seen
        yesterday = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        window = {today, yesterday}
        new_jobs = [j for j in jobs if j.get("first_seen") in window]
    else:
        new_jobs = [j for j in jobs if j.get("is_new")]

    if not new_jobs and os.getenv("NEWSLETTER_SEND_EMPTY", "") not in ("1", "true", "yes"):
        print("Newsletter: no new roles today — skipping email (set NEWSLETTER_SEND_EMPTY=1 to force).")
        return

    n = len(new_jobs)
    subject = (f"Street Watch — {n} new role{'s' if n != 1 else ''} this morning"
               if n else "Street Watch — no new roles today")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    hits = saved_search_hits(new_jobs)
    if trends is None and os.path.exists(TRENDS_FILE):
        try:
            trends = json.load(open(TRENDS_FILE))
        except Exception as e:
            print(f"  ! trends read failed, sending without the hiring pulse: {e}", file=sys.stderr)
    pulse = trend_summary(trends, today)
    if hits:
        print(f"  saved searches with new matches: {', '.join(f'{nm} ({len(f)})' for nm, f in hits)}")
    recruiters = recruiter_nudge("street", today)
    gone = takedowns_for_digest(taken, today)
    msg.attach(MIMEText(_newsletter_text(new_jobs, len(jobs), today, dash_url, hits, pulse, recruiters, gone), "plain", "utf-8"))
    msg.attach(MIMEText(_newsletter_html(new_jobs, len(jobs), today, dash_url, hits, pulse, recruiters, gone), "html", "utf-8"))

    if _smtp_send(host, port, user, password, recipients, msg):
        print(f"  newsletter sent to {len(recipients)} recipient(s) ({n} new roles)")
        return True
    return False


def _smtp_send(host, port, user, password, recipients, msg):
    """Deliver a built message over SMTP. Non-fatal: logs and returns False on
    any error so the daily run never crashes on a mail hiccup."""
    import smtplib
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT)
            server.starttls()
        with server:
            server.login(user, password)
            server.sendmail(user, recipients, msg.as_string())
        return True
    except Exception as e:
        print(f"  ! newsletter send failed: {e}", file=sys.stderr)
        return False


# ---------------------------------------------------------------- main
def _repost_key(j):
    return (j["firm"], re.sub(r"\s+", " ", j["title"]).strip().lower(),
            re.sub(r"\s+", " ", j["location"]).strip().lower())


CARRY_KEY = "__carried__"   # state: posting id -> first day it was carried forward
CARRY_MAX_DAYS = 7


def carry_forward(jobs, raw, prev_jobs, state, today, keep=lambda j: True):
    """Keep a failed board's roles on the board (added 2026-11-23).

    When a board errors (FAILED_BOARDS), its roles used to drop off the board
    and the newsletter, then come back on the next good run; a board that
    failed half-way also looked like it had taken roles down. Now each role of
    a failed firm that was on the previous board but isn't in today's rows is
    kept as it was, for up to CARRY_MAX_DAYS in a row, then let go. `keep`
    re-applies the age cap. Returns (jobs, raw_ok, failed): raw_ok is `raw`
    without the failed firms, for the takedown check and trends, which then
    treat those firms as "feed down today, can't tell"."""
    failed = set(FAILED_BOARDS)
    carried = state.get(CARRY_KEY) or {}
    have = {j["id"] for j in jobs}
    added = []
    for p in prev_jobs:
        if p["firm"] not in failed or p["id"] in have or not keep(p):
            continue
        since = carried.get(p["id"], today)
        if (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(since, "%Y-%m-%d")).days >= CARRY_MAX_DAYS:
            continue
        carried[p["id"]] = since
        have.add(p["id"])
        added.append({k: v for k, v in p.items() if k not in ("is_new", "first_seen")})
    kept_ids = {a["id"] for a in added}
    state[CARRY_KEY] = {i: d for i, d in carried.items() if i in kept_ids}
    if failed:
        print(f"  {len(failed)} board(s) failed; kept {len(added)} of their roles from the last good run: "
              + ", ".join(sorted(failed))[:400], flush=True)
    raw_ok = [r for r in raw if r["firm"] not in failed]
    return jobs + added, raw_ok, failed


def assign_first_seen(jobs, state, prev_jobs, today):
    """Set first_seen / is_new from the id -> date state; returns the new count.
    Boards sometimes re-key every listing overnight (Citi's Radancy site issued
    fresh ids for all 28 of its roles on 2026-10-19), which made old roles look
    new. So an unseen id inherits first_seen from a role on the previous board
    with the same firm/title/location whose id has since disappeared. Each old
    role is claimed once, so a second opening with the same title still counts.

    Reposts (added 2026-11-07): a role that leaves the board goes into a ledger
    (GONE_KEY) under its firm/title/location. If a new id with the same key
    turns up on a later day, the firm took the role down and posted it again:
    it still counts as new, but carries repost_count and orig_first_seen (when
    the role was first seen, before any repost), which the boards show as a
    "Reposted" badge. A role open a long time and reposted is a ghost-job sign."""
    ids = {j["id"] for j in jobs}
    reposts = state.get(REPOSTS_KEY) or {}
    ledger = state.get(GONE_KEY) or {}
    gone = {}
    for p in prev_jobs:
        if p["id"] not in ids and p.get("first_seen"):
            gone.setdefault(_repost_key(p), []).append(p)
    # a role back under its old id (its feed was down for a day) wasn't reposted
    for j in jobs:
        if j["id"] in state:
            ledger.pop(_ledger_key(j), None)
    new = 0
    for j in jobs:
        if j["id"] not in state:
            olds = gone.get(_repost_key(j))
            if olds:   # re-keyed overnight: the same role under a new id
                old = olds.pop()
                state[j["id"]] = old["first_seen"]
                if old["id"] in reposts:
                    reposts[j["id"]] = reposts.pop(old["id"])
            else:
                state[j["id"]] = today; new += 1
                entries = ledger.get(_ledger_key(j))
                if entries:   # left on an earlier day and is back under a new id
                    e = entries.pop(0)
                    reposts[j["id"]] = {"orig": e["orig"], "n": e["n"] + 1, "gone": e["gone"]}
                    if not entries:
                        ledger.pop(_ledger_key(j))
        j["first_seen"] = state[j["id"]]
        j["is_new"] = state[j["id"]] == today
    # what left the board today (and wasn't just re-keyed) goes into the ledger
    for olds in gone.values():
        for p in olds:
            r = reposts.get(p["id"]) or {}
            ledger.setdefault(_ledger_key(p), []).append(
                {"orig": r.get("orig") or p["first_seen"], "n": r.get("n", 0), "gone": today})
    cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=REPOST_MEMORY_DAYS)).strftime("%Y-%m-%d")
    state[GONE_KEY] = {k: kept for k, v in ledger.items()
                       if (kept := [e for e in v if e["gone"] >= cutoff])}
    state[REPOSTS_KEY] = {i: r for i, r in reposts.items() if i in ids}
    attach_reposts(jobs, state)
    return new


# how long a role that left the board is remembered for repost matching
REPOST_MEMORY_DAYS = 180
GONE_KEY = "__gone__"         # "firm|title|location" -> [{"orig", "n", "gone"}]
REPOSTS_KEY = "__reposts__"   # posting id -> {"orig": first seen, "n": times reposted, "gone": date it left}


def _ledger_key(j):
    return "|".join(_repost_key(j))


def attach_reposts(jobs, state):
    reposts = state.get(REPOSTS_KEY) or {}
    for j in jobs:
        r = reposts.get(j["id"])
        j["repost_count"] = r["n"] if r else 0
        j["orig_first_seen"] = r["orig"] if r else None


def main():
    # Job titles carry en-dashes/smart quotes; the Windows console defaults to
    # cp1252, which can't encode them and would crash the final summary print
    # (the Linux CI runner is UTF-8, so it never hit this). Force UTF-8 out.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    prev = json.load(open("street_watch_jobs.json", encoding="utf-8")) if os.path.exists("street_watch_jobs.json") else []
    jobs, raw = collect()
    live_firms = {j["firm"] for j in jobs}
    jobs, raw, failed = carry_forward(jobs, raw, prev, state, today,
                                      keep=lambda j: age_ok(j.get("posted_date"),
                                                           VC_MAX_AGE_DAYS if j["firm"] in VC_FIRMS else None))
    jobs = drop_over_experience(jobs, state)

    new = assign_first_seen(jobs, state, prev, today)
    json.dump(state, open(STATE_FILE, "w"))

    jobs.sort(key=lambda j: (j["metro"], j["firm"], j["title"]))
    json.dump(jobs, open("street_watch_jobs.json", "w"), indent=2)
    with open("street_watch_jobs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["metro","firm","title","location","source","posted_date","first_seen","is_new","url"])
        for j in jobs:
            w.writerow([j["metro"], j["firm"], j["title"], j["location"], j["source"],
                        j.get("posted_date"), j["first_seen"], j["is_new"], j["url"]])

    push_supabase(jobs, prune_firms=live_firms - failed, keep_firms=failed)
    taken = flag_taken_down(raw, today)

    trends = json.load(open(TRENDS_FILE)) if os.path.exists(TRENDS_FILE) else {}
    day_rows = update_trends(trends, jobs, {r["id"] for r in raw},
                             {r["firm"] for r in raw}, today, registered_firms())
    json.dump(trends, open(TRENDS_FILE, "w"), separators=(",", ":"))
    push_trends(day_rows)

    # Several triggers can fire on the same day (backup crons, a late GitHub
    # schedule, an external dispatch, a manual run) — only the first one mails.
    # NEWSLETTER_FORCE=1 overrides for a deliberate re-send.
    skip = newsletter_skip_reason(state)
    if skip:
        print(f"Newsletter not sent: {skip} (set NEWSLETTER_FORCE=1 to send anyway).")
    elif send_newsletter(jobs, today, trends, taken):
        mark_newsletter_sent(state)
        json.dump(state, open(STATE_FILE, "w"))

    print(f"\n=== {today}: {len(jobs)} roles ({new} new) ===")
    cur = None
    for j in jobs:
        if j["metro"] != cur:
            cur = j["metro"]; print(f"\n### {cur}")
        print(f"  {'*NEW* ' if j['is_new'] else ''}{j['firm']} — {j['title']} · {j['location']}")


if __name__ == "__main__":
    main()
