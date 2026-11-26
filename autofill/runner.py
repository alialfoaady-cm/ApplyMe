"""python applyme.py open N: fill the top N unapplied roles in the ApplyMe Chrome window, stopping BEFORE submit."""
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import budget
import db
import fetch
from autofill import browser, engine, forms, greenhouse, workday
from autofill.guard import GuardError

ACTIVE = ("new", "saved", "ready_to_review")


# ------------------------------------------------------------------ which site, and the form's address
def site_of(url):
    host = urlsplit(url).netloc.lower()
    if "greenhouse.io" in host or "gh_jid=" in url:
        return "greenhouse"
    if host == "jobs.lever.co":
        return "lever"
    if host == "jobs.ashbyhq.com":
        return "ashby"
    if "myworkdayjobs.com" in host or "myworkdaysite.com" in host:
        return "workday"
    return None


def form_url(site, url):
    if site == "greenhouse":
        return greenhouse.form_url(url)
    if site == "lever":
        m = re.match(r"(https://jobs\.lever\.co/[^/]+/[0-9a-f-]{36})", url)
        return m.group(1) + "/apply" if m else None
    if site == "ashby":
        m = re.match(r"(https://jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36})", url)
        return m.group(1) + "/application" if m else None
    return None


def pick_roles(con, cfg, n, refill=False, include_unsupported=False, only_id=None):
    sites = set(cfg.get("autofill", {}).get("sites", ["greenhouse", "lever", "ashby"]))
    hours = cfg.get("autofill", {}).get("refill_after_hours", 24)
    since = (datetime.now() - timedelta(hours=hours)).isoformat()
    rows = con.execute(f"""
        SELECT p.*, a.status, a.letter_approved, a.cover_letter_path, s.fit_note,
               COALESCE(s.score, p.rule_score, 0) AS best
        FROM postings p JOIN applications a ON a.posting_id=p.id LEFT JOIN scores s ON s.posting_id=p.id
        WHERE p.in_scope=1 AND p.active=1 AND a.status IN ({",".join("?" * len(ACTIVE))})
        ORDER BY best DESC, p.date_posted DESC""", ACTIVE).fetchall()
    chosen, skipped = [], []
    if only_id:
        rows = [r for r in rows if r["id"] == only_id]
        if not rows:
            print(f"#{only_id} is not an open, in-scope, unapplied role.")
    for r in rows:
        if len(chosen) >= n:
            break
        site = site_of(r["url"])
        if fetch.never_fetch(r["url"]):
            site = None
        if not refill and con.execute("SELECT 1 FROM fill_runs WHERE posting_id=? AND ts>=?", (r["id"], since)).fetchone():
            continue
        if site in sites:
            chosen.append((r, site))
        else:
            skipped.append((r, site or urlsplit(r["url"]).netloc))
            if include_unsupported:
                chosen.append((r, None))
    return chosen, skipped


# ------------------------------------------------------------------ asking Ali in the terminal
def make_ask(tab_label):
    def ask(q, topic):
        print(f"\n[{tab_label}] needs you ({topic}): {q['label'][:200]}")
        opts = q.get("options") or []
        for i, o in enumerate(opts, 1):
            print(f"   {i}. {o[:100]}")
        if topic in ("GPA", "salary"):
            print("   (this answer is NOT saved anywhere)")
        fmt = expected_format(q, topic)
        hint = ("number(s) like 1 or 1,3" if q["kind"] == "multi" else "one number") if opts else \
            (fmt[0] if fmt else "your answer")
        for attempt in (1, 2):  # a wrong format is re-asked once, then left for you
            try:
                v = input(f"   Type {hint}, or just press Enter to leave it for yourself in the browser: ").strip()
            except EOFError:
                v = ""
            if not v:
                return None
            value, problem = check_answer(q, v, fmt)
            if not problem:
                return value
            print(f"   That isn't a valid answer here ({problem})." + (" Try once more." if attempt == 1 else ""))
        print("   Left for you to fill in the browser.")
        return None
    return ask


