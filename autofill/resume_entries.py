"""Work history and education, copied WORD FOR WORD from resume.pdf (hard rule 2: no rewording).

One small Haiku call per resume version finds the entries; then a free local check confirms every string appears
verbatim in the resume text (only spacing/line breaks may differ). Anything that fails is dropped and left for Ali.
Saved in applyme.db (table resume_entries, keyed by the resume's hash). Review: python applyme.py resume-entries
"""
import hashlib
import json
import re

import budget
import db
import rank

MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}

SYSTEM = """You locate entries in a resume. Copy text EXACTLY as it appears in RESUME TEXT, character for
character (same words, spelling, punctuation, capitalization). Do not reword, shorten, fix or combine anything.
Leave a field "" if the resume does not state it. Only the Work Experience section counts as work experience
(not projects or hobbies)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "work_experience": {"type": "array", "items": {
            "type": "object",
            "properties": {"job_title": {"type": "string"}, "company": {"type": "string"},
                           "location": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
                           "description_lines": {"type": "array", "items": {"type": "string"}}},
            "required": ["job_title", "company", "location", "start", "end", "description_lines"],
            "additionalProperties": False}},
        "education": {"type": "array", "items": {
            "type": "object",
            "properties": {"school": {"type": "string"}, "degree": {"type": "string"},
                           "field_of_study": {"type": "string"}, "start": {"type": "string"},
                           "end": {"type": "string"}},
            "required": ["school", "degree", "field_of_study", "start", "end"],
            "additionalProperties": False}},
    },
    "required": ["work_experience", "education"],
    "additionalProperties": False,
}


def ws(s):
    return " ".join(str(s).split())


def mm_yyyy(s):
    my = month_year(s)
    return "-" if not my else f"{my[0]:02d}/{my[1]}" if my[0] else str(my[1])


def month_year(s):
    """'September 2024' -> (9, 2024); 'Present' -> None. Format conversion only."""
    m = re.search(r"([A-Za-z]+)\.?\s+(\d{4})", s or "")
    if m and m.group(1).lower() in MONTHS:
        return MONTHS[m.group(1).lower()], int(m.group(2))
    m = re.search(r"\b(\d{4})\b", s or "")
    return (None, int(m.group(1))) if m else None


def verify(entries, resume):
    """Drop any string that is not verbatim in the resume. Returns (clean entries, problems)."""
    hay, problems = ws(resume), []

    def ok(where, s):
        if not s or ws(s) in hay:
            return s
        problems.append(f"{where}: '{s[:60]}' is not word for word on the resume, left for you")
        return ""
    for i, w in enumerate(entries.get("work_experience", [])):
        for k in ("job_title", "company", "location", "start", "end"):
            w[k] = ok(f"work {i + 1} {k}", w[k])
        w["description_lines"] = [x for x in (ok(f"work {i + 1} description", l) for l in w["description_lines"]) if x]
        w["currently_work_here"] = bool(re.search(r"present|current|now", w["end"] or "", re.I))
    for i, e in enumerate(entries.get("education", [])):
        for k in ("school", "degree", "field_of_study", "start", "end"):
            e[k] = ok(f"education {i + 1} {k}", e[k])
    return entries, problems


def get(con, cfg, here, use_claude=True):
    """Returns (entries, problems, cost). Cached per resume version."""
    data = (here / "resume.pdf").read_bytes()
    sha = hashlib.sha256(data).hexdigest()[:16]
    row = con.execute("SELECT * FROM resume_entries WHERE sha=?", (sha,)).fetchone()
    if row:
        return json.loads(row["entries_json"]), json.loads(row["problems_json"]), 0.0
    if not use_claude:
        return {"work_experience": [], "education": []}, ["resume not parsed yet (dry run)"], 0.0
    resume = rank.resume_text(con, here / "resume.pdf")
    model = cfg.get("autofill", {}).get("model", "claude-haiku-5-5")
    user = f"RESUME TEXT:\n{resume}"
    budget.check(con, cfg, model, len(SYSTEM) + len(user), 3000)
    client = budget.client()
    try:
        resp = client.messages.create(
            model=model, max_tokens=3000, system=SYSTEM, thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": user}])
    except Exception as e:
        budget.log(con, "resume_entries", model, None, ok=False, note=budget.safe_error(e))
        raise
    cost = budget.log(con, "resume_entries", model, resp, ok=resp.stop_reason == "end_turn", note=resp.stop_reason)
    text = next((b.text for b in resp.content if b.type == "text"), "{}")
    try:
        entries = json.loads(text)
    except ValueError:
        entries = {"work_experience": [], "education": []}
    entries, problems = verify(entries, resume)
    con.execute("INSERT OR REPLACE INTO resume_entries VALUES (?,?,?,?,?)",
                (sha, json.dumps(entries), json.dumps(problems), db.now(), cost))
    con.commit()
    return entries, problems, cost


def cmd_show(con, cfg, here):
    entries, problems, cost = get(con, cfg, here)
    print("Exactly what autofill will type into Workday's My Experience page (copied from resume.pdf):\n")
    for i, w in enumerate(entries["work_experience"], 1):
        to = "  (I currently work here)" if w["currently_work_here"] else f"  ->  {mm_yyyy(w['end'])}"
        print(f"WORK {i}\n  Job title: {w['job_title']}\n  Company:   {w['company']}\n  Location:  {w['location'] or '-'}"
              f"\n  From:      {w['start']}  ->  {mm_yyyy(w['start'])}\n  To:        {w['end']}{to}"
              f"\n  Role description:")
        for l in w["description_lines"]:
            print(f"    {l}")
        print()
    for i, e in enumerate(entries["education"], 1):
        print(f"EDUCATION {i}\n  School:         {e['school']}\n  Degree:         {e['degree']}\n"
              f"  Field of study: {e['field_of_study']}\n  From / To:      {e['start'] or '-'} / {e['end'] or '-'}\n")
    for p in problems:
        print(f"  NOTE: {p}")
    print(f"(cost: ${cost:.4f}; $0 next time unless resume.pdf changes)")
