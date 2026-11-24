"""Decide the answer to every form question, cheapest source first (hard rule 3):

  0. ask-Ali list (salary, criminal history, non-competes, legal attestations, GPA)  -> Ali, never guessed
  1. profile.yaml facts                                                             (free)
  2. form_answers in profile.yaml                                                   (free)
  3. answer cache (earlier answers; never salary or GPA)                            (free)
  4. Claude, one batched call for the rest (facts from profile/resume only)         (~$0.001)

A question is a dict: key, label, kind, options, required, description.
  kind: text | textarea | select | combo | radio | checkbox | multi | yesno | file | location | school
An answer is a dict: key, label, kind, value (str, or list for multi), source, guess, ask, note.
"""
import difflib
import hashlib
import json
import re
from datetime import date

import budget
import db
import rank

MAX_TOKENS = 2500

# ---------------------------------------------------------------- 0. things only Ali may answer
ASK_ALI = [
    ("salary", re.compile(r"salary|compensation|pay (rate|range|expectation)|expected (pay|wage|rate)|desired (pay|wage|rate)"
                          r"|hourly (rate|wage)|wage expectation|how much .* paid", re.I)),
    ("criminal history", re.compile(r"criminal|convicted|conviction|felony|misdemeanou?r|arrested|pleaded guilty", re.I)),
    ("non-compete", re.compile(r"non-?compete|non-?solicit|restrictive covenant|non-?disclosure agreement", re.I)),
    ("legal attestation", re.compile(r"\battest|\bcertify\b|certification that|\bi confirm\b|confirm that|signature|e-?sign|"
                                     r"\bi agree\b|\bi acknowledge|"
                                     r"\bi understand\b|\bi consent\b|consent to|terms (and|&) conditions|"
                                     r"privacy (policy|notice|statement)|by (checking|submitting|clicking)", re.I)),
    ("GPA", re.compile(r"\bG\.?P\.?A\b|grade point", re.I)),
]
NEVER_CACHE = {"salary", "GPA"}  # hard rule 4

SKILLS_RE = re.compile(r"experience|proficien|familiar|skill|programming|languages? do you|framework|tools?\b|"
                       r"technolog|certif|licen[cs]e|years of", re.I)
DECLINE = re.compile(r"decline|don'?t wish|do not wish|prefer not|choose not|not to (say|disclose|answer)|i don'?t want", re.I)
WHY_RE = re.compile(r"why (do you want|are you interested|this (company|role|position|team)|us\b|join|would you like)|"
                    r"what (interests|excites|draws|attracts) you|interest(ed)? in (working|this|joining)|"
                    r"why .* (company|role|position|team|us)\??$|^why [\w .,&'-]{1,40}\??$", re.I)


def norm(s):
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split())


def qkey(q):
    opts = sorted(norm(o) for o in q.get("options") or [])
    return norm(q["label"])[:200] + "|" + hashlib.sha256(json.dumps(opts).encode()).hexdigest()[:12]


def ask_ali_topic(q):
    """The help text is only read for single checkboxes ("I agree to ..."), where the label can be short."""
    if q["kind"] == "file":
        return None
    text = q["label"] + (f" {q.get('description') or ''}" if q["kind"] == "checkbox" else "")
    for topic, rx in ASK_ALI:
        if rx.search(text):
            return topic
    return None


def is_yes_no(options):
    """True if the options are answers like Yes / No / Unsure (not a list of things to pick from)."""
    return bool(options) and any(norm(o).split(" ")[0] in ("yes", "no") for o in options) and len(options) <= 4


# ---------------------------------------------------------------- matching an answer to the offered options
def pick_option(value, options):
    """Return (option, exact). exact=False means it's the closest option, i.e. a guess to double-check."""
    if not options:
        return value, True
    v = norm(value)
    for o in options:
        if norm(o) == v:
            return o, True
    year = re.search(r"\b(19|20)\d\d\b", str(value))
    if year and any(re.fullmatch(r"(19|20)\d\d", norm(o)) for o in options):  # options are plain years
        for o in options:
            if norm(o) == year.group(0):
                return o, True
    starts = [o for o in options  # "Yes" vs "Yes, I am authorized..."; shortest first, so "United States" picks
              if norm(o).startswith(v + " ")  # "United States of America", not "...Minor Outlying Islands"
              or (len(v) > 3 and (v in norm(o).split(" ") or norm(o).startswith(v)))]
    if starts:
        return min(starts, key=len), True
    # No exact match: accept only a CLEARLY matching option (flagged as a guess). Anything else returns
    # (None, False) and the field is left for Ali. (A loose "closest" once turned a phone number into Albania.)
    close = [o for o in options if _close(v, o)]
    if close:
        return max(close, key=lambda o: difflib.SequenceMatcher(None, v, norm(o)).ratio()), False
    return None, False


def _close(v, o):
    """Clearly matching: nearly the same text, or every real word of one is in the other ("Bachelor's" ~
    "Bachelor of Science", "Online job board" ~ "Job Board")."""
    no = norm(o)
    if not v or not no:
        return False
    if difflib.SequenceMatcher(None, v, no).ratio() >= 0.8:
        return True
    vw, ow = {w for w in v.split() if len(w) >= 3}, {w for w in no.split() if len(w) >= 3}
    return bool(vw) and bool(ow) and (vw <= ow or ow <= vw)


US_BAD = re.compile(r"minor outlying|virgin islands|samoa|guam|puerto rico|mariana", re.I)


def us_option(options, prefer=()):
    """The United States option and nothing else: exact preferred texts first, then the one option that names the
    United States/USA (never Minor Outlying Islands, Virgin Islands, or another +1 country). None if unclear."""
    for want in prefer:
        for o in options:
            if norm(o) == norm(want):
                return o
    us = [o for o in options if re.search(r"\bunited states\b|\busa\b|^us\b", norm(o)) and not US_BAD.search(o)]
    return us[0] if len(us) == 1 else None


