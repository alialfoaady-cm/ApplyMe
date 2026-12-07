"""Failure snapshots and an auto-drafted fix task.

When a run stops before the Review page (a field left for Ali, an unfamiliar page, a sign-in problem, Save and
Continue failing, the same page twice, a CAPTCHA...), ApplyMe saves a folder

    reports/snapshots/<role>_<page>_<YYYYmmdd-HHMMSS>/
        screenshot.png       the page (SKIPPED if it shows a password, the Gmail app password or email content)
        fields.json          field labels, control types, required yes/no, filled yes/no  (never values)
        debug_tail.jsonl     the last 30 debug lines for that page
        left_for_you.txt     the stop reason and every "left for you: '<question>' (reason)" line
        skipped.txt          only if the screenshot was skipped, and why

and writes TASK_DRAFT.md in the ApplyMe folder (never TASK.md): per failed field, what the control is, what was
expected, the probable cause and the rule fix, in the style of Ali's TASK.md files. It only DESCRIBES a fix: no code
is ever changed on a failed run, and nothing runs /task. reports/ is git-ignored; folders older than 14 days are
deleted automatically.
"""
import json
import re
import shutil
import time
from datetime import datetime
from pathlib import Path

KEEP_DAYS = 14
TAIL = 30

# A page is never photographed if it shows a password (a filled password box, or a revealed one), any secret
# ApplyMe holds in memory (company passwords, the Gmail app password), or email content (a webmail page).
UNSAFE_JS = r"""
(secrets) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const named = i => /pass(word)?|pwd/i.test([i.name, i.id, i.getAttribute('autocomplete'), i.getAttribute('aria-label'),
                                             i.getAttribute('data-automation-id'), i.placeholder].join(' '));
  for (const i of document.querySelectorAll('input')) {
    if (!vis(i) || !i.value) continue;
    if ((i.type || '').toLowerCase() === 'password') return 'a password box on the page has a value';
    if (named(i)) return 'a password is shown in plain text';
    if (secrets.some(s => s && i.value.includes(s))) return 'a field shows a saved secret';
  }
  const host = location.hostname.toLowerCase();
  if (/(^|\.)mail\.google\.com$|(^|\.)gmail\.com$|outlook\.(live|office)\.com$|mail\.yahoo\.com$/.test(host))
    return 'it is an email page';
  const text = document.body ? document.body.innerText : '';
  if (secrets.some(s => s && text.includes(s))) return 'the page shows a saved secret';
  return '';
}
"""


def base(here):
    """Where snapshots and the draft go (tests point this somewhere else)."""
    here = Path(here)
    return here / "reports" / "snapshots", here / "TASK_DRAFT.md"


def _slug(s, n=40):
    return re.sub(r"[^A-Za-z0-9]+", "-", str(s or "page")).strip("-")[:n] or "page"


def cleanup(snap_dir, now=None):
    """Delete snapshot folders older than 14 days."""
    now = now or time.time()
    if not snap_dir.exists():
        return 0
    gone = 0
    for d in snap_dir.iterdir():
        if d.is_dir() and now - d.stat().st_mtime > KEEP_DAYS * 86400:
            shutil.rmtree(d, ignore_errors=True)
            gone += 1
    return gone


def unsafe(page):
    """'' if the page may be photographed, else why not."""
    try:
        import budget
        secrets = [s for s in getattr(budget, "SECRETS", set()) if s and len(s) >= 6]
    except Exception:
        secrets = []
    try:
        return page.evaluate(UNSAFE_JS, secrets) or ""
    except Exception:
        return "the page could not be checked"


def save(here, role_id, page_title, reason, page, fields, debug_lines, left_lines, debug_path=None):
    """Write one snapshot folder. Returns its path. Never writes field values."""
    snap_dir, _ = base(here)
    snap_dir.mkdir(parents=True, exist_ok=True)
    cleanup(snap_dir)
    folder = snap_dir / f"{role_id}_{_slug(page_title)}_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while folder.exists():
        n += 1
        folder = folder.with_name(folder.name.rsplit("~", 1)[0] + f"~{n}")
    folder.mkdir(parents=True)
    why_not = unsafe(page) if page is not None else "no page"
    if why_not:
        (folder / "skipped.txt").write_text(f"screenshot skipped: {why_not}\n", encoding="utf-8")
    else:
        try:
            page.screenshot(path=str(folder / "screenshot.png"), full_page=True, timeout=10000)
        except Exception as e:
            why_not = f"the screenshot failed ({type(e).__name__})"
            (folder / "skipped.txt").write_text(f"screenshot skipped: {why_not}\n", encoding="utf-8")
    (folder / "fields.json").write_text(json.dumps(fields, indent=1, ensure_ascii=False), encoding="utf-8")
    (folder / "debug_tail.jsonl").write_text("".join(x if x.endswith("\n") else x + "\n" for x in debug_lines),
                                            encoding="utf-8")
    (folder / "left_for_you.txt").write_text(f"stopped: {reason}\n" + "".join(x + "\n" for x in left_lines),
                                             encoding="utf-8")
    if debug_path:
        with open(debug_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"snapshot": folder.name, "screenshot": not why_not,
                                "screenshot_skipped": why_not or None}) + "\n")
    return folder