# What a typed answer must look like, by question. (hint shown to you, pattern). Values are never echoed back.
DATE_FMT = ("a date like 09/2024, September 2024 or 2024", "DATE")
FORMATS = [
    (r"\b(phone|mobile|cell)\b(?!.*\btype\b)", "a 10-digit phone number", r"(\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}"),
    (r"\be-?mail\b", "an email address", r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}"),
    (r"\b(zip|postal)\b", "a 5-digit ZIP code", r"\d{5}(-\d{4})?"),
    (r"\bgpa\b", "a number like 3.2", r"[0-4](\.\d{1,2})?"),
    (r"\b(expected|desired|minimum) (salary|pay|compensation|wage|hourly rate)\b|\bsalary expectations?\b",
     "an amount like 25 or $25/hour", r"\$?\s?\d[\d,]*(\.\d+)?(k)?(\s?(/|per)\s?\w+)?"),
    (r"\b(how many|number of|years of)\b", "a number", r"\d+(\.\d+)?\+?"),
    (r"\b(start|end|graduation|completion|availability) date\b|^(from|to)\b|\bmonth and year\b", *DATE_FMT),
    (r"\b(what|which) year\b|\byear (of|you)\b", "a year like 2024", r"(19|20)\d\d"),
]


def expected_format(q, topic=""):
    """(hint, pattern) for questions with a fixed format; None = free text (any answer)."""
    if q.get("kind") == "date":
        return DATE_FMT
    L = (q.get("label") or "").lower() + (" gpa" if topic == "GPA" else "")
    for pat, hint, rx in FORMATS:
        if re.search(pat, L):
            return hint, rx
    return None


def check_answer(q, v, fmt):
    """Returns (value, problem). problem is None when the typed answer has a valid format."""
    opts = q.get("options") or []
    if opts:
        nums = re.findall(r"\d+", v)
        if not re.fullmatch(r"[\d,\s]+", v) or not nums or any(not 0 < int(x) <= len(opts) for x in nums):
            return None, f"type a number from 1 to {len(opts)}"
        if q["kind"] != "multi":
            if len(nums) != 1:
                return None, "type just one number"
            return opts[int(nums[0]) - 1], None
        return [opts[int(x) - 1] for x in nums], None
    if fmt and fmt[1]:
        if fmt[1] == "DATE":
            from autofill.workday import parse_date
            ok = parse_date(v) and 2000 <= parse_date(v)[1] <= 2040
        else:
            ok = re.fullmatch(fmt[1], v, re.I)
        if not ok:
            return None, f"expected {fmt[0]}"
    return v, None


def wait_for_ali(msg):
    print(f"\n>>> {msg}")
    for attempt in (1, 2):  # only Enter or s count; anything else is re-asked once, then treated as s (stop)
        try:
            v = input(">>> Press Enter when done, or type s to skip this role: ").strip().lower()
        except EOFError:
            v = "s"
        if v in ("", "s"):
            return v != "s"
        print("   Please press just Enter, or type s." if attempt == 1 else "   Stopping this role to be safe.")
    return False