# Low-risk lists ("how did you hear about us", referral source): a wrong pick costs nothing, so take the closest
# reasonable option in this order, and always show it in the double-check box. Never a referral/employee/event
# option (that would claim something that didn't happen).
SOURCE_Q_RE = re.compile(r"how did you (hear|learn|find)|where did you (hear|find|see|learn)|hear(d)? about|"
                         r"learn(ed)? about (this|us|the)|referral source|how you heard|^source$|candidate source|"
                         r"source of (application|applicant|candidate)", re.I)
SOURCE_PREFS = [r"job ?boards?|online|internet|job (site|search|posting)|indeed|handshake|glassdoor|ziprecruiter|"
                r"simplify|job aggregator",
                r"company('?s)? (web ?site|careers?)|careers? (site|page|web ?site)|corporate (web ?)?site|web ?site",
                r"linked ?in",
                r"\bother\b"]
SOURCE_NOT = re.compile(r"refer|employee|recruiter|agency|career fair|job fair|event|conference|campus|"
                        r"university|college|professor|friend|family|former|alumni|rehire|internal|veteran|"
                        r"newspaper|radio|tv\b|television|magazine|billboard|select one", re.I)
SOURCE_DEFAULT = "Job Board / Online"


def is_source_q(q):
    return bool(SOURCE_Q_RE.search(norm(q.get("label", "")))) and not is_yes_no(q.get("options"))


def source_pick(options):
    """Closest reasonable 'how did you hear' option: Job Board/Online > Company Website > LinkedIn > Other >
    first option that isn't a referral/event/etc. None if every option would claim something untrue."""
    ok = [o for o in options if o and o.strip() and not SOURCE_NOT.search(o)]
    for pref in SOURCE_PREFS:
        for o in ok:
            if re.search(pref, o, re.I):
                return o
    return ok[0] if ok else None


def is_us(value):
    return isinstance(value, str) and bool(re.fullmatch(r"(the )?(united states( of america)?|usa|us)( 1)?",
                                                        norm(value)))


SCHOOL_Q_RE = re.compile(r"\b(school|university|college|institution)\b")
SCHOOL_FILLER = {"of", "the", "at", "campus", "in"}
SCHOOL_GENERIC = {"university", "college", "institute", "state", "school", "community", "technology"}


def is_school_q(q):
    return bool(q) and bool(SCHOOL_Q_RE.search(norm(q.get("label", "")))) and \
        not re.search(r"\b(high school|degree|field|major|gpa)\b", norm(q.get("label", ""))) and \
        not is_yes_no(q.get("options")) and not MULTI_EDU_RE.search(norm(q.get("label", "")))


SCHOOL_OK_EXTRA = SCHOOL_FILLER | {"university", "campus"}  # words an option may have beyond the key words


def _school_name_parts(value):
    """'University of Michigan-Riverton' -> ('University of Michigan', 'Riverton'): the name and the campus."""
    parts = re.split(r"\s*[-–—,]\s*", str(value).strip(), maxsplit=1)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 and parts[1].strip() else (str(value).strip(), "")


def _initials(name):
    return "".join(w[0] for w in name.split() if w.lower() not in SCHOOL_FILLER).upper()  # 'UM'


def _school_words(s, abbr=None):
    words = set()
    for w in norm(s).split():
        if abbr and w == abbr[0].lower():  # 'UM' -> university michigan
            words |= abbr[1]
        elif w not in SCHOOL_FILLER:
            words.add(w)
    return words


def school_pick(value, options):
    """An option that clearly means the same school and campus: it has every key word ('michigan', 'riverton';
    'UM' counts as University of Michigan) in any order or punctuation, and no other real word. So
    'University of Michigan - Riverton', 'Michigan, University of - Riverton' and 'UM-Riverton' match, while
    'University of Michigan' (Ann Arbor), '... - Flint', 'Riverton High School' or 'Henry Ford College - Riverton,
    Michigan' never do. Returns the first match or None."""
    name, _campus = _school_name_parts(value)
    abbr = (_initials(name), _school_words(name))
    want = _school_words(value) - SCHOOL_GENERIC
    if not want:
        return None
    for o in options:
        have = _school_words(o, abbr)
        if want <= have and have <= want | SCHOOL_OK_EXTRA | (_school_words(value) & SCHOOL_GENERIC):
            return o
    return None


def school_searches(value):
    """What to type into a school search, in order (stops at the first that shows a match). For
    'University of Michigan-Riverton': 'University of Michigan Riverton', 'Riverton', 'Michigan', 'UM Riverton'."""
    name, campus = _school_name_parts(value)
    key = " ".join(w for w in name.split() if w.lower() not in SCHOOL_FILLER | SCHOOL_GENERIC)
    if campus:
        out = [f"{name} {campus}", campus, key]
        if len(_initials(name)) >= 2:
            out.append(f"{_initials(name)} {campus}")
    else:
        out = [name, key]
    seen, res = set(), []
    for s in out:
        if s.strip() and s.lower() not in seen:
            seen.add(s.lower())
            res.append(s)
    return res


FOS_Q_RE = re.compile(r"\b(field of study|fields of study|major|area of study|discipline|concentration)\b")
FOS_SEARCHES = ["Computer Science", "Computer and Information Science", "Computer Information Systems",
                "Information Systems", "Information Technology", "Computer Engineering", "Software Engineering"]
FOS_ACCEPT = ["Computer Science", "Computer and Information Science", "Computer Information Systems",
              "Computer Information Science", "Information Systems", "Information Technology", "Software Engineering",
              "Computer Engineering"]
FOS_FILLER = {"and", "of", "the", "in", "for"}


DEGREE_ACCEPT = ["Bachelor of Science", "B.S.", "BS", "Bachelor's Degree", "Bachelor's", "Bachelor of Arts and Sciences",
                 "Bachelor"]