# ---------------------------------------------------------------- TASK_DRAFT.md
def advice(reason, kind=""):
    """(probable cause, rule fix, needs the guard) from a 'left for you' / stop reason. Words only, no values."""
    r = (reason or "").lower()
    if r.startswith("guard") or "refused" in r:
        return ("the guard refused the click or key press", "only a guard change would allow it", True)
    if "question not recognized" in r or "not covered" in r:
        return ("no rule or form_answers entry matches this wording",
                "add a profile.yaml form_answers entry (or a rule) that matches this question by meaning", False)
    if "list didn't open" in r or "no option" in r and "open" in r:
        return ("the dropdown's list never showed readable options",
                "check how this control opens and where its options appear (debug_tail.jsonl open_dropdown lines)",
                False)
    if "no option clearly" in r or "no clear" in r or "no box clearly" in r:
        return ("the options are worded differently from what the strict rule accepts",
                "compare the option labels with the rule and widen it by meaning only if the meaning is clearly the same",
                False)
    if "didn't stay checked" in r or "didn't keep" in r or "didn't show" in r:
        return ("the page did not keep what was entered", "check the control type and how it is ticked or typed",
                False)
    if "timed out" in r:
        return ("the page was too slow or the control never became usable",
                "check the control; do NOT raise the 10-second limit without a reason", False)
    if re.search(r"attestation|certif|signature|salary|criminal|gpa|non-compete", r):
        return ("this is one of the questions that is always yours (attestation, signature, salary, GPA...)",
                "no fix: answer it yourself", False)
    if "unfamiliar page" in r or "isn't a workday application page" in r:
        return ("a page ApplyMe doesn't know", "decide whether ApplyMe should learn this page type", False)
    if re.search(r"captcha|lockout|locked|unusual activity|sign.?in|security check|not signed in", r):
        return ("a sign-in or security problem", "never bypassed: sign in or solve it yourself; check the sign-in "
                "debug lines", False)
    if "save and continue" in r or "workday still wants" in r:
        return ("Workday did not accept the page", "find which field Workday still wants (fields.json, screenshot)",
                False)
    if "appeared again" in r or "loop" in r:
        return ("the same page came back after Save and Continue", "find what Workday rejected on that page", False)
    return ("unknown", "read the snapshot to see what happened", False)


def write_draft(here, posting, items):
    """TASK_DRAFT.md from this run's failures (never TASK.md). items: dicts with page, folder, reason and fields
    (label, kind, expected, reason). Text only from labels, rule names and reasons: no personal values."""
    _, path = base(here)
    role = f"#{posting.get('id')} {posting.get('company_name', '')}".strip()
    guard = False
    out = [f"# TASK (DRAFT, written by ApplyMe after a failed run; read it, edit it, then copy it to TASK.md "
           f"yourself): fix what stopped {role}", ""]
    out.append("1. Diagnose first, change nothing: read the snapshot folder(s) below (screenshot.png, fields.json, "
               "debug_tail.jsonl, left_for_you.txt) and the newest wd_debug log, and tell me for each item: what kind "
               "of control it is, whether it was recognized, which rule or form_answers key it looked up, and the "
               "\"left for you\" reason.")
    n = 1
    for it in items:
        out.append("")
        out.append(f"   Page '{it['page']}' (snapshot: reports\\snapshots\\{it['folder']}): stopped because: "
                   f"{it['reason']}")
        for f in it["fields"] or [{"label": "(the page itself)", "kind": "", "expected": "", "reason": it["reason"]}]:
            cause, fix, needs_guard = advice(f["reason"], f.get("kind"))
            guard = guard or needs_guard
            out.append(f"   {n}) '{f['label']}' - control: {f.get('kind') or 'n/a'}; expected: "
                       f"{f.get('expected') or 'n/a'}; reason: {f['reason']}; probable cause: {cause}; "
                       f"rule fix: {fix}.")
            n += 1
    out += ["",
            "2. Fix: apply the rule fixes above that you agree with. Match by meaning, keep strict rules strict, "
            "never invent facts, never print personal values in logs.",
            "3. Regression tests on the fake pages for each fixed item.",
            "4. Run only the relevant tests plus the guard tests. No full suite. Don't commit. Don't edit "
            "autofill/guard.py. Never Submit."]
    if guard:
        out += ["",
                "NOTE: at least one item above can only be fixed by changing autofill/guard.py. ApplyMe never does that "
                "on its own: if you want it, write the exact guard change into TASK.md yourself and approve it there."]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path