# ------------------------------------------------------------------ one role
def fill_role(con, cfg, here, page, posting, site, dry_run=False):
    """Returns (answers, notes, cost). Never clicks submit (guard.py)."""
    notes, cost = [], 0.0
    url = form_url(site, posting["url"])
    if not url:
        return [], ["could not find the application form address; open it from the posting link"], 0.0
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    if site == "greenhouse":
        page.wait_for_selector("#first_name, #email", timeout=20000)

    # Sign-in pages and captchas: never typed through or solved (hard rule 5)
    for _ in range(3):
        b = browser.blocker(page)
        if not b:
            break
        if dry_run:
            return [], [f"page shows a {b}; skipped in dry run"], 0.0
        if b == "sign-in":
            msg = browser.try_google_sign_in(page, (rank_profile(here).get("email") or ""))
            if msg and "clicked" in msg and not browser.blocker(page):
                notes.append(msg)
                break
        if not wait_for_ali(f"#{posting['id']} {posting['company_name']}: the page shows a {b}. "
                            f"Please handle it yourself in that tab (ApplyMe never types passwords or solves captchas)."):
            return [], [f"skipped: {b}"], 0.0

    qs = forms.extract(page, site)
    if site == "greenhouse":  # options and required flags from the public API
        api = {q["key"]: q for q in greenhouse.questions(posting["url"])}
        for q in qs:
            a = api.get(q["key"])
            if a:
                q.update(label=a["label"] or q["label"], options=a["options"] or q["options"],
                         required=a["required"], description=a["description"])
            if q["kind"] == "combo" and not q["options"]:
                q["options"] = forms.read_combo_options(page, q["key"])

    # Files first (Lever reads the resume and fills fields; our answers then overwrite them)
    for q in [q for q in qs if q["kind"] == "file"]:
        L = q["label"].lower() + " " + q["key"].lower()
        if "cover" in L:
            if posting["letter_approved"] and posting["cover_letter_path"] and Path(posting["cover_letter_path"]).exists():
                if not dry_run:
                    forms.upload(page, q["key"], posting["cover_letter_path"])
                notes.append("attached your approved cover letter")
            elif q["required"]:
                notes.append(f"cover letter REQUIRED: run 'python applyme.py letter {posting['id']}', read it, then "
                             f"'python applyme.py approve {posting['id']}' and open this role again")
            else:
                notes.append(f"cover letter optional: none attached (letter {posting['id']} + approve {posting['id']} "
                             f"if you want one)")
        elif "resume" in L or "cv" in L or q["required"]:
            rp = resume_path(here)
            if not dry_run:
                forms.upload(page, q["key"], rp)
                page.wait_for_timeout(2500)
            print(f"   {'would upload' if dry_run else 'uploaded'} resume: {rp}")
            notes.append(f"attached resume (unchanged): {rp}")

    tab = f"#{posting['id']} {posting['company_name'][:20]}"
    ask = (lambda q, t: None) if dry_run else make_ask(tab)
    answers, cost = engine.plan(con, cfg, here, qs, posting, posting["fit_note"], ask)
    byq = {q["key"]: q for q in qs}
    prefilled = []
    for a in answers:
        if a["value"] in (None, "", []) or dry_run:
            continue
        q = byq[a["key"]]
        if q["kind"] != "file" and forms.has_value(page, q):  # never re-type a field that already shows a value
            prefilled.append(q["label"][:50])
            a["value"], a["source"], a["guess"], a["note"] = None, "already filled", False, "had a value: not touched"
            continue
        problem = None
        for _try in range(2):  # 2 tries max per field, each checked once; then it's left for Ali
            problem = forms.fill(page, q, a)
            if not problem:
                page.wait_for_timeout(300)
                if q["kind"] in ("file", "checkbox") or forms.has_value(page, q):
                    break  # it stuck (a reformatted value counts)
                problem = "the field didn't keep the value"
        if problem:
            a["note"] = f"{problem} after 2 tries: left for you (wanted: {browser._show(a['value'])})"
            a["value"], a["ask"] = None, True
    if prefilled:
        notes.append("already had a value, so ApplyMe didn't touch them (check them): " + ", ".join(prefilled))
    return answers, notes, cost


def resume_path(here):
    """The one file ever uploaded as the resume: the unchanged resume.pdf (hard rule 2)."""
    return (Path(here) / "resume.pdf").resolve()


def rank_profile(here):
    import rank
    return rank.load_profile(here)