DEGREE_NEVER = re.compile(r"\b(master|masters|associate|associates|doctor|doctorate|phd|ph d|certificate|"
                          r"certification|high school|ged|mba|diploma)\b")
DEGREE_Q_RE = re.compile(r"\bdegree\b")


def is_degree_q(q):
    """'Degree' (which degree you're earning), not 'Degree status', 'more than one degree?' or a Yes/No question."""
    L = norm((q or {}).get("label", ""))
    return bool(DEGREE_Q_RE.search(L)) and not re.search(r"\b(status|actual|expected|highest|level|completed)\b", L) \
        and not MULTI_EDU_RE.search(L) and not is_yes_no((q or {}).get("options"))


def degree_lists(p):
    """Accepted degree names in your preference order, from profile.yaml education.degree_accept."""
    e = (p or {}).get("education") or {}
    return list(e.get("degree_accept") or ([e["degree"]] if e.get("degree") else []) + DEGREE_ACCEPT)


def _degree_key(s):
    """'Bachelor's Degree' / 'Bachelors' / 'Bachelor' -> 'bachelor'; 'B.S.' / 'BS' -> 'bs';
    'Bachelor of Science (B.S.)' -> 'bachelorofscience'."""
    s = re.sub(r"\([^)]*\)", " ", str(s).lower())  # '(B.S.)' after the name
    s = re.sub(r"\bdegree\b", " ", s)
    s = re.sub(r"[^a-z]", "", s)
    return re.sub(r"(?<=bachelor)s$", "", s)


def degree_match(options, accept=DEGREE_ACCEPT, major_accept=None):
    """(option, accepted entry it matched) or (None, None). The first option, in your preference order, that IS one
    of the accepted degree names (spelling, plural, apostrophe, 'Degree' and '(B.S.)' ignored), or 'Bachelor of
    Science in <your major / a close field>'. Never Master's, Associate, Doctorate, Certificate, High School, GED,
    MBA or a 'Bachelor of' anything else."""
    ok = [o for o in options if o and not DEGREE_NEVER.search(norm(o))]
    for name in accept:
        for o in ok:
            if _degree_key(o) == _degree_key(name):
                return o, name
    for o in ok:  # "Bachelor of Science in Computer Science"
        m = re.match(r"^\s*(bachelor of science|b\.?\s?s\.?)\s+in\s+(.+)$", o, re.I)
        if m and field_of_study_pick([m.group(2)], major_accept or FOS_ACCEPT):
            return o, "Bachelor of Science in <your field>"
    return None, None


def degree_pick(options, accept=DEGREE_ACCEPT, major_accept=None):
    return degree_match(options, accept, major_accept)[0]


def is_field_of_study_q(q):
    return bool(q) and bool(FOS_Q_RE.search(norm(q.get("label", "")))) and not is_yes_no(q.get("options"))


def field_of_study_lists(p):
    """(searches, accepted names in preference order) from profile.yaml education, else the defaults."""
    e = (p or {}).get("education") or {}
    return (list(e.get("field_of_study_searches") or FOS_SEARCHES),
            list(e.get("field_of_study_accept") or FOS_ACCEPT))


def _fos_words(s):
    """'Computer and Information Sciences' -> {'computer', 'information', 'science'} (plurals and 'and' ignored)."""
    return {re.sub(r"(?<=[a-z]{4})s$", "", w) for w in norm(str(s).replace("&", " and ")).split() if w not in FOS_FILLER}


def field_of_study_match(options, accept=FOS_ACCEPT):
    """(option, accepted entry it matched) or (None, None): the option that IS one of the accepted fields (same
    words in any order, plural or '&' allowed), the most preferred first. Never an unrelated field."""
    for name in accept:
        want = _fos_words(name)
        for o in options:
            if want and _fos_words(o) == want:
                return o, name
    return None, None


def field_of_study_pick(options, accept=FOS_ACCEPT):
    return field_of_study_match(options, accept)[0]


# "Have you attended more than one college?", "How many degrees/education entries do you have?" -> No / one.
MULTI_EDU_RE = re.compile(r"\b(more than one|multiple|another|other|additional|second)\b.{0,40}"
                          r"\b(college|university|universities|colleges|school|schools|degree|degrees|education)\b|"
                          r"\bhow many\b.{0,40}\b(college|colleges|universit\w*|school|schools|degree|degrees|education)")


def education_count_answer(q):
    """You have ONE college (one education entry). Returns (value, exact) or None."""
    L, opts = norm(q.get("label", "")), q.get("options") or []
    if not MULTI_EDU_RE.search(L):
        return None
    if re.search(r"\bhow many\b", L):
        if not opts:
            return "1", True
        for o in opts:
            if norm(o) in ("1", "one", "1 one"):
                return o, True
        return None
    if is_yes_no(opts) or not opts:
        return _yes_no("No", opts) if opts else ("No", True)
    return None


def search_text(value):
    """What to type into a searchable list: 'United States of America (+1)' -> 'United States of America'."""
    return re.sub(r"\s*\([^)]*\)", "", str(value)).strip() or str(value)


def _yes_no(value, options):
    """Pick the Yes-ish or No-ish option."""
    want = "yes" if str(value).lower().startswith("y") else "no"
    for o in options or []:
        if norm(o).split(" ")[:1] == [want]:
            return o, True
    return pick_option(want, options)


# ---------------------------------------------------------------- 1. profile facts
def _eeo(field, value, options):
    """Demographic answers: profile value, else 'decline to answer' (hard rule 3)."""
    if not options:
        return value, True
    if value and not DECLINE.search(str(value)) and str(value).lower() != "decline_to_answer":
        v = str(value).lower()
        if field == "gender":
            for o in options:
                n = norm(o)
                if ("female" in v or "woman" in v) and ("female" in n or "woman" in n):
                    return o, True
                if v in ("male", "man") and re.search(r"\b(male|man)\b", n) and "female" not in n:
                    return o, True
        if field == "veteran" and "not" in v:
            for o in options:
                if re.search(r"\bnot\b|\bno\b", norm(o)) and not DECLINE.search(o):
                    return o, True
        if field == "disability" and v.startswith("no"):
            for o in options:
                if re.search(r"^no\b|do not have|don'?t have", norm(o)):
                    return o, True
        if field == "hispanic" and v.startswith("no"):
            for o in options:
                if norm(o).startswith("no"):
                    return o, True
        opt, exact = pick_option(value, options)
        if exact:
            return opt, True
    for o in options:
        if DECLINE.search(o):
            return o, True
    return pick_option(str(value or "decline"), options)


def profile_answer(q, p):
    """Return (value, exact) from profile.yaml, or None if the profile doesn't cover this question."""
    r = _profile_answer(q, p)
    # A yes/no question must get a yes/no answer; otherwise the profile didn't really cover it.
    if r and is_yes_no(q.get("options")) and (not r[1] or norm(str(r[0])).split(" ")[0] not in ("yes", "no")):
        return None  # a "closest option" pick on a Yes/No question means the profile didn't answer it
    return r


def _profile_answer(q, p):
    L = norm(q["label"])
    opts = q.get("options") or []
    loc, edu, w, eeo = p.get("location", {}), p.get("education", {}), p.get("work_authorization", {}), p.get("eeo", {})
    links = p.get("links", {})

    def has(*words):
        return any(re.search(rf"\b{w}\b", L) for w in words)

    if q["kind"] == "file":
        return None
    if has("first name", "given name", "preferred first name", "preferred name", "legal first name"):
        return p["name"]["first"], True
    if has("last name", "family name", "surname", "legal last name"):
        return p["name"]["last"], True
    if L in ("name", "full name", "legal name", "your name", "full legal name") or has("full name"):
        return f"{p['name']['first']} {p['name']['last']}", True
    if has("email", "e mail"):
        return p.get("email"), True
    if PHONE_RE.search(L) or EMERGENCY_RE.search(L):
        return None  # phone and emergency-contact fields: phone_rule() only
    if has("linkedin"):
        return links.get("linkedin"), True
    if has("github"):
        return links.get("github"), True
    if has("website", "portfolio", "personal site", "personal url") and links.get("github"):
        return links.get("github"), False  # GitHub is the closest thing to a portfolio: double-check
    if q["kind"] == "location" or has("current location", "where are you located", "location city", "city and state"):
        return f"{loc.get('city')}, {loc.get('state')}", True
    if has("street", "address line 1", "address 1") or L == "address":
        return loc.get("street_address"), True
    short = len(L) <= 30
    if has("city") and short:
        return loc.get("city"), True
    if (L in ("state", "province", "state province", "state or province", "state of residence")
            or (L.startswith("state ") and short)):
        if not opts:
            return loc.get("state"), True
        r = pick_option(loc.get("state"), opts)
        if r[0] is None and STATE_ABBR.get(norm(loc.get("state"))):  # "Michigan" offered as "MI"
            r = pick_option(STATE_ABBR[norm(loc.get("state"))], opts)
        return r if r[0] else None
    if has("zip", "postal"):
        return str(loc.get("zip")), True
    if has("country") and (short or has("country of residence")) and not has("countries"):
        if not opts:
            return "United States", True  # typed into a search list; the US-only pick happens there
        o = us_option(opts, ["United States of America", "United States", loc.get("country") or ""])
        return (o, True) if o else None
    multi = education_count_answer(q)  # one college only: "more than one college?" -> No, "how many?" -> 1
    if multi:
        return multi
    if (q["kind"] == "school" or has("school", "university", "college", "institution")) and \
            not has("year in school"):
        if has("high school"):
            return None
        if not opts:
            return edu.get("school"), True
        o = school_pick(edu.get("school"), opts)  # same key words only: never another campus
        return (o, norm(o) == norm(edu.get("school"))) if o else None
    if has("graduation", "grad date", "expected to graduate", "graduation date", "anticipated graduation"):
        if opts:
            return pick_option(edu.get("graduation", ""), opts)
        return edu.get("graduation"), True
    if is_degree_q(q):  # the degree you're earning: your accepted names only, never another degree type
        if not opts:
            return edu.get("degree"), True
        o = degree_pick(opts, degree_lists(p), field_of_study_lists(p)[1])
        return (o, norm(o) == norm(edu.get("degree") or "")) if o else None
    if has("degree", "level of education", "education level", "highest level"):
        return pick_option("Bachelor's", opts) if opts else (edu.get("degree"), True)
    if has("year in school", "class standing", "current year", "academic standing", "class year"):
        return pick_option(edu.get("current_year"), opts) if opts else (edu.get("current_year"), True)
    if has("sponsor", "sponsorship", "require a visa", "need a visa", "visa sponsorship"):
        return _yes_no("yes" if w.get("requires_sponsorship_now_or_future") else "no", opts) if opts else \
            ("Yes" if w.get("requires_sponsorship_now_or_future") else "No", True)
    if has("authorized", "authorised", "eligible to work", "legally", "right to work", "work authorization"):
        return _yes_no("yes" if w.get("authorized_to_work_in_us") else "no", opts) if opts else ("Yes", True)
    if has("citizen", "citizenship") and not has("dual"):
        if opts and any(norm(o).startswith(("yes", "no")) for o in opts):
            return _yes_no("yes" if w.get("us_citizen") else "no", opts)
        return pick_option("U.S. Citizen", opts) if opts else ("U.S. Citizen", True)
    if has("hispanic", "latino", "latinx"):
        return _eeo("hispanic", eeo.get("hispanic_or_latino"), opts)
    if has("gender", "sex") and not has("sexual orientation", "transgender"):
        return _eeo("gender", eeo.get("gender"), opts)
    if has("race", "ethnicity", "racial"):
        return _eeo("race", eeo.get("race"), opts)
    if has("veteran", "military", "armed forces"):
        return _eeo("veteran", eeo.get("veteran"), opts)
    if has("disability", "disabled"):
        return _eeo("disability", eeo.get("disability"), opts)
    if has("sexual orientation", "transgender", "lgbt"):
        return _eeo("other", None, opts)
    if has("pronoun"):
        return pick_option(p.get("pronouns"), opts) if opts else (p.get("pronouns"), True)
    if is_source_q(q):  # low-risk: closest reasonable option, always flagged for the double-check box
        if not opts:
            return SOURCE_DEFAULT, False  # a (nested) search list: the site adapter walks it with source_pick
        o = source_pick(opts)
        return (o, False) if o else None
    if has("language", "languages") and q["kind"] == "multi":
        want = [l.split(" ")[0] for l in p.get("languages", [])] + ["Persian"]
        chosen = [o for o in opts if any(norm(w) in norm(o).split(" ") for w in want)]
        return (chosen, True) if chosen else None
    return None