# ------------------------------------------------------------------ the command
def open_roles(con, cfg, here, n, dry_run=False, refill=False, include_unsupported=False, only_id=None, watch=False,
               auto_advance=False):
    chosen, skipped = pick_roles(con, cfg, n, refill or dry_run, include_unsupported, only_id)
    if skipped:
        print(f"Skipped {len(skipped)} higher-ranked role(s) on sites autofill doesn't support yet:")
        for r, s in skipped[:10]:
            print(f"  #{r['id']:<5} {r['company_name'][:24]:24} {s}")
    if not chosen:
        print("No roles to open.")
        return
    rp = resume_path(here)
    if not rp.exists():
        print(f"Resume not found: {rp}\nPut your resume there (named resume.pdf) and run this again.")
        return
    print(f"Resume that will be uploaded (unchanged): {rp}")
    from playwright.sync_api import sync_playwright
    pw = None
    if dry_run:
        pw = sync_playwright().start()
        ctx = pw.chromium.launch(channel="chrome", headless=True).new_context()
        print("Dry run: reading the forms in a hidden browser. Nothing is filled.\n")
    else:
        if browser.start(cfg):
            print("Started the ApplyMe Chrome window. (First time? Sign in to Google in it once; it remembers you.)")
        pw, ctx = browser.connect(cfg)
    total = 0.0
    reports = here / "reports"
    reports.mkdir(exist_ok=True)
    try:
        for posting, site in chosen:
            print(f"\n=== #{posting['id']} {posting['company_name']} - {posting['title']} ({site or 'unsupported'})")
            page = ctx.new_page()
            if not site:
                page.goto(posting["url"])
                print("   opened unfilled (site not supported yet)")
                continue
            try:
                if site == "workday":
                    answers, notes, cost, review = workday.fill_role(
                        con, cfg, here, page, posting, rank_profile(here),
                        (lambda q, t: None) if dry_run else make_ask(f"#{posting['id']} {posting['company_name'][:20]}"),
                        wait_for_ali, rp, dry_run=dry_run, watch=watch, auto_advance=auto_advance,
                        debug_path=reports / f"wd_debug_{posting['id']}.jsonl")
                else:
                    answers, notes, cost = fill_role(con, cfg, here, page, posting, site, dry_run)
            except budget.BudgetExceeded as e:
                print(e)
                break
            except (GuardError, Exception) as e:
                print(f"   stopped: {budget.safe_error(e)}")
                continue
            total += cost
            if dry_run:  # labels and status only: values are never printed (they're in the browser box/report)
                for a in answers:
                    status = "left for you" if a["ask"] else "guess" if a["guess"] else \
                        "answered" if a["value"] not in (None, "", []) else "blank"
                    print(f"   {a['source']:22} {status:13} {a['label'][:70]!r}")
                for nt in notes:
                    print(f"   note: {nt}")
                continue
            browser.show_panel(page, posting, answers, notes)
            text = browser.summary_text(posting, answers, notes)
            path = reports / f"fill_{posting['id']}_{date.today()}.txt"
            path.write_text(text + "\n", encoding="utf-8")
            filled = sum(1 for a in answers if a["value"] not in (None, "", []))
            guesses = [a for a in answers if a["guess"] and a["value"] not in (None, "", [])]
            left = [a for a in answers if a["value"] in (None, "", []) and (a["ask"] or a.get("required"))]
            con.execute("INSERT INTO fill_runs(posting_id, ts, site, filled, guesses_json, left_json, cost_usd) "
                        "VALUES (?,?,?,?,?,?,?)", (posting["id"], db.now(), site, filled,
                                                   browser.dumps([a["label"] for a in guesses]),
                                                   browser.dumps([a["label"] for a in left]), cost))
            con.execute("UPDATE applications SET status='ready_to_review', updated_at=? "
                        "WHERE posting_id=? AND status IN ('new','saved')", (db.now(), posting["id"]))
            con.commit()
            print(f"   filled {filled}, {len(guesses)} guess(es) to double-check, {len(left)} left for you, "
                  f"${cost:.4f}. Saved: {path}")
    finally:
        if pw:
            pw.stop()  # disconnects only; the Chrome window and its tabs stay open for you
    print(f"\nAutofill cost this run: ${total:.4f}")
    print(budget.summary_text(con, cfg))
    if not dry_run:
        print("\nNothing was submitted. Review each tab, click Submit yourself, then run:"
              "\n  python applyme.py mark <#> applied")