# ---------------------------------------------------------------- start dates: never before 2027 or today
MONTH_NUM = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
SEASON_NUM = {"spring": 1, "winter": 1, "summer": 5, "fall": 9, "autumn": 9}
DATE_RE = re.compile(r"\b(?:(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?|(spring|winter|summer|fall|autumn))?"
                     r"[\s,'-]*((?:19|20)\d\d)\b", re.I)
NUM_DATE_RE = re.compile(r"\b(?:(20\d\d)-(\d{1,2})(?:-\d{1,2})?|(\d{1,2})/(?:\d{1,2}/)?(20\d\d))\b")
NOW_RE = re.compile(r"\b(immediately|asap|as soon as possible|right away|right now)\b", re.I)
START_RE = re.compile(r"\b(start|starting|begin|availability date|available date)\b", re.I)
DATE_Q_RE = re.compile(r"\b(start|starting|begin|availab\w*|which terms?|semester|season)\b", re.I)
NOT_START_RE = re.compile(r"\b(education|school|degree|graduat\w*|employment|employer|job history|work history|"
                          r"end date|attended)\b", re.I)


def start_floor(p):
    """Earliest allowed start (year, month): the later of today and form_answers 'earliest' (2027-01-01)."""
    t = date.today()
    floor = (t.year, t.month)
    for fa in p.get("form_answers", []):
        e = fa.get("earliest")
        if e:
            y, m = (e.year, e.month) if hasattr(e, "year") else tuple(int(x) for x in str(e).split("-")[:2])
            floor = max(floor, (y, m))
    return floor


def dates_in(value):
    """All (year, month) dates mentioned in an answer or option, e.g. 'May 2026', 'Summer 2027', '05/2027'."""
    text = " ".join(map(str, value)) if isinstance(value, list) else str(value)
    out = []
    for mon, season, year in DATE_RE.findall(text):
        out.append((int(year), MONTH_NUM[mon[:3].lower()] if mon else SEASON_NUM[season.lower()] if season else 1))
    for y1, m1, m2, y2 in NUM_DATE_RE.findall(text):
        out.append((int(y1), int(m1)) if y1 else (int(y2), int(m2)))
    if NOW_RE.search(text):
        t = date.today()
        out.append((t.year, t.month))
    return out


def too_early(value, floor):
    return any(d < floor for d in dates_in(value))


def is_date_q(q):
    return bool(DATE_Q_RE.search(q["label"])) and not NOT_START_RE.search(q["label"])


def _start_answer(q, fa, p):
    """May 2027 if offered, else the earliest option in 2027 or later (flagged). (None, ...) = ask Ali."""
    opts, want, floor = q.get("options") or [], str(fa.get("answer")), start_floor(p)
    if not opts:
        return want, True, ""
    dated = sorted((dates_in(o)[0], i, o) for i, o in enumerate(opts) if dates_in(o) and not too_early(o, floor))
    for d, _, o in dated:
        if dates_in(want) and d == dates_in(want)[0] and not re.search(r"spring|summer|fall|autumn|winter", o, re.I):
            return o, True, ""
    if dated:
        return dated[0][2], False, f"{want} not offered: earliest option in 2027 or later"
    return None, False, "no start date in 2027 or later is offered: you choose"


# ---------------------------------------------------------------- consent rules (form_answers with consent: true)
# Confirming a FACT about Ali (eligibility, legal status, "true and accurate", signatures) is never a consent:
# those always pause for Ali (hard rule 3).
CERT_RE = re.compile(r"\bcertif(y|ies)\b|\battest|\bi confirm\b|confirm (that|the)|true (and|,) (accurate|complete|correct)|"
                     r"accurate and complete|eligib|legally|legal status|authori[sz]ed to work|work authori[sz]ation|"
                     r"citizen|immigration|\bvisa\b|sponsor|signature|e-?sign|under penalty|background check|"
                     r"drug (test|screen)", re.I)
CONSENT_CTX = re.compile(r"consent|agree|opt[ -]?(in|out)|permission|allow|authori[sz]e|accept|acknowledge|receive|"
                         r"may (we|contact)|can we|\bjoin\b|\bokay\b|\bok\b|subscribe|sign (me )?up|would you like|wish to|"
                         r"i understand|by (checking|submitting|clicking)", re.I)
NO_WORDS = re.compile(r"\b(no|not|don'?t|do not|decline|opt out|unsubscribe|disagree|refuse)\b", re.I)


def _consent_option(want, opts):
    """The option meaning yes (I consent) or no (I don't)."""
    yes_no = [o for o in opts if norm(o).split(" ")[:1] in (["yes"], ["no"])]
    if yes_no:
        return _yes_no(want, opts)
    for o in opts:
        if (want == "No") == bool(NO_WORDS.search(o)):
            return o, True
    return pick_option(want, opts)


def consent_answer(q, p):
    """Data/privacy, AI-notetaker/recording, SMS (Yes) and marketing (No) consents. None = not a consent."""
    text = f"{q['label']} {q.get('description') or ''}"
    if CERT_RE.search(text) or not CONSENT_CTX.search(f"{text} {' '.join(q.get('options') or [])}"):
        return None
    for topic, rx in ASK_ALI:  # salary, criminal history, non-compete, GPA always go to Ali
        if topic != "legal attestation" and rx.search(text):
            return None
    t = norm(text)
    for fa in p.get("form_answers", []):
        if not fa.get("consent") or not any(re.search(rf"\b{re.escape(norm(k))}\b", t) for k in fa.get("ask", [])):
            continue
        want = "Yes" if str(fa.get("answer")).lower().startswith("y") else "No"
        why = f"consent rule: {fa.get('consent')} -> {want}"
        opts = q.get("options") or []
        if q["kind"] == "checkbox" or not opts:
            return want, True, why  # checkbox: Yes = tick it, No = leave it unticked
        opt, exact = _consent_option(want, opts)
        return opt, exact, why
    return None


# ---------------------------------------------------------------- phone and emergency-contact fields (every site)
STATE_ABBR = {"michigan": "MI"}
PHONE_RE = re.compile(r"\b(phone|telephone|mobile|cell|cellphone|extension|ext|dialing code|dial code|calling code)\b")
EMERGENCY_RE = re.compile(r"\bemergency\b")
EXT_RE = re.compile(r"\b(extension|ext)\b")
CODE_RE = re.compile(r"\b(code|dialing|dial|calling|prefix)\b")
DEVICE_RE = re.compile(r"\b(device|type)\b")


def _phone_fa(p, kind):
    return next((fa for fa in p.get("form_answers", []) if fa.get("phone") == kind), {})


def phone_rule(q, p):
    """Phone and emergency-contact fields, from profile.yaml form_answers (phone: entries).
    Returns None (not a phone field) or (action, value, exact, note), action = fill | blank | ask."""
    L, opts = norm(q["label"]), q.get("options") or []
    emerg = EMERGENCY_RE.search(L)
    if not (PHONE_RE.search(L) or emerg):
        return None
    if is_yes_no(opts) and not CODE_RE.search(L):
        return None  # e.g. "Do you have a mobile phone? Yes/No"
    if EXT_RE.search(L):
        return "blank", None, True, "phone extension: always left blank"
    if CODE_RE.search(L) and (PHONE_RE.search(L) or "country" in L):
        fa = _phone_fa(p, "country_code")
        want = fa.get("answer") or "United States of America (+1)"
        if not opts:  # a searchable list: typed, then the US-only option is picked by the site adapter
            return "fill", want, True, "phone country code from your profile"
        o = us_option(opts, [want] + list(fa.get("fallback", [])))
        return ("fill", o, True, "phone country code from your profile") if o else \
            ("ask", None, False, "no clear 'United States (+1)' option: pick it yourself")
    if DEVICE_RE.search(L):
        fa = _phone_fa(p, "device_type")
        want = fa.get("answer") or "Mobile"
        if not opts:
            return "fill", want, True, "phone device type from your profile"
        for cand in [want] + list(fa.get("fallback", [])):
            o, exact = pick_option(cand, opts)
            if o and exact:
                return "fill", o, True, "phone device type from your profile"
        return "ask", None, False, f"no '{want}' or 'Cell' option: pick it yourself"
    if emerg and not re.search(r"\b(phone|telephone|mobile|cell|number)\b", L):
        ec = p.get("emergency_contact") or {}
        if re.search(r"\brelation", L):
            v = ec.get("relationship")
        elif re.search(r"\bfirst\b", L):
            v = (ec.get("name") or "").split(" ")[0]
        elif re.search(r"\b(last|surname)\b", L):
            v = " ".join((ec.get("name") or "").split(" ")[1:])
        elif re.search(r"\bname\b|^emergency contact$", L):
            v = ec.get("name")
        else:
            v = None
        if v and opts:
            v, exact = pick_option(v, opts)
            if not exact:
                v = None
        return ("fill", v, True, "emergency contact from your profile") if v else \
            ("ask", None, False, "emergency contact: not in your profile, fill it yourself")
    if opts:
        return None  # some other phone question with options: the normal rules handle it
    note = "" if re.fullmatch(r"(phone|phone number|mobile|mobile phone|mobile number|cell|cell phone|telephone|"
                              r"telephone number)", L) else "same number as your main phone"
    return "fill", p.get("phone"), True, note


# ---------------------------------------------------------------- 2. form_answers
def form_answer(q, p):
    L = norm(q["label"])
    opts = q.get("options") or []
    floor = start_floor(p)
    for fa in p.get("form_answers", []):
        if fa.get("consent") or fa.get("phone") or not any(re.search(rf"\b{re.escape(norm(k))}\b", L) for k in fa.get("ask", [])):
            continue  # consent entries are handled by consent_answer only
        ans = fa.get("answer")
        if fa.get("earliest"):  # start date
            if NOT_START_RE.search(q["label"]) or is_yes_no(opts):
                continue  # e.g. "Education - start date" or "Can you start in Jan-Sep 2027? Yes/No"
            return _start_answer(q, fa, p)
        if ans == "SELECT_ALL":
            ok = [o for o in opts if not too_early(o, floor)]  # never a 2026 (or past) term
            if q["kind"] == "multi":
                return (ok, True, "ticked every option offered" + (" from 2027 on" if len(ok) < len(opts) else "")) \
                    if ok else (None, False, "every option offered is before 2027: you choose")
            if opts:  # single choice: closest to the preferred window, flagged
                if not ok:
                    return None, False, "every option offered is before 2027: you choose"
                window = p.get("availability", {}).get("preferred_window", "")
                opt = (pick_option(window, ok)[0] if window else None) or ok[0]  # low-risk: closest, flagged
                yes = [o for o in ok if norm(o).startswith("yes")]
                return (yes[0] if yes else opt), False, "single-choice availability: closest to your preferred window"
            return None
        if is_yes_no(opts) and norm(str(ans)).split(" ")[0] not in ("yes", "no"):
            continue  # e.g. "In-person" doesn't answer "Are you OK working remotely? Yes/No"
        if not opts:
            return ans, True, ""
        for cand in [ans] + list(fa.get("fallback", [])):
            opt, exact = pick_option(cand, opts)
            if exact:
                return opt, True, ""
        opt, _ = pick_option(ans, opts)
        return opt, False, f'"{ans}" not offered; closest option'
    return None


# ---------------------------------------------------------------- 3. cache
def cache_get(con, q):
    if len(norm(q["label"])) < 4:  # an unlabelled field must never reuse another field's answer
        return None
    row = con.execute("SELECT * FROM answer_cache WHERE qkey=?", (qkey(q),)).fetchone()
    if not row:
        return None
    con.execute("UPDATE answer_cache SET used=used+1 WHERE id=?", (row["id"],))
    return json.loads(row["answer_json"]), row["source"], bool(row["is_guess"])


def cache_put(con, q, value, source, guess):
    if len(norm(q["label"])) < 4:
        return
    con.execute("""INSERT OR REPLACE INTO answer_cache(qkey, label, options_json, answer_json, source, is_guess, created)
                   VALUES (?,?,?,?,?,?,?)""",
                (qkey(q), q["label"][:500], json.dumps(q.get("options") or []), json.dumps(value), source,
                 int(guess), db.now()))
    con.commit()


# ---------------------------------------------------------------- 4. Claude (one call per form)
SYSTEM = """You answer job-application form questions for one student, using ONLY the facts given
(STUDENT PROFILE, FORM ANSWERS, RESUME TEXT). Never invent experience, skills, employers, dates, numbers or
awards.

For each question return:
- answer: for questions with options, copy one option text EXACTLY; for multi-select put the chosen option
  texts in answers; for text questions write a short factual answer (one line, no essays).
- based_on: the fact you used (quote a few words of the profile/resume), or "" if none.
- is_guess: true if no fact answers it exactly and you picked the closest option.
- must_ask_ali: true when the facts do not answer it and guessing would be wrong. ALWAYS true for: salary or pay,
  criminal history, non-compete or similar agreements, legal statements to agree to or certify, and any
  skill, tool, certification, license or experience question that the resume/profile does not clearly show
  (never answer "Yes" to a skill or experience the resume does not show).
Demographic questions not covered: choose the decline-to-answer option if there is one.
Start dates and terms: never any date in 2026 or earlier. Prefer May 2027, else the earliest 2027 option."""

SCHEMA = {
    "type": "object",
    "properties": {"answers": {"type": "array", "items": {
        "type": "object",
        "properties": {"key": {"type": "string"}, "answer": {"type": "string"},
                       "answers": {"type": "array", "items": {"type": "string"}},
                       "based_on": {"type": "string"}, "is_guess": {"type": "boolean"},
                       "must_ask_ali": {"type": "boolean"}},
        "required": ["key", "answer", "answers", "based_on", "is_guess", "must_ask_ali"],
        "additionalProperties": False}}},
    "required": ["answers"], "additionalProperties": False,
}


def claude_answers(con, cfg, here, questions, posting_id, company_id):
    """One call for all of a form's remaining questions. Returns ({key: result}, cost)."""
    if not questions:
        return {}, 0.0
    model = cfg.get("autofill", {}).get("model", "claude-haiku-5-5")
    p = rank.load_profile(here)
    facts = rank.profile_facts(p)
    resume = rank.resume_text(con, here / "resume.pdf")
    qs = [{"key": q["key"], "question": q["label"][:400], "help_text": (q.get("description") or "")[:300],
           "type": q["kind"], "options": (q.get("options") or [])[:60], "required": bool(q.get("required"))}
          for q in questions]
    user = (f"STUDENT PROFILE (JSON):\n{json.dumps(facts)}\n\nFORM ANSWERS:\n"
            f"{json.dumps([{'ask': f.get('ask'), 'answer': f.get('answer')} for f in p.get('form_answers', [])])}"
            f"\n\nRESUME TEXT:\n{resume}\n\nQUESTIONS (JSON):\n{json.dumps(qs)}")
    budget.check(con, cfg, model, len(SYSTEM) + len(user), MAX_TOKENS)
    client = budget.client()
    try:
        resp = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=SYSTEM, thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": user}])
    except Exception as e:
        budget.log(con, "autofill", model, None, posting_id=posting_id, company_id=company_id, ok=False,
                   note=budget.safe_error(e))
        raise
    usd = budget.log(con, "autofill", model, resp, posting_id=posting_id, company_id=company_id,
                     ok=resp.stop_reason == "end_turn", note=resp.stop_reason)
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        data = json.loads(text)["answers"]
    except (ValueError, KeyError):
        return {}, usd
    return {a["key"]: a for a in data}, usd


# ---------------------------------------------------------------- putting it together
def plan(con, cfg, here, questions, posting, fit_note, ask_fn, use_claude=True):
    """Decide every answer. ask_fn(question, topic) -> str/list/None is called for ask-Ali questions
    (None = leave it for Ali in the browser). Returns (answers, cost)."""
    p = rank.load_profile(here)
    out, todo, cost = [], [], 0.0
    floor = start_floor(p)

    def add(q, value, source, guess=False, ask=False, note=""):
        # Start dates / terms: never before 2027 or today, whatever the source (cache, Claude, closest option).
        if value not in (None, "", []) and source not in ("you (just now)", "your earlier answer") and is_date_q(q):
            if isinstance(value, list):
                kept = [v for v in value if not too_early(v, floor)]
                value, note = (kept, note) if kept else (None, "every choice was before 2027: you choose")
            elif too_early(value, floor):
                value, note = None, f"refused '{value}': start dates must be 2027 or later"
            if value is None:
                source, guess, ask = "left for you", False, True
        out.append({"key": q["key"], "label": q["label"], "kind": q["kind"], "required": q.get("required"),
                    "value": value, "source": source, "guess": guess, "ask": ask, "note": note})

    for q in questions:
        q["label"] = " ".join((q.get("label") or "").split())
    label_count = {}
    for q in questions:
        label_count[norm(q["label"])] = label_count.get(norm(q["label"]), 0) + 1
    for q in questions:
        if q["kind"] == "file":
            continue  # resume / cover letter handled by the site adapter
        if len(norm(q["label"])) < 2 or (label_count[norm(q["label"])] > 1 and q["kind"] in ("select", "combo", "text")
                                         and not profile_answer(q, p) and not phone_rule(q, p)):
            # unlabelled, or several fields share one label (e.g. start/end month and year): never guess
            if q.get("required"):
                add(q, None, "left for you", ask=True, note="unclear field (no label of its own): fill it yourself")
            else:
                add(q, None, "left blank", note="unclear optional field")
            continue
        r = consent_answer(q, p)
        if r:
            add(q, r[0], "consent rule", guess=not r[1], note=r[2])
            continue
        r = phone_rule(q, p)
        if r:
            action, value, exact, note = r
            if action == "fill" and value not in (None, ""):
                add(q, value, "profile (phone rules)", guess=not exact, note=note)
            elif action == "blank":
                add(q, None, "left blank", note=note)
            else:
                add(q, None, "left for you", ask=True, note=note)  # listed in the double-check box
            continue
        topic = ask_ali_topic(q)
        if topic:
            if topic == "GPA" and not q.get("required"):
                add(q, None, "left blank", note="GPA is never entered (optional field)")
                continue
            if topic not in NEVER_CACHE:
                hit = cache_get(con, q)
                if hit and hit[1] == "ali":
                    add(q, hit[0], "your earlier answer")
                    continue
            v = ask_fn(q, topic)
            if v in (None, "", []):
                add(q, None, "left for you", ask=True, note=f"{topic}: you answer this one")
            else:
                if topic not in NEVER_CACHE:
                    cache_put(con, q, v, "ali", False)
                add(q, v, "you (just now)")
            continue
        r = profile_answer(q, p)
        if r and r[0] not in (None, "", []):
            add(q, r[0], "profile", guess=not r[1], note="" if r[1] else
                "closest reasonable option (low-risk question)" if is_source_q(q) else "closest option to your profile")
            continue
        r = form_answer(q, p)
        if r and r[0] in (None, "", []):  # e.g. only 2026 start dates offered
            v = ask_fn(q, r[2])
            add(q, v or None, "you (just now)" if v else "left for you", ask=not v, note="" if v else r[2])
            continue
        if r:
            add(q, r[0], "form_answers", guess=not r[1], note=r[2])
            continue
        if q["kind"] == "textarea" or (q["kind"] == "text" and WHY_RE.search(q["label"])):
            if WHY_RE.search(q["label"]):
                from autofill import why  # researched answer, always shown in the double-check box
                try:
                    v, note, c, _ = why.answer(con, cfg, here, posting, q, use_claude)
                except budget.BudgetExceeded:
                    raise
                except Exception as e:
                    v, note, c = None, f"research failed ({budget.safe_error(e)[:80]}): please write it yourself", 0.0
                cost += c
                if v:
                    add(q, v, "researched answer", guess=True, note=note)
                else:
                    add(q, None, "left for you", ask=bool(q.get("required")), note=note)
            elif q.get("required"):
                add(q, None, "left for you", ask=True, note="written answer: please write this yourself")
            else:
                add(q, None, "left blank", note="optional written answer")
            continue
        hit = cache_get(con, q)
        if hit:
            add(q, hit[0], "earlier answer" if hit[1] == "claude" else "your earlier answer", guess=hit[2],
                note="from an earlier form" if hit[2] else "")
            continue
        if not q.get("required") and q["kind"] in ("text", "location"):
            add(q, None, "left blank", note="optional, not in your profile")
            continue
        todo.append(q)

    if todo and use_claude:
        results, cost = claude_answers(con, cfg, here, todo, posting["id"], posting["company_id"])
    else:
        results = {}
    for q in todo:
        a = results.get(q["key"])
        if not a:
            add(q, None, "left for you", ask=bool(q.get("required")),
                note="not answered (dry run)" if not use_claude else "Claude could not answer it")
            continue
        if not a["must_ask_ali"] and a["is_guess"] and norm(a["answer"]) in ("other", "unsure", "n a", "none"):
            a["must_ask_ali"] = True  # a guessed "Other" says nothing: ask instead
        if a["must_ask_ali"]:
            v = ask_fn(q, "not covered by your profile/resume")
            if v in (None, "", []):
                add(q, None, "left for you", ask=True, note="not covered by your profile or resume")
            else:
                cache_put(con, q, v, "ali", False)
                add(q, v, "you (just now)")
            continue
        opts = q.get("options") or []
        if q["kind"] == "multi":
            value = [o for o in opts if norm(o) in {norm(x) for x in a["answers"]}]
            guess = a["is_guess"] or not value
        elif opts:
            value, exact = pick_option(a["answer"], opts)
            guess = a["is_guess"] or not exact
        else:
            value, guess = a["answer"], a["is_guess"]
        if value in (None, "", []):
            add(q, None, "left for you", ask=bool(q.get("required")), note="no usable answer")
            continue
        skills = SKILLS_RE.search(q["label"])
        cache_put(con, q, value, "claude", guess or bool(skills))
        note = f"based on: {a['based_on'][:80]}" if a["based_on"] else "closest option"
        if skills:
            note = "skills/experience: check every answer matches your resume. " + note
        add(q, value, "Claude", guess=guess or bool(skills), note=note)
    return out, cost
