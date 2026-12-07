"""Workday (Phase 4b). One tab per role:
  job page -> Apply -> Apply Manually -> sign in / create account -> each page: read, answer, fill,
  Save and Continue -> STOP on the Review page (the button there is Submit: Ali clicks it).

Every click goes through guard.safe_click. Enter is never pressed. Passwords come from / go to Windows Credential
Manager only (accounts.py) and are typed with fill(); errors from password typing are replaced with a fixed message.
Page structure is read from Workday's data-automation-id markers. A per-page diagnostic file (labels and field
types only, never values) is written to reports/wd_debug_<#>.jsonl to help fix new page layouts.
"""
import json
from datetime import date
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from autofill import accounts, browser, engine, gmail, guard, resume_entries, snapshots
from autofill.guard import GuardError, safe_click
from playwright.sync_api import TimeoutError as PWTimeout

AID = lambda a: f'[data-automation-id="{a}"]'  # noqa: E731
OPTION = '[role="listbox"] [role="option"]:visible, [data-automation-id="promptOption"]:visible'
ERRORS = f'{AID("errorMessage")}:visible, {AID("errorBanner")}:visible, [role="alert"]:visible'
VERIFY_RE = re.compile(r"verify your (email|account)|verification (email|link)|check your (email|inbox)|"
                       r"sent (you )?an? (email|verification)|activate your account", re.I)
EXISTS_RE = re.compile(r"already (exists|in use|registered|have an account)|account with this email", re.I)
LOCKED_RE = re.compile(r"locked|too many (failed|attempts)", re.I)
BAD_LOGIN_RE = re.compile(r"(wrong|invalid|incorrect) (email|password|credentials)|could not sign in", re.I)

MAX_FIELD_TRIES = 2   # per field: after 2 tries that don't stick it is left for Ali and never touched again
MAX_SAME_ACTION = 3   # loop guard: the same action on the same field a 3rd time -> stop touching that field
MAX_PAGE_PASSES = 3   # per page: the 3rd time a page is still failing, pause and tell Ali which fields to fix
MAX_ROUNDS = 3        # per pass: re-read the page after filling, for fields that appear late (State after Country)


STEP_TIMEOUT_MS = 10000  # every click, type and wait on a Workday page gives up after 10 s (never hangs the run)


class LoopGuard(Exception):
    pass


class FieldTimeout(Exception):
    """A click/type on one field took longer than 10 s: the field is left for Ali (no retry)."""


# ------------------------------------------------------------------ reading a page
# A field's identity is Workday's own data-automation-id plus its position among visible fields with the same id
# ("formField-postalCode#1"). Nothing is written into the page, so re-rendered sections (Workday redraws the
# address block when Country changes) and fields that hide themselves can't shift the identities. Only whether a
# field HAS a value is read, never the value itself.
HAS_VALUE_JS = r"""
(c) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  if (c.querySelector('[data-automation-id="selectedItem"]')) return true;
  const btn = [...c.querySelectorAll('button[aria-haspopup="listbox"]')].find(vis);
  const typable = [...c.querySelectorAll('input')].some(i => vis(i) && !i.readOnly && !i.disabled &&
                                                        ['', 'text', 'search'].includes((i.getAttribute('type') || '').toLowerCase()));
  if (btn && !typable) { const v = clean(btn.innerText); return !!v && !/^select one$/i.test(v); }  // click dropdown
  if (c.querySelector('[data-uxi-widget-type="selectinput"], [data-automation-id="multiselectInputContainer"], [data-automation-id="searchBox"]'))
    return false;                      // a search list counts only once an option is picked (typed text doesn't)
  if (btn) { const v = clean(btn.innerText); return !!v && !/^select one$/i.test(v); }
  const boxes = c.querySelectorAll('input[type=radio], input[type=checkbox]');
  if (boxes.length) return [...boxes].some(b => b.checked || b.getAttribute('aria-checked') === 'true');
  const custom = c.querySelectorAll('[role=checkbox]');
  if (custom.length) return [...custom].some(b => b.getAttribute('aria-checked') === 'true');
  const y = c.querySelector('[data-automation-id="dateSectionYear-input"]');
  if (y) return !!clean(y.value);
  if (c.querySelector('input[type=file]'))
    return !!c.querySelector('[data-automation-id="file-upload-item"], [data-automation-id="fileName"]');
  const el = c.querySelector('textarea') || [...c.querySelectorAll('input:not([type=hidden])')].find(vis);
  return !!(el && clean(el.value));
}
"""

# What kind of list control a field has: 'dropdown' = a button that opens a list when clicked (no box to type in),
# 'search' = a text box you type a search into, '' = neither.
WIDGET_JS = r"""
(c) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const typable = [...c.querySelectorAll('input')].some(i => vis(i) && !i.readOnly && !i.disabled &&
                                                        ['', 'text', 'search'].includes((i.getAttribute('type') || '').toLowerCase()));
  const trigger = [...c.querySelectorAll('button[aria-haspopup="listbox"], [role="combobox"]:not(input), [aria-haspopup="listbox"]:not(input)')].some(vis);
  if (trigger && !typable) return 'dropdown';
  return typable ? 'search' : '';
}
"""

# The containers of the fields on the page: Workday's formField-* wrappers; newer pages' data-fkit-id wrappers; and
# any other dropdown question (a "Select One" list button outside those, not in the header/footer/a pop-up), whose
# nearest group gets a data-applyme-q mark (its button's id) so it can be found again. Returns [element, attr, id].
MARK_JS = r"""
() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const FF = '[data-automation-id^="formField-"]';
  const out = [...document.querySelectorAll(FF)].map(c => [c, 'data-automation-id', c.getAttribute('data-automation-id')]);
  for (const c of document.querySelectorAll('[data-fkit-id]')) {
    if (c.closest(FF) || c.querySelector(FF) || c.querySelector('[data-fkit-id]')) continue;
    if (!c.querySelector('input:not([type=hidden]), textarea, button[aria-haspopup="listbox"]')) continue;
    out.push([c, 'data-fkit-id', c.getAttribute('data-fkit-id')]);
  }
  let i = 0;
  for (const b of document.querySelectorAll('button[aria-haspopup="listbox"]')) {
    if (!vis(b) || b.closest(FF) || b.closest('[data-fkit-id]') || b.closest('header, footer, nav, [role="dialog"]')) continue;
    const g = b.closest('fieldset, [role="group"]') || b.parentElement.parentElement || b.parentElement;
    if (g.closest(FF) || out.some(([c]) => c === g)) continue;
    const key = 'q-' + (b.id || ++i);
    g.setAttribute('data-applyme-q', key);
    out.push([g, 'data-applyme-q', key]);
  }
  return out;
}
"""

# A checkbox's / radio's own text: label[for], a wrapping label, aria-labelledby, aria-label, value, the row's text.
LABEL_OF_JS = r"""
(r) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const f = r.id && document.querySelector(`label[for="${CSS.escape(r.id)}"]`);
  if (f && clean(f.innerText || f.textContent)) return clean(f.innerText || f.textContent);
  const w = r.closest('label');
  if (w && clean(w.innerText)) return clean(w.innerText);
  const ids = (r.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(i => document.getElementById(i)).filter(Boolean);
  const byAria = clean(ids.map(e => e.innerText || e.textContent).join(' '));
  if (byAria) return byAria;
  if (clean(r.getAttribute('aria-label'))) return clean(r.getAttribute('aria-label'));
  if (r.value && r.value !== 'on') return clean(r.value);
  const row = r.parentElement;
  return row ? clean(row.innerText).slice(0, 120) : '';
}
"""

READ_JS = r"""
() => {
  const hasValue = """ + HAS_VALUE_JS + r""";
  const widgetOf = """ + WIDGET_JS + r""";
  const out = [], seen = {};
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  // Which resume section a field belongs to. Some sites wrap entries in numbered containers ("education-1");
  // others (GM) don't, so the field's own id and the section heading above it are used too.
  const AID_SECTION = {school: 'education', degree: 'education', fieldOfStudy: 'education', firstYearAttended: 'education',
    lastYearAttended: 'education', gradeAverage: 'education', jobTitle: 'workExperience', companyName: 'workExperience',
    roleDescription: 'workExperience', currentlyWorkHere: 'workExperience', startDate: 'workExperience', endDate: 'workExperience'};
  const sectionOf = e => {
    const c = e.closest('[data-automation-id^="workExperience-"], [data-automation-id^="education-"], [data-automation-id^="language-"], [data-automation-id^="websites-"], [data-automation-id^="certification-"]');
    if (c) return c.getAttribute('data-automation-id').replace(/-\d+$/, '');
    const own = AID_SECTION[(e.getAttribute('data-automation-id') || '').replace(/^formField-/, '')];
    if (own) return own;
    let p = e.parentElement;
    for (let i = 0; p && p !== document.body && i < 6; i++, p = p.parentElement) {
      const h = p.getAttribute('aria-label') || (p.querySelector(':scope > h2, :scope > h3, :scope > h4, :scope > legend') || {}).innerText || '';
      if (/^\s*work experience\b/i.test(h)) return 'workExperience';
      if (/^\s*education\b/i.test(h)) return 'education';
    }
    return '';
  };
  const labelOf = """ + LABEL_OF_JS + r""";
  const cbsOf = c => { const i = c.querySelectorAll('input[type=checkbox]');   // real boxes, else custom role=checkbox
                       return i.length ? [...i] : [...c.querySelectorAll('[role=checkbox]')]; };
  const questionText = c => {   // the question's own text: its label/legend, a label pointing at its control, or
    const lab = c.querySelector('label, legend');                       // aria-labelledby, else the wrapper's text
    if (lab && clean(lab.innerText || lab.textContent)) return clean(lab.innerText || lab.textContent);
    const ctl = c.querySelector('button[aria-haspopup], input:not([type=hidden]), textarea');
    const byFor = ctl && ctl.id && document.querySelector(`label[for="${CSS.escape(ctl.id)}"]`);
    if (byFor) return clean(byFor.innerText);
    const ids = ctl && (ctl.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    const byAria = (ids || []).map(id => document.getElementById(id)).filter(Boolean).map(e => clean(e.innerText))
                              .filter(x => x && !/^select one$/i.test(x)).join(' ');
    if (byAria) return byAria;
    let txt = clean(c.innerText);
    for (const b of c.querySelectorAll('button, [role=listbox], [role=option]')) txt = txt.replace(clean(b.innerText), ' ');
    return clean(txt).slice(0, 300) || clean(c.getAttribute('aria-label') || '');
  };
  const containers = (""" + MARK_JS + r""")();
  for (const [c, attr, aid] of containers) {
    if (!vis(c)) continue;
    seen[aid] = (seen[aid] || 0) + 1;                       // counted exactly like the Python locator does
    if (c.querySelector('input[type=password]')) continue;  // password fields are never read
    let label = questionText(c);
    const required = /\*\s*$/.test(label) || !!c.querySelector('[aria-required="true"], [required]');
    label = clean(label.replace(/\*+\s*$/, ''));
    const q = {key: aid + '#' + seen[aid], aid, attr, nth: seen[aid], label, required, section: sectionOf(c),
               options: [], kind: 'text', description: ''};
    if (c.querySelector('[data-automation-id^="dateSection"]')) q.kind = 'date';
    else if (widgetOf(c) === 'dropdown') q.kind = 'select';  // click to open a list, click an option: never typed in
    else if (c.querySelector('[data-uxi-widget-type="selectinput"], [data-automation-id="multiselectInputContainer"], [data-automation-id="searchBox"]')) q.kind = 'combo';
    else if (c.querySelector('button[aria-haspopup="listbox"]')) q.kind = 'select';
    else if (c.querySelector('input[type=radio]')) { q.kind = 'radio'; q.options = [...c.querySelectorAll('input[type=radio]')].map(labelOf); }
    else if (cbsOf(c).length > 1) { q.kind = 'multi'; q.options = cbsOf(c).map(labelOf); }
    else if (c.querySelector('input[type=checkbox]')) {
      q.kind = 'checkbox';
      const l = labelOf(c.querySelector('input[type=checkbox]'));
      q.box_label = l;                                   // the sentence right next to the box
      q.description = clean(l + ' ' + clean(c.innerText)).slice(0, 400);
      if (!q.label) q.label = l;
    }
    else if (c.querySelector('textarea')) q.kind = 'textarea';
    else if (c.querySelector('input[type=file]')) q.kind = 'file';
    else if (!c.querySelector('input')) continue;
    q.has_value = hasValue(c);
    q.invalid = !!c.querySelector('[aria-invalid="true"], [data-automation-id="errorMessage"]');
    out.push(q);
  }
  return out;
}
"""

ADD_BUTTONS_JS = r"""
() => [...document.querySelectorAll('button')].filter(b => /^add( another)?$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().width > 0)
  .map((b, i) => { b.setAttribute('data-applyme-add', String(i));
    const g = b.closest('[role="group"], section, fieldset, [data-automation-id$="Section"]');
    const h = g && (g.getAttribute('aria-label') || (g.querySelector('h2, h3, h4, legend') || {}).innerText || '');
    return {i, section: (h || '').replace(/\s+/g, ' ').trim()}; })
"""


def step_title(page):
    for sel in (AID("progressBarActiveStep"), f'{AID("pageHeader")}, h2'):
        loc = page.locator(sel).first
        try:
            if loc.count():
                return " ".join(loc.inner_text(timeout=2000).split())
        except Exception:
            pass
    return ""


def box(page, q):
    """The field's container, found fresh every time from its stable identity (Workday's formField id, a newer
    page's data-fkit-id, or the mark ApplyMe puts on other dropdown questions, renewed each time)."""
    attr = q.get("attr") or "data-automation-id"
    if attr == "data-applyme-q":
        try:
            page.evaluate("() => { (" + MARK_JS + ")(); }")
        except Exception:
            pass
    return page.locator(f'[{attr}="{q["aid"]}"]').filter(visible=True).nth(q["nth"] - 1)


def has_value(page, q):
    try:
        return bool(box(page, q).evaluate(HAS_VALUE_JS, timeout=3000))
    except Exception:
        return False


def body_text(page):
    try:
        return page.locator("body").inner_text(timeout=3000)
    except Exception:
        return ""


def _act(mem, q, action):
    """Loop guard: count every action per field; the same action a 3rd time stops all work on that field."""
    k = (q["key"], action)
    mem["actions"][k] = mem["actions"].get(k, 0) + 1
    if mem["actions"][k] > MAX_SAME_ACTION:
        raise LoopGuard(f"the same step ('{action}') kept repeating")


# ------------------------------------------------------------------ list widgets
def _options(page):
    return [t.strip() for t in page.locator(OPTION).all_inner_texts()]


def _wait_options(page, timeout=4000):
    try:
        page.wait_for_selector(OPTION, timeout=timeout)
        page.wait_for_timeout(300)
    except Exception:
        pass
    return _options(page)


TRIGGER = 'button[aria-haspopup="listbox"], [role="combobox"]:not(input), [aria-haspopup="listbox"]:not(input)'


def widget_type(page, q):
    """'dropdown' (click to open a list, click an option: never typed in), 'search' (a box to type a search into)
    or ''. Checked on the page right before acting."""
    try:
        return box(page, q).evaluate(WIDGET_JS, timeout=STEP_TIMEOUT_MS)
    except Exception:
        return ""


def _trigger(page, q):
    return box(page, q).locator(TRIGGER).filter(visible=True).first


CONTROL_JS = r"""e => ({tag: e.tagName.toLowerCase(), aid: e.getAttribute('data-automation-id'), role: e.getAttribute('role'),
                         type: e.getAttribute('type'), haspopup: e.getAttribute('aria-haspopup'),
                         layer: !!(e.parentElement && e.parentElement.querySelector(':scope > [data-automation-id="click_filter"]'))})"""
OPEN_WAIT_MS = 3000  # after each way of opening: wait up to ~3 s for THIS field's list to appear and finish loading
LIST_SEL = ('[role="listbox"], [role="menu"], [data-automation-id="activeListContainer"], '
            '[data-automation-id="popUpDialog"]')

# Options of the list that belongs to THIS dropdown, and nothing else. The list is found by (1) the button's own
# aria-controls / aria-owns link, (2) a listbox inside this field, or (3) a popup list that appeared after the click
# (lists that were already on the page are marked before each click and skipped). Selected-answer chips/pills and
# other fields' values are never read as options; they are only counted. The chosen list and its options get a
# temporary data-applyme-list / data-applyme-opt mark so the click lands on exactly that option.
FIELD_OPTIONS_JS = r"""
(trig, markBefore) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const LISTS = '""" + LIST_SEL.replace("'", "\\'") + r"""';
  if (markBefore) { for (const e of document.querySelectorAll(LISTS)) e.__applymeBefore = true; return null; }
  const field = trig.closest('[data-automation-id^="formField-"]') || trig.parentElement;
  const OPT = '[role="option"], [data-automation-id="promptOption"], [role="menuitem"]';
  const otherField = e => { const f = e.closest('[data-automation-id^="formField-"]'); return !!f && f !== field; };
  const chip = o => !!o.closest('[data-automation-id="selectedItem"], [data-automation-id="selectedItemList"], ' +
                                '[data-automation-id*="pill" i], [data-automation-id*="Pill"]') || otherField(o);
  const chips = [...document.querySelectorAll(OPT)].filter(o => vis(o) && chip(o)).length;
  let list = null, from = '';
  const ids = ((trig.getAttribute('aria-controls') || '') + ' ' + (trig.getAttribute('aria-owns') || '')).split(/\s+/).filter(Boolean);
  for (const id of ids) { const e = document.getElementById(id); if (e && vis(e)) { list = e; from = 'listbox via aria-controls'; break; } }
  if (!list) { const e = [...field.querySelectorAll(LISTS)].find(vis); if (e) { list = e; from = 'listbox in the field'; } }
  if (!list) {
    const pops = [...document.querySelectorAll(LISTS)].filter(e => vis(e) && !e.__applymeBefore && !e.closest('header') && !otherField(e));
    if (pops.length) { list = pops[pops.length - 1]; from = 'popup container'; }
  }
  for (const e of document.querySelectorAll('[data-applyme-opt]')) e.removeAttribute('data-applyme-opt');
  for (const e of document.querySelectorAll('[data-applyme-list]')) e.removeAttribute('data-applyme-list');
  if (!list) return {from: '', texts: [], chips, loading: false};
  list.setAttribute('data-applyme-list', '1');
  const opts = [...list.querySelectorAll(OPT)].filter(o => vis(o) && !chip(o));
  opts.forEach((o, i) => o.setAttribute('data-applyme-opt', String(i)));
  const texts = opts.map(o => clean(o.innerText) || clean(o.textContent) || clean(o.getAttribute('aria-label')));
  const real = texts.filter(x => x && !/^select one$/i.test(x));   // rows whose text hasn't arrived yet don't count
  const empties = texts.filter(x => !x).length;
  const loading = !real.length || texts.some(x => /^loading\b/i.test(x)) ||
                  !!list.querySelector('[data-automation-id="loadingSpinner"], [aria-busy="true"]') || list.getAttribute('aria-busy') === 'true';
  return {from, texts, chips, loading, empties};
}
"""


def _read_field_options(trig, mark_before=False):
    """{'from': where the options came from, 'texts': option labels, 'chips': chips ignored, 'loading': bool}."""
    try:
        return trig.evaluate(FIELD_OPTIONS_JS, mark_before, timeout=STEP_TIMEOUT_MS) or \
            {"from": "", "texts": [], "chips": 0, "loading": False}
    except Exception:
        return {"from": "", "texts": [], "chips": 0, "loading": False}


def _wait_field_list(page, trig, ms=None):
    """Wait up to ~3 s for this field's own list to appear with its options loaded (not empty, no 'Loading')."""
    end = time.time() + (ms or OPEN_WAIT_MS) / 1000
    r = _read_field_options(trig)
    while (not r["texts"] or r["loading"] or r.get("empties")) and time.time() < end:
        page.wait_for_timeout(250)  # GM's EEO lists draw the option rows first and their text a moment later
        r = _read_field_options(trig)
    if r["loading"]:
        r = dict(r, texts=[])
    return r


def _open_dropdown(page, q, mem):
    """Open a CLICK dropdown and make sure ITS list really opened. Ways, in order, stopping at the first that shows
    this field's own options: (a) the click layer right next to the control (inside this field: never the page
    header), (b) a normal click, (c) a real mouse click at the centre of the control, (d) focus it and press Space,
    then ArrowDown (guard-checked: only on a dropdown button, never Enter), (e) a forced click. After each way it
    waits up to ~3 s for the list. 10 s limit per step. Each way, the control's automation-id/tag/role and where the
    options came from (names only) go to the debug file. Returns the option labels."""
    _act(mem, q, "open")
    trig, field = _trigger(page, q), box(page, q)
    layer = field.locator(AID("click_filter")).filter(visible=True)  # inside this field only
    try:
        control = trig.evaluate(CONTROL_JS, timeout=STEP_TIMEOUT_MS)
    except Exception:
        control = None

    def bbox_click():
        bb = trig.bounding_box(timeout=STEP_TIMEOUT_MS)
        if not bb:
            raise RuntimeError("the control has no box on screen")
        page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)

    def key(k):
        trig.focus(timeout=STEP_TIMEOUT_MS)
        guard.press_dropdown_key(trig, k)
    ways = []
    if layer.count():
        ways.append(("click-layer", lambda: layer.first.click(timeout=STEP_TIMEOUT_MS)))
    ways += [("click", lambda: trig.click(timeout=STEP_TIMEOUT_MS)), ("mouse-centre", bbox_click),
             ("space", lambda: key("Space")), ("arrow-down", lambda: key("ArrowDown")),
             ("forced-click", lambda: trig.click(force=True, timeout=STEP_TIMEOUT_MS))]
    r, worked, log = {"from": "", "texts": [], "chips": 0}, None, []
    for name, do in ways:
        try:
            _read_field_options(trig, mark_before=True)  # lists already on the page are not this field's list
            do()
            r = _wait_field_list(page, trig)
            result = f"opened ({r['from']})" if r["texts"] else "no list"
        except GuardError as e:
            result = f"refused by guard ({e})"
        except Exception as e:
            result = f"failed ({type(e).__name__})"
        log.append({"way": name, "result": result})
        if r["texts"]:
            worked = name
            break
    mem["last_list"] = {"options_from": r["from"] or None, "chips_ignored": r["chips"] > 0,
                        "chips_ignored_count": r["chips"]}
    dbg = mem.get("debug")
    if dbg:  # names only: never values
        with open(dbg, "a", encoding="utf-8") as f:
            f.write(json.dumps({"open_dropdown": _log_name(q), "field": str(q["aid"])[:60], "control": control,
                                "tries": log, "worked": worked, **mem["last_list"]}) + "\n")
    return r["texts"]


def _click_field_option(page, q, pick, mem):
    """Click the chosen option inside THIS field's own list (never a chip or another field's value)."""
    trig = _trigger(page, q)
    texts = _read_field_options(trig)["texts"]
    if pick not in texts:
        raise RuntimeError("the chosen option is no longer in the list")
    _act(mem, q, f"pick {engine.norm(pick)[:30]}")
    safe_click(page.locator(f'[data-applyme-opt="{texts.index(pick)}"]').first, "option", pick)


def _open_list(page, q, mem):
    if q["kind"] == "select":  # a click dropdown: try each way until the list really opens
        return _open_dropdown(page, q, mem)
    _act(mem, q, "open")
    box(page, q).locator("input").first.click(timeout=STEP_TIMEOUT_MS)
    return _wait_options(page)


def read_select_options(page, q, mem):
    """Options of a button-style list (opened once, closed with Escape; nothing is picked)."""
    try:
        opts = _open_list(page, q, mem)
    except LoopGuard:
        raise
    except Exception:
        opts = []
    page.keyboard.press("Escape")
    return [o for o in opts if o and not re.match(r"^select one$", o, re.I)]


def _choose(value, texts, q=None):
    """Strict lists (country, phone code, state, degree, school, citizenship, demographics...): exact or clearly
    matching only; the United States answer only ever takes the United States option. Low-risk lists
    ("how did you hear"): the closest reasonable option. Returns (option or None, exact)."""
    if q is not None and engine.is_source_q(q):
        o = engine.source_pick(texts)
        return o, False
    if engine.is_school_q(q):  # key words must match exactly; never a different campus
        o = engine.school_pick(value, texts)
        return o, bool(o) and engine.norm(o) == engine.norm(value)
    if engine.is_us(value):
        o = engine.us_option(texts, [value, engine.search_text(value)])
        return (o, True) if o else (None, False)
    return engine.pick_option(value, texts)


def _click_option(page, texts, pick, mem, q):
    _act(mem, q, f"pick {engine.norm(pick)[:30]}")
    safe_click(page.locator(OPTION).nth(texts.index(pick)), "option", pick)


def _close_list(page):
    if page.locator(OPTION).count():
        page.keyboard.press("Escape")


SCHOOL_MAX_SCROLLS = 8      # per search: scroll the results at most 8 times...
SCHOOL_MAX_SEEN = 300       # ...or until about 300 options were looked at. Never the whole list.
SCHOOL_NOT_FOUND = "school not found in list"
FIELD_NOT_FOUND = "field of study not found in list"
DEGREE_NOT_FOUND = "no option clearly matches your degree"
DROPDOWN_NO_MATCH = "no option in the list clearly matches"
LIST_NOT_OPEN = "the list didn't open"
YESNO_NO_MATCH = "no clear Yes/No option"
SCHOOL_NOT_CLEARED = "the search box could not be emptied"
SCHOOL_BAD_TEXT = "the search box didn't hold exactly the typed search"
CHECKBOX_NOT_VERIFIED = "a box didn't stay checked"
CHECKBOX_NOT_FOUND = "a chosen box wasn't found on the page"
SCHOOL_FINAL = (SCHOOL_NOT_FOUND, FIELD_NOT_FOUND, DEGREE_NOT_FOUND, DROPDOWN_NO_MATCH, LIST_NOT_OPEN, YESNO_NO_MATCH,
                SCHOOL_NOT_CLEARED,
                SCHOOL_BAD_TEXT, CHECKBOX_NOT_VERIFIED, CHECKBOX_NOT_FOUND)  # fully tried already: never again

SCROLL_LIST_JS = r"""
(lb) => {  // bring the last loaded option into view: lists that load more when scrolled then load the next batch
  const opts = lb.querySelectorAll('[role="option"], [data-automation-id="promptOption"]');
  if (opts.length) opts[opts.length - 1].scrollIntoView({block: 'end'});
  else lb.scrollTop += lb.clientHeight;
}
"""


SCHOOL_REFRESH_MS = 1500   # how long to wait for the school list to refresh after a search


def _wait_refresh(page, before, ms=None):
    """Wait until the visible options change (the list refreshed after typing/scrolling), at most ms."""
    end = time.time() + (ms or SCHOOL_REFRESH_MS) / 1000
    while time.time() < end:
        page.wait_for_timeout(250)
        now = _options(page)
        if now != before:
            page.wait_for_timeout(300)  # let it finish drawing
            return _options(page)
    return _options(page)


def _clear_box(inp):
    """Empty the search box completely (select all + delete), then check it IS empty. 2 tries. True = empty."""
    for _ in range(2):
        try:
            inp.click(timeout=3000)
        except PWTimeout:
            inp.focus(timeout=STEP_TIMEOUT_MS)
        inp.press("Control+a", timeout=STEP_TIMEOUT_MS)
        inp.press("Delete", timeout=STEP_TIMEOUT_MS)
        if inp.input_value(timeout=STEP_TIMEOUT_MS) == "":  # read only to check, never printed
            return True
        inp.fill("", timeout=STEP_TIMEOUT_MS)
        if inp.input_value(timeout=STEP_TIMEOUT_MS) == "":
            return True
    return False


def _patient_search(page, q, mem, terms, pick_fn, not_found):
    """A Workday search box that only shows results after Enter (School or University, Field of Study...), one
    complete search at a time. Each search: clear the box and check it's empty, type the whole text, check the box
    holds exactly that, press Enter (guard-checked: only in this dropdown's search box), wait for the list, look
    through it (scrolling at most 8 times / ~300 options). pick_fn(options) chooses; the first search with a choice
    wins and that option is clicked. Returns (problem or None, picked option)."""
    inp = box(page, q).locator("input").first
    _act(mem, q, "patient search")  # the whole search counts once
    pick = None
    for term in terms:
        if not _clear_box(inp):
            _close_list(page)
            return SCHOOL_NOT_CLEARED, None
        before = _options(page)
        inp.press_sequentially(term, delay=40, timeout=STEP_TIMEOUT_MS)
        if inp.input_value(timeout=STEP_TIMEOUT_MS) != term:  # something else got mixed in
            _clear_box(inp)
            _close_list(page)
            return SCHOOL_BAD_TEXT, None
        guard.search_enter(page, inp)  # Workday's prompt only searches on Enter
        texts = _wait_refresh(page, before)
        pick = pick_fn(texts) or (_scroll_for(page, pick_fn) if texts else None)
        if pick:
            break
    if not pick:
        _clear_box(inp)
        _close_list(page)
        return not_found, None
    _click_option(page, _options(page), pick, mem, q)
    page.wait_for_timeout(500)
    _close_list(page)
    return None, pick


def _school_search(page, q, a, mem):
    """School or University: University of Michigan Riverton, Riverton, Michigan, UM Riverton; only an option that
    clearly means the same school AND campus."""
    v = a["value"]
    problem, pick = _patient_search(page, q, mem, engine.school_searches(v),
                                    lambda opts: engine.school_pick(v, opts), SCHOOL_NOT_FOUND)
    if pick and engine.norm(pick) != engine.norm(v):
        a.update(value=pick, guess=True, note=f"school matched on its key words: {pick}")
    return problem


def _field_of_study_search(page, q, a, mem):
    """Field of Study / Major: the searches and accepted names from profile.yaml education (Computer Science first,
    then clearly close fields, in your preference order). Never an unrelated field."""
    searches, accept = engine.field_of_study_lists(mem.get("p"))
    problem, pick = _patient_search(page, q, mem, searches, lambda opts: engine.field_of_study_pick(opts, accept),
                                    FIELD_NOT_FOUND)
    if pick:
        a.update(value=pick, guess=True, note=f"close match for your major: {pick}")
    return problem


def _degree(page, q, a, mem):
    """Degree as a SEARCH box: the same patient search as School / Field of Study. (A click dropdown is handled by
    _fill_dropdown.) The first option, in profile.yaml education.degree_accept order, that clearly is your degree."""
    p = mem.get("p")
    accept, majors = engine.degree_lists(p), engine.field_of_study_lists(p)[1]
    problem, pick = _patient_search(page, q, mem, ["Bachelor of Science", "Bachelor"],
                                    lambda opts: engine.degree_pick(opts, accept, majors), DEGREE_NOT_FOUND)
    if pick:
        exact = engine.norm(pick) == engine.norm(accept[0])
        a.update(value=pick, guess=not exact, note="" if exact else f"closest listed name for your degree: {pick}")
    return problem


# Dropdowns whose OPTION LABELS may go to the debug file (Workday's own lists, nothing about you). Never for name,
# address, email, phone number, dates or free-text answers.
LOG_OPTIONS_RE = re.compile(r"\b(degree|field of study|major|state|province|country|territory|phone device type|"
                            r"phone type|device type|how did you hear|referral source|source)\b")
NO_LOG_RE = re.compile(r"\b(name|address|street|city|zip|postal|e ?mail|date|signature|number)\b")


def _may_log_options(q, texts=None):
    """Option labels may be logged for Workday's own non-personal lists, or when every label is just Yes / No /
    Select One."""
    if texts and all(engine.norm(x) in ("yes", "no", "select one") for x in texts):
        return True
    L = engine.norm(q.get("label", ""))
    return bool(LOG_OPTIONS_RE.search(L)) and not NO_LOG_RE.search(L)


def _log_name(q):
    """How a field is named in the debug file: its short label for known lists (Degree, State...), otherwise only a
    short field id (never the question text)."""
    return q.get("label") if _may_log_options(q) else str(q["aid"])[:40]


def _dropdown_choice(q, v, texts, mem):
    """Which option to click in a click dropdown, by question:
    (option or None, exact, note for the double-check box, which accepted entry / rule matched)."""
    p = mem.get("p")
    if engine.is_degree_q(q):
        accept = engine.degree_lists(p)
        o, entry = engine.degree_match(texts, accept, engine.field_of_study_lists(p)[1])
        return (o, bool(o) and engine.norm(o) == engine.norm(accept[0]), f"closest listed name for your degree: {o}",
                f"degree_accept: {entry}" if entry else None)
    if engine.is_field_of_study_q(q):
        o, entry = engine.field_of_study_match(texts, engine.field_of_study_lists(p)[1])
        return o, False, "close match for your major", f"field_of_study_accept: {entry}" if entry else None
    if engine.is_school_q(q):
        o = engine.school_pick(v, texts)
        return (o, bool(o) and engine.norm(o) == engine.norm(v), f"school matched on its key words: {o}",
                "same school and campus key words" if o else None)
    fa = engine.strict_entry(q, p or {})
    if fa and fa.get("match") in engine.EEO_MATCHES:  # gender / veteran: only the ONE option that clearly means it
        o = engine.eeo_pick(fa, texts)
        return o, False, f"EEO answer from your profile ({fa.get('topic')}): check it", \
            (f"form_answers {fa.get('match')}" if o else None)
    want = engine.norm(str(v or "")).split(" ")[:1]
    if want in (["yes"], ["no"]) and engine.is_yes_no(texts):  # high-risk Yes/No: only an option that clearly IS it
        clear = [o for o in texts if engine.norm(o).split(" ")[:1] == want]
        o = clear[0] if len(clear) == 1 else None
        return o, False, "Yes/No answer from your profile: check it", ("clear Yes/No" if o else None)
    o, exact = _choose(v, texts, q)
    rule = None if not o else "low-risk order (Job Board/Online, Company Website, LinkedIn, Other)" \
        if engine.is_source_q(q) else "United States option" if engine.is_us(v) else \
        "exact match" if exact else "clear match"
    return o, exact, ("closest reasonable option (low-risk question): check it" if engine.is_source_q(q)
                      else f"closest clear match: {o}"), rule


def _fill_dropdown(page, q, a, mem):
    """A CLICK dropdown (Degree, Phone Device Type, State, Country...): click it to open the list, read the options,
    click the best one (same clear-match rules as everywhere), then check the field shows it. Never types and never
    presses Enter. Every step has the 10 s limit. The outcome goes to the debug file (counts and yes/no; option
    labels only for non-personal lists). Returns a problem string or None."""
    log = {"dropdown_outcome": _log_name(q), "field": str(q["aid"])[:60], "options_shown": 0, "matched": False,
           "matched_entry": None, "option_clicked": False, "field_shows_choice": False, "problem": None}
    try:
        problem = _fill_dropdown_steps(page, q, a, mem, log)
    except Exception as e:
        log["problem"] = f"error ({type(e).__name__})"
        raise
    else:
        log["problem"] = problem
        return problem
    finally:
        dbg = mem.get("debug")
        if dbg:
            with open(dbg, "a", encoding="utf-8") as f:
                f.write(json.dumps(log) + "\n")


def _fill_dropdown_steps(page, q, a, mem, log):
    texts = [t for t in _open_dropdown(page, q, mem) if t and not re.match(r"^select one$", t, re.I)]
    log.update(mem.get("last_list") or {})  # which container the options came from, chips ignored (count only)
    log["options_shown"] = len(texts)
    if _may_log_options(q, texts):
        log["options"] = texts[:80]
    if not texts:
        _close_list(page)
        return LIST_NOT_OPEN
    pick, exact, note, entry = _dropdown_choice(q, a["value"], texts, mem)
    if not pick:
        trig = _trigger(page, q)
        pick_fn = lambda opts: _dropdown_choice(q, a["value"], opts, mem)[0]  # noqa: E731
        pick = _scroll_for(page, pick_fn, reader=lambda: _read_field_options(trig)["texts"],
                           lb=page.locator('[data-applyme-list="1"]').first)
        if pick:
            exact, note, entry = _dropdown_choice(q, a["value"], [pick], mem)[1:]
            log["found_after_scrolling"] = True
    log.update(matched=bool(pick), matched_entry=entry)
    if not pick:
        _close_list(page)
        yes_no = engine.norm(str(a["value"] or "")) in ("yes", "no") and engine.is_yes_no(texts)
        return YESNO_NO_MATCH if yes_no else DROPDOWN_NO_MATCH
    _click_field_option(page, q, pick, mem)  # inside this field's own list only
    log["option_clicked"] = True
    page.wait_for_timeout(500)
    _close_list(page)
    try:  # the field must now show the chosen option (read only to compare, never printed or logged)
        shown = engine.norm(_trigger(page, q).inner_text(timeout=STEP_TIMEOUT_MS))
    except Exception:
        shown = ""
    log["field_shows_choice"] = engine.norm(pick) in shown
    if not log["field_shows_choice"]:
        return "the field didn't show the chosen option"
    if not exact:
        a.update(value=pick, guess=True, note=note)
    else:
        a["value"] = pick
    return None


def _scroll_for(page, pick_fn, reader=None, lb=None):
    """Scroll the open list a little at a time: at most SCHOOL_MAX_SCROLLS steps or ~SCHOOL_MAX_SEEN options.
    reader/lb: read and scroll only a given field's own list (click dropdowns)."""
    read = reader or (lambda: _options(page))
    lb = lb if lb is not None else page.locator('[role="listbox"]').filter(visible=True).last
    if not lb.count():
        return None
    seen = set(read())
    for _ in range(SCHOOL_MAX_SCROLLS):
        if len(seen) >= SCHOOL_MAX_SEEN:
            break
        before = read()
        lb.evaluate(SCROLL_LIST_JS, timeout=STEP_TIMEOUT_MS)
        end = time.time() + min(1000, SCHOOL_REFRESH_MS) / 1000
        now = read()
        while now == before and time.time() < end:
            page.wait_for_timeout(250)
            now = read()
        if not set(now) - seen:  # nothing new: the end of the list
            break
        seen.update(now)
        pick = pick_fn(now)
        if pick:
            return pick
    return None


def _fill_list(page, q, a, mem):
    """Button lists and search lists. Each level of a nested list is opened once and gets one pick."""
    v = a["value"]
    if widget_type(page, q) == "dropdown":  # a click list: open, click an option, check it shows. Never typed in.
        return _fill_dropdown(page, q, a, mem)
    if q["kind"] == "combo" and engine.is_school_q(q):
        return _school_search(page, q, a, mem)
    if q["kind"] == "combo" and engine.is_field_of_study_q(q):
        return _field_of_study_search(page, q, a, mem)
    if engine.is_degree_q(q):
        return _degree(page, q, a, mem)
    texts = _open_list(page, q, mem)
    if q["kind"] == "combo" and not texts and not engine.is_source_q(q):
        _close_list(page)
        _act(mem, q, "type search")
        typed = engine.search_text(v)
        inp = box(page, q).locator("input").first
        inp.press_sequentially(typed[:40], delay=40)
        guard.search_enter(page, inp)  # runs the prompt's search (Field of Study, Skills...); guard-checked
        page.wait_for_timeout(1500)
        texts = _options(page)
    path = []
    for _level in range(3):
        if not texts:
            break
        pick, exact = _choose(v, texts, q)
        if pick is None:
            _close_list(page)
            return (f"nothing in the list after '{' > '.join(path)}' is a reasonable choice" if path
                    else "no option clearly matches")
        _click_option(page, texts, pick, mem, q)
        path.append(pick)
        if not exact:
            a["guess"] = True
        page.wait_for_timeout(800)
        if q["kind"] != "combo" or has_value(page, q):
            break
        new = _options(page)
        if not new or new == texts:  # list closed, or same list still open (multi-select): done, never re-click
            break
        texts = new  # a nested level opened (e.g. "Job Board" -> "Indeed", "LinkedIn"...)
    _close_list(page)
    if engine.is_source_q(q):
        a["value"], a["guess"] = " > ".join(path), True
        a["note"] = "closest reasonable option (low-risk question): check it"
    elif a.get("guess"):
        a["value"] = " > ".join(path)
        a["note"] = f"closest clear match: {a['value']}"
    return None


def parse_date(value):
    """'September 2024' / '09/2024' / '9/2024' / '2028' -> (month or None, year). Format conversion only."""
    s = str(value or "").strip()
    m = re.fullmatch(r"(\d{1,2})\s*/\s*(\d{4})", s)
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(1)), int(m.group(2))
    return resume_entries.month_year(s)


def _type_segment(c, part, text):
    """Type into one date box (month or year). Workday puts a 'display' layer over the real input, so a plain
    click on the input is blocked (that's what hung the run): click the layer, else the input, else focus it
    directly. Every step has a time limit."""
    inp = c.locator(AID(f"dateSection{part}-input")).first
    disp = c.locator(AID(f"dateSection{part}-display")).first
    for how in ("display", "input", "focus"):
        try:
            if how == "input":
                inp.click(timeout=3000)
            elif how == "display":
                if not disp.count():
                    continue
                disp.click(timeout=3000)
            else:
                inp.focus(timeout=STEP_TIMEOUT_MS)
            break
        except PWTimeout:
            continue
    inp.press_sequentially(text, delay=40, timeout=STEP_TIMEOUT_MS)


def _type_date(page, q, value, mem):
    """Year-only box: the year. Month + year boxes: both (a missing month is left for Ali). Month + day + year
    (e.g. the CC-305 date, value MM/DD/YYYY): all three. Digits only, no Enter, 10 s limit per step."""
    full = re.fullmatch(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*", str(value or ""))
    day = int(full.group(2)) if full else None
    my = (int(full.group(1)), int(full.group(3))) if full else parse_date(value)
    if not my:
        return "could not read the date"
    month, year = my
    c = box(page, q)
    has_m, has_y = c.locator(AID("dateSectionMonth-input")).count(), c.locator(AID("dateSectionYear-input")).count()
    has_d = c.locator(AID("dateSectionDay-input")).count()
    if not has_y:
        return "date field not found"
    if has_m and not month:
        return "this box needs a month too"
    if has_d and not day:
        return "this box needs a day too"
    _act(mem, q, "type date")
    if has_m:
        _type_segment(c, "Month", f"{month:02d}")
    if has_d:
        _type_segment(c, "Day", f"{day:02d}")
    _type_segment(c, "Year", str(year))
    try:
        c.locator(AID("dateSectionYear-input")).first.evaluate("e => e.blur()")
    except Exception:
        pass
    return None


def fill(page, q, a, mem):
    """One attempt at one field. Returns a problem string or None. Never prints values."""
    v = a["value"]
    c = box(page, q)
    k = q["kind"]
    try:
        if k in ("text", "textarea"):
            _act(mem, q, "type")
            el = c.locator("textarea" if k == "textarea" else "input:not([type=hidden])").first
            el.fill(str(v))
            el.evaluate("e => e.blur()")  # Workday checks / reformats on blur (postal code, phone)
        elif k == "date":
            return _type_date(page, q, v, mem)
        elif k in ("select", "combo"):
            return _fill_list(page, q, a, mem)
        elif k == "radio":
            for i in range(c.locator("input[type=radio]").count()):
                r = c.locator("input[type=radio]").nth(i)
                if engine.norm(_label(r)) == engine.norm(v):
                    _act(mem, q, "check")
                    r.check(force=True)
                    break
            else:
                return "option not found"
        elif k == "checkbox":
            return _fill_single_checkbox(page, q, a, mem)
        elif k == "multi":
            return _fill_checkboxes(page, q, a, mem)
    except (GuardError, LoopGuard):
        raise
    except PWTimeout:
        _close_list(page)
        raise FieldTimeout(f"timed out after {STEP_TIMEOUT_MS // 1000} s") from None
    except Exception as e:
        _close_list(page)
        return f"could not fill ({type(e).__name__})"
    return None


def _same(a, b):
    """Exact label text, spaces tidied ("C" and "C#" stay different, unlike norm())."""
    return " ".join(str(a).split()).strip(" *") == " ".join(str(b).split()).strip(" *")


CB_ATTEMPT_MS = 2000   # one way of ticking a box gives up after 2 s (inside the 10 s step limit)
CB_RECHECK_MS = 1000   # a ticked box is looked at again 1 s later (some pages untick it)
CB_TRIES = 2           # tries per box; each try runs the ways in order and stops at the first that verifies
CB_WAYS = ("label", "input", "square", "space")
CB_STATE_JS = "e => e.checked === true || e.getAttribute('aria-checked') === 'true'"
CB_BOXES = "input[type=checkbox]"
CB_CUSTOM = "[role=checkbox]"
# Marks the parts of ONE checkbox that may be clicked: its label text, and its small visible square (or, if none,
# the box's own wrapper). Only parts inside that box's row (never a wrapper holding another checkbox).
CB_TARGETS_JS = r"""
(box, tag) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  for (const e of document.querySelectorAll('[data-applyme-cb]')) e.removeAttribute('data-applyme-cb');
  const own = e => e.querySelectorAll('input[type=checkbox], [role=checkbox]').length <= 1;
  let lab = (box.id && document.querySelector(`label[for="${CSS.escape(box.id)}"]`)) || box.closest('label');
  if (!lab) { const id = (box.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)[0];
              lab = id ? document.getElementById(id) : null; }
  const out = {label: false, square: false};
  if (lab && lab !== box && vis(lab)) { lab.setAttribute('data-applyme-cb', tag + '-label'); out.label = true; }
  let sq = null;
  for (let p = box.parentElement, i = 0; p && i < 3 && own(p) && !sq; p = p.parentElement, i++)
    sq = [...p.querySelectorAll('*')].find(e => {
      if (e === box || e.contains(box) || (lab && (e === lab || lab.contains(e) || e.contains(lab)))) return false;
      const r = e.getBoundingClientRect();
      return vis(e) && !clean(e.innerText) && r.width >= 6 && r.width <= 40 && r.height >= 6 && r.height <= 40; }) || null;
  if (!sq) for (let p = box.parentElement, i = 0; p && i < 3 && own(p); p = p.parentElement, i++) if (vis(p)) { sq = p; break; }
  if (sq) { sq.setAttribute('data-applyme-cb', tag + '-square'); out.square = true; }
  return out;
}
"""


def _cb_on(box):
    try:
        return bool(box.evaluate(CB_STATE_JS, timeout=3000))
    except Exception:
        return False


def _cb_wait_on(page, box, ms=600):
    for _ in range(ms // 200):
        if _cb_on(box):
            return True
        page.wait_for_timeout(200)
    return _cb_on(box)


def _cb_way(page, box, way, label, tag, consent=False):
    """Run ONE way of ticking a box (guard-checked). True if it ran; whether the box ended checked is checked after.
    label: click its label text; input: click the box itself (forced only if something covers it); square: click
    its small visible square or its wrapper; space: focus it and press Space (guard: only in a select-all group)."""
    if way == "space":
        box.focus(timeout=CB_ATTEMPT_MS)
        guard.press_checkbox_space(page, box, label, consent)
        return True
    if way == "input":
        try:
            box.click(trial=True, timeout=CB_ATTEMPT_MS)  # visible and nothing on top of it?
            how = "click"
        except PWTimeout:
            if not box.bounding_box():
                return False                               # hidden: nothing to click
            how = "force"                                  # covered: force
        guard.click_checkbox_part(box, label, how, CB_ATTEMPT_MS, consent)
        return True
    if not box.evaluate(CB_TARGETS_JS, tag).get(way):
        return False
    guard.click_checkbox_part(page.locator(f'[data-applyme-cb="{tag}-{way}"]').first, label, "click", CB_ATTEMPT_MS,
                              consent)
    return True


def _tick(page, box, label, tag, mem, q, consent=False):
    """Tick one box: up to 2 tries; each try runs the ways in order and stops at the first one after which the box
    shows as checked; then it must still be checked 1 s later. Returns (way or None, tries, page_unticked_it)."""
    reset = False
    for t in range(1, CB_TRIES + 1):
        _act(mem, q, f"tick {tag}")
        worked = last = None
        for w in CB_WAYS:
            if _cb_on(box):
                worked = last or w
                break
            try:
                ran = _cb_way(page, box, w, label, tag, consent)
            except GuardError:
                raise
            except Exception:
                ran = False
            if ran:
                last = w
                if _cb_wait_on(page, box):
                    worked = w
                    break
        if worked:
            page.wait_for_timeout(CB_RECHECK_MS)
            if _cb_on(box):
                return worked, t, reset
            reset = True
    return None, CB_TRIES, reset


def _fill_single_checkbox(page, q, a, mem):
    """A single box (terms, privacy, application updates...) the consent rule said to tick: the same verified ways as
    checkbox groups (label text, the box, its square/wrapper, Space while it has focus), re-checked after 1 s, at
    most 2 tries; a box that certifies a fact is refused by the guard. One debug line (the rule's key, way, checked)."""
    c = box(page, q)
    boxes = c.locator(CB_BOXES)
    b = (boxes if boxes.count() else c.locator(CB_CUSTOM)).first
    label = " ".join(str(_label(b)).split())
    row = {"checkbox": "single", "field": str(q["aid"])[:40], "rule": _rule_key(a), "way": None, "tries": 0,
           "checked": False, "page_unticked_it": False}
    try:
        _act(mem, q, "check")
        if _cb_on(b):
            row.update(way="already checked", checked=True)
        else:
            way, tries, reset = _tick(page, b, label, f"{q['nth']}-s", mem, q, consent=True)
            row.update(way=way, tries=tries, checked=bool(way), page_unticked_it=reset)
        if row["checked"]:
            return None
        why = "the page unticked it again" if row["page_unticked_it"] else "no way of ticking it worked"
        print(f"   left for you: '{_short(q['label'] or label, 50)}' (the box didn't stay checked: {why})")
        a["per_box_reported"] = True
        return CHECKBOX_NOT_VERIFIED
    finally:
        dbg = mem.get("debug")
        if dbg:
            with open(dbg, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")


def _rule_key(a):
    """Which rule decided an answer, as a key name only (never the answer): e.g. 'consent: marketing'."""
    m = re.match(r"consent rule: (.+?) ->", str(a.get("note") or ""))
    return f"consent: {m.group(1)}" if m else str(a.get("source") or "")[:40]


def _fill_checkboxes(page, q, a, mem):
    """A checkbox group ("select all that apply"): tick ONLY the chosen boxes, each by the first way that verifies
    (label text, the box, its square, Space), re-checked after 1 s, at most 2 tries per box. Never clicks any other
    control, never types, never Enter. One debug line per box (label, way, checked yes/no) and one "left for you"
    line per box that didn't stay checked. Never unticks anything."""
    v = a["value"]
    wanted = [x for x in (v if isinstance(v, list) else [v]) if x]
    c = box(page, q)
    boxes = c.locator(CB_BOXES)
    if not boxes.count():
        boxes = c.locator(CB_CUSTOM)
    n = boxes.count()
    labels = [" ".join(str(_label(boxes.nth(i))).split()) for i in range(n)]
    pick = [i for i, lab in enumerate(labels) if any(_same(lab, w) for w in wanted)]
    skills_group = engine.is_skills_group(q)
    name = (lambda i: labels[i]) if skills_group else (lambda i: f"box {i + 1}")  # skill names only, never other text
    log = {"checkbox_group": str(q["aid"])[:40], "boxes": n, "labels": labels if skills_group else None,
           "to_check": [i in pick for i in range(n)], "checked_after": None, "verified": False, "problem": None}
    rows = []
    try:
        if len(pick) != len(wanted):
            log["problem"] = CHECKBOX_NOT_FOUND
            return log["problem"]
        _act(mem, q, "check")
        failed = []
        for i in pick:
            b = boxes.nth(i)
            row = {"checkbox": name(i), "group": str(q["aid"])[:40], "way": None, "tries": 0, "checked": False,
                   "page_unticked_it": False}
            if _cb_on(b):
                row.update(way="already checked", checked=True)
            else:
                way, tries, reset = _tick(page, b, labels[i], f"{q['nth']}-{i}", mem, q)
                row.update(way=way, tries=tries, checked=bool(way), page_unticked_it=reset)
            rows.append(row)
            if not row["checked"]:
                failed.append(i)
                why = "the page unticked it again" if row["page_unticked_it"] else "no way of ticking it worked"
                print(f"   left for you: '{_short(q['label'], 50)}' (box '{name(i)}' didn't stay checked: {why})")
        after = [_cb_on(boxes.nth(i)) for i in range(n)]
        log["checked_after"] = after
        nones = [i for i, lab in enumerate(labels) if engine.NONE_RE.search(engine.norm(lab))]
        if failed:
            log["problem"] = CHECKBOX_NOT_VERIFIED
            a["per_box_reported"] = True  # the per-box lines above already told Ali
        elif any(after[i] for i in nones) and sum(after) > 1:
            log["problem"] = "None of the above is ticked together with another box"
        else:
            log["verified"] = True
        return log["problem"]
    finally:
        dbg = mem.get("debug")
        if dbg:
            with open(dbg, "a", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
                f.write(json.dumps(log) + "\n")


def _label(loc):
    return loc.evaluate(LABEL_OF_JS)


# ------------------------------------------------------------------ sign in / create account
def _fill_secret(loc, pw):
    try:
        loc.fill(pw)
    except Exception:
        raise RuntimeError("could not fill the password field") from None  # Playwright errors may quote the text


def _click_button(page, aid, text, skip=0):
    """Workday buttons are often covered by a 'click_filter' overlay carrying the aria-label. Only the overlay that
    sits next to THIS button is used (the page header has its own 'Sign In' overlay, which just opens the form).
    skip=1 tries the next way of clicking (used when the first click had no effect)."""
    sels = (f'div:has(> {AID(aid)}) > {AID("click_filter")}', AID(aid),
            f'form button:has-text("{text}"), [role="dialog"] button:has-text("{text}")')
    for sel in sels[skip:]:
        loc = page.locator(f"{sel}").filter(visible=True).first
        if loc.count():
            safe_click(loc, "nav")
            return True
    return False


# ------------------------------------------------------------------ what kind of page is showing
STATE_JS = r"""
() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const any = s => [...document.querySelectorAll(s)].some(vis);
  const A = a => `[data-automation-id="${a}"]`;
  const pw = [...document.querySelectorAll('input[type=password]')].filter(vis).length;
  if (any(A('createAccountSubmitButton')) || any(A('verifyPassword')) || pw > 1) return 'create';
  if (pw === 1 || any(A('signInSubmitButton'))) return 'signin';
  if (any(A('applyManually'))) return 'apply_choice';
  if (any(A('bottom-navigation-next-button')) || any(A('pageFooterNextButton')) || any(A('progressBarActiveStep')))
    return 'form';
  const applyRe = /^\s*(apply|apply now|apply for this job|start (your )?application|continue (your )?application|resume (your )?application)\s*$/i;
  if (any(A('adventureButton')) || [...document.querySelectorAll('button, a[role=button], a[data-automation-id]')]
        .some(b => vis(b) && !b.closest('header') && applyRe.test(b.innerText || ''))) return 'job';
  return 'other';
}
"""


def state(page):
    try:
        return page.evaluate(STATE_JS)
    except Exception:  # page is navigating
        return "other"


def settle(page, leave=None, timeout=25):
    """Wait until Workday stops loading: the same page kind twice in a row (and, with leave=, a different kind
    than before the click). Replaces the old fixed waits, which read the page while it was still loading."""
    end, last = time.time() + timeout, None
    while time.time() < end:
        s = state(page)
        if s == last and s != "other" and s != leave:
            return s
        last = s
        page.wait_for_timeout(700)
    return state(page)


def errors_text(page):
    try:
        return " ".join(e.strip() for e in page.locator(ERRORS).all_inner_texts() if e.strip())[:300]
    except Exception:
        return ""


def _input(page, aid, kind):
    for sel in (f'input{AID(aid)}', f'input[type={kind}]'):
        loc = page.locator(f"{sel}:visible")
        if loc.count():
            return loc
    return None


def _type_login(page, email, pw):
    """Email + vault password into the visible sign-in form. Returns True if the password box holds the whole
    password (checked by LENGTH only: the password is never read back, printed or logged)."""
    page.locator(f'input{AID("email")}, input[type=email]').filter(visible=True).first.fill(email)
    pw_box = page.locator("input[type=password]").filter(visible=True).first
    _fill_secret(pw_box, pw)
    try:
        return pw_box.evaluate("e => e.value.length") == len(pw)
    except Exception:
        return False


VERIFIED_RE = re.compile(r"\b(verified|activated|success\w*|thank you|you can now sign in|account is (now )?active)\b",
                         re.I)
NOT_VERIFIED_RE = re.compile(r"not (been |yet )?(verified|activated)|expired|invalid|no longer valid|already used",
                             re.I)


def _find_by_text(page, sel, rx):
    """The first visible control matching sel whose own text matches rx (found by meaning), else None."""
    loc = page.locator(sel).filter(visible=True)
    for i in range(min(loc.count(), 60)):
        if rx.match(guard._norm(guard.element_text(loc.nth(i)))):
            return loc.nth(i)
    return None


def _wait_for(page, sel, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        loc = page.locator(sel).filter(visible=True)
        if loc.count():
            return loc
        page.wait_for_timeout(500)
    return None


def _reset_password(page, con, posting, host, row, p, wait_for_ali, debug_path=None):
    """Forgot Password, done by ApplyMe (the guard's ONE password-reset exception):
    1. click "Forgot your password?" (found by meaning) on the sign-in page,
    2. type the login email into the reset page's only field and click its single reset button
       (the guard checks the page: reset heading/address, one email field, no application content, one button),
    3. wait for Workday's reset email in Gmail (read-only, this company's Workday emails only),
    4. open the link only if it is on this company's Workday site,
    5. make a new strong unique password, save it to Windows Credential Manager FIRST, type it into the new
       password fields, and let Ali click that page's save button (it is not covered by the guard's exception).
    Returns (ok, why). Never prints or logs the password, the email or the link."""
    tag = f"#{posting['id']} {posting['company_name']}"
    link = _find_by_text(page, "a, button, [role=button], [role=link]", guard.FORGOT_LINK_RE)
    if link is None:
        return False, "no forgot-password link on the sign-in page"
    try:
        guard.click_forgot_password(link)
    except GuardError as e:
        return False, f"guard: {e}"
    box_ = _wait_for(page, 'input[type=email], input[data-automation-id*="email" i]')
    if box_ is None:
        return False, "the forgot-password page didn't show an email field"
    box_.first.fill(row["login_email"])
    btn = _find_by_text(page, "button, input[type=submit], [role=button]", guard.RESET_BUTTON_RE)
    if btn is None:
        return False, "no reset button on the forgot-password page"
    try:
        guard.click_reset_submit(btn)
    except GuardError as e:
        return False, f"guard: {e}"
    page.wait_for_timeout(1500)
    print("   waiting for Workday's password-reset email in Gmail (up to 2 minutes)...")
    url, why = gmail.wait_for_link(p.get("email"), host, "reset", debug_path=debug_path, company_only=True)
    if not url:
        return False, why
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    fields = _wait_for(page, "input[type=password]")
    if fields is None:
        return False, "the reset link's page had no new-password field"
    pw = accounts.replace_password(con, host)  # saved to the vault BEFORE it is typed anywhere
    for i in range(fields.count()):  # new password + verify new password
        _fill_secret(fields.nth(i), pw)
    print(f"   A new password is typed in and saved in Windows Credential Manager as "
          f"\"{accounts.label(row['company'], host)}\".")
    if not wait_for_ali(f"{tag}: click the button under the new password in that tab to save it (ApplyMe doesn't "
                        f"click that one), then press Enter. ApplyMe then signs in with the new password."):
        return False, "stopped at the new-password page at your request (the new password is in the vault)"
    page.goto(posting["url"], wait_until="domcontentloaded", timeout=60000)
    return True, "reset the password through Forgot Password + Gmail; the new one is saved in the vault"


def _signin_kind(err):
    """What a failed sign-in said, as a short kind (never the page text itself in logs)."""
    if VERIFY_RE.search(err or "") or re.search(r"not (been |yet )?(verified|activated)|unverified", err or "", re.I):
        return "not verified"
    if LOCKED_RE.search(err or ""):
        return "locked"
    if BAD_LOGIN_RE.search(err or ""):
        return "wrong email or password"
    return "other error" if err else "no message"


def _log_signin(debug_path, **row):
    """One debug line per sign-in step: page kind, vault yes/no, verified yes/no, step, result. Never passwords."""
    if debug_path:
        with open(debug_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"signin": row.pop("step"), **row}) + "\n")


def _verify_by_gmail(page, posting, host, p, debug_path=None, lookback_min=None):
    """Open Workday's "verify your email" link from Gmail (read-only IMAP, see autofill/gmail.py) in this tab, so
    Ali never has to click it. Only a link on this company's Workday site is opened (page.goto: no click, so the
    guard isn't involved). Returns (ok, why). Never prints the link, the email or any password."""
    addr = p.get("email")
    if not gmail.configured(addr):
        return False, "Gmail isn't set up for ApplyMe (python applyme.py gmail set)"
    if lookback_min:  # an account made earlier: its email may already be there (this company's emails only)
        print(f"   looking in Gmail for {posting['company_name']}'s verification email (last 24 hours)...")
        link, why = gmail.wait_for_link(addr, host, "verify", debug_path=debug_path, wait_s=0,
                                        window_min=lookback_min, company_only=True)
    else:
        print("   waiting for Workday's verification email in Gmail (up to 2 minutes)...")
        link, why = gmail.wait_for_link(addr, host, "verify", debug_path=debug_path)
    if not link:
        return False, why
    page.goto(link, wait_until="domcontentloaded", timeout=60000)
    s = settle(page)
    txt = body_text(page) or ""
    if NOT_VERIFIED_RE.search(txt) or not (s in ("signin", "form") or VERIFIED_RE.search(txt)):
        return False, "the verification page didn't confirm the account"
    if s not in ("signin", "form", "create"):  # a "verified!" page: back to the job to sign in and continue
        page.goto(posting["url"], wait_until="domcontentloaded", timeout=60000)
    return True, "verified the account email through Gmail"


def sign_in(page, con, cfg, here, posting, host, p, wait_for_ali, watch, debug_path=None):
    """Returns (ok, notes). Looks at what Workday is showing (sign-in form, create-account form, 'verify your email',
    security check, application form) and handles it, until the application form appears. Every click is checked:
    if the page didn't change, it says why or tries another way of clicking. Pauses for email verification,
    security checks and sign-in errors; never solves them."""
    notes, tag, tries, verify_tries, last_err = [], f"#{posting['id']} {posting['company_name']}", 0, 0, ""
    reset_tries = 0
    for _ in range(10):
        s = settle(page)
        row = accounts.find(con, host)
        if s == "form":
            if row:
                accounts.touch(con, host, verified=True)  # Workday only lets verified accounts in
            return True, notes
        if s in ("apply_choice", "job"):  # back on the job page / Apply pop-up (e.g. after signing in)
            ok, n, _resumed = open_application(page)
            notes += n
            if not ok:
                return False, notes
            continue
        if s == "other":
            txt = body_text(page)
            if browser.blocker(page) == "captcha":
                if not _wait_cloudflare(page, posting, wait_for_ali):
                    return False, notes + ["skipped: security check"]
            elif VERIFY_RE.search(txt):
                if verify_tries < 1:
                    verify_tries += 1
                    ok_v, why = _verify_by_gmail(page, posting, host, p, debug_path)
                    print(f"   Gmail: {why}")
                    if ok_v:
                        notes.append(why)
                        continue
                if not wait_for_ali(f"{tag}: Workday wants you to verify the email address. Click the link in the "
                                    f"email Workday sent to {p.get('email')}, then press Enter (ApplyMe signs in)."):
                    return False, notes
                page.reload(wait_until="domcontentloaded")
            elif not wait_for_ali(f"{tag}: ApplyMe doesn't recognise this page. Get the tab to the sign-in page or "
                                  f"the application form yourself, then press Enter."):
                return False, notes
            continue
        if s == "create":
            if row:  # we already made an account here: switch to the Sign In form
                if not _click_button(page, "signInLink", "Sign In") and not wait_for_ali(
                        f"{tag}: please switch the tab to the Sign In form, then press Enter."):
                    return False, notes
                continue
            ok, n = _create_account(page, con, cfg, posting, host, p, wait_for_ali, debug_path)
            notes += n
            if not ok:
                return False, notes
            continue
        # s == "signin"
        if not row:
            _log_signin(debug_path, state=s, in_vault=False, verified=None, step="create account link")
            if not _click_button(page, "createAccountLink", "Create Account"):
                return False, notes + ["no Create Account button found: sign in or create the account yourself"]
            continue
        pw = accounts.password_for(row)
        if not pw:
            _log_signin(debug_path, state=s, in_vault=True, verified=bool(row["email_verified"]),
                        step="password missing from Credential Manager")
            return False, notes + ["account recorded but its password is missing from Windows Credential Manager"]
        if not row["email_verified"] and verify_tries < 1 and gmail.configured(p.get("email")):
            # made earlier and never verified: its email may already be in the inbox (last 24 h, this company only)
            verify_tries += 1
            ok_v, why = _verify_by_gmail(page, posting, host, p, debug_path, lookback_min=24 * 60)
            print(f"   Gmail: {why}")
            _log_signin(debug_path, state=s, in_vault=True, verified=False, step="gmail verify before sign-in",
                        result="verified" if ok_v else "not verified")
            if ok_v:
                accounts.touch(con, host, verified=True)
                notes.append(why)
                continue
        if tries >= 1:  # at most ONE failed sign-in, so the account isn't locked further
            print(f"   One Sign In attempt failed{f' (Workday says: {last_err[:160]!r})' if last_err else ''}. "
                  f"ApplyMe won't try that password again.")
            if reset_tries < 1 and gmail.configured(p.get("email")):
                reset_tries += 1
                ok_r, why = _reset_password(page, con, posting, host, row, p, wait_for_ali, debug_path)
                print(f"   Forgot Password: {why}")
                _log_signin(debug_path, state=s, in_vault=True, verified=bool(row["email_verified"]),
                            step="forgot password", result="new password saved" if ok_r else "failed")
                if ok_r:
                    notes.append(why)
                    tries, last_err = 0, ""
                    continue
                if why.startswith("stopped"):
                    return False, notes + [why]
            elif not gmail.configured(p.get("email")):
                print("   Forgot Password needs Gmail set up (python applyme.py gmail set).")
            _log_signin(debug_path, state=s, in_vault=True, verified=bool(row["email_verified"]),
                        step="paused after one failed sign-in", result=_signin_kind(last_err))
            if not wait_for_ali(f"{tag}: sign in yourself in that tab, or use 'Forgot your password?' there. If you set "
                                f"a new password, save it with: python applyme.py accounts set \"{row['company']}\". "
                                f"Then press Enter."):
                return False, notes
            tries, last_err = 0, ""
            row = accounts.find(con, host)
            continue
        if not _type_login(page, row["login_email"], pw):
            notes.append("the password box didn't take the whole saved password")
        _click_button(page, "signInSubmitButton", "Sign In", skip=tries)
        tries += 1
        if settle(page, leave="signin", timeout=20) != "signin":
            accounts.touch(con, host)
            _log_signin(debug_path, state=s, in_vault=True, verified=bool(row["email_verified"]), step="sign in",
                        result="signed in")
            notes.append(f"signed in with the saved {row['company']} account")
            continue
        err = last_err = errors_text(page)
        _log_signin(debug_path, state=s, in_vault=True, verified=bool(row["email_verified"]), step="sign in",
                    result=_signin_kind(err))
        print(f"   Sign In attempt {tries}: still on the sign-in page" + (f'. Workday says: "{err}"' if err else ""))
        if VERIFY_RE.search(err) or re.search(r"not (been |yet )?(verified|activated)|unverified", err, re.I):
            if verify_tries < 1:
                verify_tries += 1
                ok_v, why = _verify_by_gmail(page, posting, host, p, debug_path, lookback_min=24 * 60)
                print(f"   Gmail: {why}")
                if ok_v:
                    accounts.touch(con, host, verified=True)
                    notes.append(why)
                    tries, last_err = 0, ""
                    continue
            if gmail.configured(p.get("email")) and reset_tries < 1:
                continue  # no verification email: the next loop runs Forgot Password (one failed attempt so far)
            if not wait_for_ali(f"{tag}: Workday says the email isn't verified yet. Click the link in the email "
                                f"Workday sent to {row['login_email']}, then press Enter (ApplyMe signs in again)."):
                return False, notes
            tries, last_err = 0, ""
        # wrong email/password, locked, or anything else: the next loop pauses (one failed attempt only)
    return settle(page) == "form", notes


ACCOUNT_TERMS_RE = re.compile(r"(accept|agree|consent|acknowledge|read)\b.{0,60}\b(terms|privacy|conditions)", re.I)
BOX_ROW_TEXT_JS = r"""
(box) => {  // the text of the box's own row: the nearest ancestor that holds text and no other checkbox
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  for (let p = box.parentElement, i = 0; p && i < 6; p = p.parentElement, i++) {
    if (p.querySelectorAll('input[type=checkbox], [role=checkbox]').length > 1) break;
    const t = clean(p.innerText);
    if (t) return t.slice(0, 300);
  }
  return '';
}
"""


def _account_boxes(page, posting, p, wait_for_ali, debug_path=None):
    """The Create Account form's checkboxes, BEFORE the email/password are filled. Each box's own label goes
    through the consent rules: terms / privacy / "I have read and agree" / "I acknowledge" and application-updates
    boxes are ticked (label text, the box, its square/wrapper, Space while it has focus; checked again 1 s later;
    2 tries), marketing boxes stay unticked, anything else (a certification...) is left for Ali. A box that can't be
    verified, or a terms text with no box ApplyMe can find, is left for Ali with a "left for you" line, and then it
    pauses. One debug line per box (rule key, action, way, checked: never values). Returns (ok, notes)."""
    tag, notes, left = f"#{posting['id']} {posting['company_name']}", [], []
    mem = {"actions": {}}
    boxes = page.locator(CB_BOXES)
    if not boxes.count():
        boxes = page.locator(CB_CUSTOM)
    rows = []
    for i in range(boxes.count()):
        b = boxes.nth(i)
        label = " ".join(str(_label(b) or "").split())
        if not label:
            try:
                label = b.evaluate(BOX_ROW_TEXT_JS) or ""
            except Exception:
                label = ""
        q = {"key": f"acct-{i}", "aid": f"account-box-{i + 1}", "label": label or "account box", "kind": "checkbox",
             "options": [], "description": "", "box_label": label, "nth": 1}
        r = engine.consent_answer(q, p) if label else None
        row = {"account_checkbox": i + 1, "rule": None, "action": None, "way": None, "tries": 0, "checked": _cb_on(b),
               "label_found": bool(label), "label_words": len(label.split()),  # never the text itself
               "certifies": bool(engine.CERT_STRONG.search(label) or engine.CERT_TOPIC.search(label)),
               "consent_words": bool(engine.CONSENT_CTX.search(label))}
        if r:
            row["rule"] = "consent: " + r[2].split("consent rule: ", 1)[-1].split(" ->")[0]
        if r and str(r[0]).lower().startswith("y"):
            row["action"] = "tick"
            if row["checked"]:
                row["way"] = "already checked"
            else:
                try:
                    way, tries, _reset = _tick(page, b, label, f"acct-{i}", mem, q, consent=True)
                except GuardError as e:
                    way, tries = None, 0
                    print(f"   (guard: {e})")
                row.update(way=way, tries=tries, checked=bool(way))
            if row["checked"]:
                notes.append(f"account form: ticked a consent box ({r[2]})")
            else:
                left.append((label, "the box didn't stay checked"))
        elif r:
            row["action"] = "leave unticked"  # marketing: No (never unticks a box that is already ticked)
        else:
            row["action"] = "left for you"
            reason = ("it certifies a fact (yours to tick)" if row["certifies"] else
                      "no consent rule matches its wording" if label else "the box has no label ApplyMe can read")
            row["reason"] = reason
            left.append((label or "a box with no label", reason))
        rows.append(row)
    if not any(r["action"] in ("tick", "left for you") for r in rows) and             ACCOUNT_TERMS_RE.search(body_text(page) or ""):  # terms to accept, but no box for them was found
        left.append(("terms and conditions", "the page asks you to accept terms but ApplyMe found no box to tick"))
        rows.append({"account_checkbox": None, "rule": None, "action": "left for you", "way": None, "tries": 0,
                     "checked": False})
    if debug_path:
        with open(debug_path, "a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
    for label, reason in left:
        print(f"   left for you: '{_short(label, 50)}' ({reason})")
    if left and not wait_for_ali(f"{tag}: on the Create Account form, tick the box(es) listed above yourself if you "
                                 f"agree, then press Enter (ApplyMe fills the email/password and creates the account)."):
        return False, notes
    return True, notes


def _create_account(page, con, cfg, posting, host, p, wait_for_ali, debug_path=None):
    """Fill and send Workday's Create Account form. Returns (ok, notes)."""
    notes, tag, email = [], f"#{posting['id']} {posting['company_name']}", p.get("email")
    ok, n = _account_boxes(page, posting, p, wait_for_ali, debug_path)  # terms / privacy boxes first
    notes += n
    if not ok:
        return False, notes
    pw = accounts.create(con, posting["company_name"], "workday", host, email,
                         int(cfg.get("autofill", {}).get("password_length", 20)))
    page.locator(f'input{AID("email")}, input[type=email]').filter(visible=True).first.fill(email)
    fields = page.locator("input[type=password]").filter(visible=True)
    for i in range(fields.count()):  # password + verify password
        _fill_secret(fields.nth(i), pw)
    for attempt in range(3):
        if not _click_button(page, "createAccountSubmitButton", "Create Account", skip=attempt):
            break
        if settle(page, leave="create", timeout=20) != "create":
            notes.append(f"created a {posting['company_name']} Workday account for {email}; password saved in "
                         f"Windows Credential Manager as \"{accounts.label(posting['company_name'], host)}\"")
            return True, notes
        err = errors_text(page)
        if EXISTS_RE.search(err or body_text(page)):
            accounts.forget(con, host)  # nothing was created, so don't keep a password for it
            wait_for_ali(f"{tag}: you already have a Workday account here (made outside ApplyMe). Sign in yourself "
                         f"in that tab, or use 'Forgot password', then press Enter.")
            return settle(page) == "form", notes + ["you already had an account here; signed in by you"]
        if err:
            accounts.forget(con, host)
            return False, notes + [f"Workday didn't accept the new account (\"{err[:160]}\"); no account was made"]
    accounts.forget(con, host)
    return False, notes + ["the Create Account button didn't respond; no account was made"]


# ------------------------------------------------------------------ My Experience: resume entries, word for word
WORK_MAP = [("job title", "job_title"), ("company", "company"), ("location", "location"),
            ("currently work", "currently_work_here"), ("from", "start"), ("to", "end"),
            ("role description", "description")]
EDU_MAP = [("school", "school"), ("university", "school"), ("degree", "degree"), ("field of study", "field_of_study"),
           ("major", "field_of_study"), ("from", "start"), ("first year", "start"), ("start", "start"),
           ("to", "end"), ("last year", "end"), ("end", "end"), ("graduation", "end")]


def _section_count(page, prefix, first_field):
    """How many entries a section already shows: its numbered containers, or (on sites without them) how many
    times its first field appears ('School or University' = one education entry)."""
    return max(page.locator(f'[data-automation-id^="{prefix}"]').count(),
               page.locator(AID(f"formField-{first_field}")).filter(visible=True).count())


def add_sections(page, entries):
    """Click Add only for resume entries the page doesn't show yet. Education: never more than ONE entry (your
    college), so Add for education is clicked at most once, and only when there's no education entry at all."""
    for name, items, prefix, first in (
            ("work experience", entries.get("work_experience", []), "workExperience-", "jobTitle"),
            ("education", entries.get("education", [])[:1], "education-", "school")):
        have = _section_count(page, prefix, first)
        for _ in range(max(0, len(items) - have)):
            adds = page.evaluate(ADD_BUTTONS_JS)
            hit = next((a for a in adds if name in a["section"].lower()), None)
            if not hit:
                break
            safe_click(page.locator(f'[data-applyme-add="{hit["i"]}"]'), "nav")
            page.wait_for_timeout(1200)


EXPECTED_RE = re.compile(r"\b(actual or expected|expected or actual|degree status|graduation status|"
                         r"completed or expected)\b")


def one_education(entries, p):
    """Your ONE education entry: the resume entry for your college (never high school, never a second one).
    Falls back to profile.yaml's education when the resume gives none."""
    edu = [e for e in entries.get("education", []) if not re.search(r"high school", e.get("school") or "", re.I)]
    school = profile_education(p)["school"]
    mine = [e for e in edu if school and engine.school_pick(school, [e.get("school") or ""])]
    return (mine or edu)[:1]


def profile_education(p):
    """Education facts you put in profile.yaml (school, degree, major, start, end, end_status)."""
    e = (p or {}).get("education") or {}
    return {"school": e.get("school") or "", "degree": e.get("degree") or "", "field_of_study": e.get("major") or "",
            "start": str(e.get("start") or ""), "end": str(e.get("end") or e.get("graduation") or ""),
            "end_status": e.get("end_status") or ""}


def resume_answer(q, entries, counters, p=None):
    """Answer a work/education subfield from the resume entries. None = not one of ours.
    Education From/To dates (and Actual/Expected) come from profile.yaml, so you're never asked for them."""
    sec = q.get("section")
    if sec not in ("workExperience", "education"):
        return None
    L = engine.norm(q["label"])
    if engine.MULTI_EDU_RE.search(L):  # "more than one college?" / "how many degrees?": the engine answers No / 1
        return None
    pe = profile_education(p)
    if sec == "education":
        items = one_education(entries, p)  # your college only: one entry, never high school
        if not items and pe["school"]:  # the resume gave no education entry: use profile.yaml's
            items = [{k: pe[k] for k in ("school", "degree", "field_of_study", "start", "end")}]
        if q.get("nth", 1) > 1:
            return {"value": None, "note": "a second education entry is on the page (you have one college): "
                                           "remove it yourself with its Delete button"}
    else:
        items = entries.get("work_experience", [])
    if sec == "education":
        if EXPECTED_RE.search(L) and q["kind"] != "date":  # a separate Actual/Expected choice
            return {"value": pe["end_status"] or None, "note": "from profile.yaml (education end_status)",
                    "guess": False} if pe["end_status"] else {"value": None, "note": "set education end_status"}
    if q.get("nth"):  # Nth section on the page = Nth entry on the resume
        idx = q["nth"] - 1
    else:
        idx = counters.setdefault((sec, L), 0)
        counters[(sec, L)] += 1
    if idx >= len(items):
        return {"value": None, "note": "no matching entry on your resume"}
    item = items[idx]
    if re.search(r"\b(gpa|overall result|grade)\b", L):
        return {"value": None, "note": "GPA is never entered"}
    for word, field in (WORK_MAP if sec == "workExperience" else EDU_MAP):
        if re.search(rf"\b{word}\b", L):
            if field == "description":
                return {"value": "\n".join(item.get("description_lines", [])) or None, "note": "word for word from resume"}
            if field == "currently_work_here":
                return {"value": "Yes" if item.get("currently_work_here") else None, "note": ""}
            if field == "end" and item.get("currently_work_here"):
                return {"value": None, "note": "currently working there"}
            if sec == "education" and field in ("start", "end") and pe[field]:
                return {"value": pe[field], "note": f"from profile.yaml (education {field})", "guess": False}
            val = item.get(field) or (pe.get(field) if sec == "education" else None) or None
            exact = q["kind"] in ("text", "textarea", "date")
            return {"value": val, "note": "word for word from resume" if exact else "closest option to your resume",
                    "guess": not exact}
    return {"value": None, "note": "not on your resume: fill it yourself if needed"}


# ------------------------------------------------------------------ the whole role
def fill_role(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, dry_run=False, watch=False,
              debug_path=None, auto_advance=False):
    """Returns (answers, notes, cost, reached_review)."""
    host = urlsplit(posting["url"]).netloc.lower()
    notes, cost = [], 0.0
    page.set_default_timeout(STEP_TIMEOUT_MS)  # every click/type/wait: 10 s at most (loading the job page: 60 s)
    page.goto(posting["url"], wait_until="domcontentloaded", timeout=60000)
    if not _wait_cloudflare(page, posting, wait_for_ali):
        _snapshot(page, posting, here, "job page", "security check / CAPTCHA", None, debug_path)
        return [], ["skipped: security check"], 0.0, False
    page.wait_for_timeout(2500)
    cookie = page.locator(f'{AID("legalNoticeAcceptButton")}:visible')
    if cookie.count():
        safe_click(cookie.first, "nav")  # "Accept Cookies" (privacy consent = Yes in your consent rules)
    ok, n, _resumed = open_application(page, debug_path)  # Apply / Start / Continue Your Application -> Manually
    notes += n
    if not ok:
        _snapshot(page, posting, here, "job page", (n[-1] if n else "could not open the application"), None,
                  debug_path)
        return [], notes, 0.0, False
    if not _wait_cloudflare(page, posting, wait_for_ali):
        _snapshot(page, posting, here, "sign-in", "security check / CAPTCHA", None, debug_path)
        return [], ["skipped: security check"], 0.0, False
    if dry_run:
        return [], ["dry run: stopped at the sign-in step"], 0.0, False

    ok, n = sign_in(page, con, cfg, here, posting, host, p, wait_for_ali, watch, debug_path)
    notes += n
    if not ok:
        notes.append(f"not signed in: finish signing in, then run: python applyme.py open 1 --id {posting['id']}")
        _snapshot(page, posting, here, "sign-in", "sign-in problem: " + (n[-1] if n else "not signed in"), None,
                  debug_path)
        return [], notes, cost, False
    entries, problems, c = resume_entries.get(con, cfg, here)
    cost += c
    notes += [f"resume entries: {x}" for x in problems]

    def relogin():
        ok, n = sign_in(page, con, cfg, here, posting, host, p, wait_for_ali, watch, debug_path)
        notes.extend(n)
        return ok
    answers, c, review = fill_pages(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, entries,
                                    notes, watch=watch, debug_path=debug_path, relogin=relogin,
                                    auto_advance=auto_advance)
    return answers, notes, cost + c, review


CC305_RE = re.compile(r"voluntary self-identification of disability|\bcc-305\b|\b1250-0005\b", re.I)

# Auto-advance: the Workday pages ApplyMe knows. Any other page (an assessment, a survey...) stops the run.
KNOWN_PAGE_RE = re.compile(r"my information|my experience|application questions|voluntary disclosures|"
                           r"self[- ]?identif|disability|review", re.I)
TROUBLE_RE = re.compile(r"captcha|verify (that )?you('| a)re (a )?human|unusual activity|suspicious activity|"
                        r"account (has been |is )?(locked|disabled|suspended)|locked out|too many (failed )?"
                        r"(attempts|sign.?in)|temporarily (locked|blocked)|sign.?in (failed|error)|"
                        r"session (has )?expired", re.I)
TROUBLE_JS = r"""
() => [(document.body ? document.body.innerText : '').slice(0, 20000),
       ...[...document.querySelectorAll('iframe')].map(f => f.src || '')].join(' ')
"""
CERTIFY_RE = re.compile(r"\bi certify\b|\bcertif(y|ies)\b|\battest|true (and|,) (accurate|complete|correct)|"
                        r"accurate and complete|signature|e-?sign", re.I)


def _trouble(page):
    """A captcha, lockout, 'unusual activity' or sign-in problem on the page: the matched words, else ''."""
    try:
        m = TROUBLE_RE.search(page.evaluate(TROUBLE_JS) or "")
    except Exception:
        return ""
    return m.group(0) if m else ""


def _page_state(page, mem, title):
    """After filling a page: (required fields still empty, boxes/fields that certify or sign). Labels only."""
    try:
        qs = page.evaluate(READ_JS)
    except Exception:
        qs = []
    missing, certify = [], []
    for q in qs:
        a = mem["decided"].get(q["key"]) or {}
        label = _short(q["label"] or q.get("box_label") or q["aid"], 50)
        if q["required"] and not q["has_value"] and q["kind"] != "file":
            missing.append((label, _safe_reason(a, mem.get("p")) if a else "not answered"))
        text = f"{q['label']} {q.get('box_label') or ''} {q.get('description') or ''}"
        if not q["has_value"] and ((q["kind"] == "checkbox" and CERTIFY_RE.search(text)) or
                                   str(a.get("note") or "").startswith("signature")):
            certify.append(label)
    return missing, certify


def _debug_tail(debug_path, title, n=snapshots.TAIL):
    """The last n debug lines for this page: from the start of its latest pass (step == title, round 1)."""
    try:
        lines = Path(debug_path).read_text(encoding="utf-8").splitlines(True) if debug_path else []
    except OSError:
        return []
    start = 0
    for i, line in enumerate(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("step") == title and r.get("round") == 1:
            start = i
    return lines[start:][-n:]


def _expected(a):
    """What ApplyMe expected for a field it left for Ali, in words (never the value)."""
    note = str(a.get("note") or "")
    if "(wanted" in note or a.get("problem"):
        return "the answer ApplyMe chose (value not shown) to be filled in and to stay"
    if a.get("source") and a["source"] != "left for you":
        return f"an answer from: {a['source']}"
    return "an answer from your profile.yaml / form_answers rules (none matched)"


def _snapshot(page, posting, here, title, reason, mem=None, debug_path=None):
    """Save a failure snapshot for this stop and (re)write TASK_DRAFT.md. Labels, control types, debug lines and
    reasons only: never field values. Never fails the run."""
    try:
        try:
            qs = page.evaluate(READ_JS)
        except Exception:
            qs = []
        fields = [{"label": _short(q["label"] or q.get("box_label") or "", 160), "field_id": q["aid"],
                   "control": q["kind"], "required": bool(q["required"]), "filled": bool(q["has_value"])} for q in qs]
        left, failed = [], []
        if mem and mem.get("decided"):
            keys = set(mem.get("page_keys", {}).get(title, []))
            for k, a in mem["decided"].items():
                if a.get("ask") and (not keys or k in keys):
                    label = _short(str(a.get("label") or k).split(": ", 1)[-1], 80)
                    why = _safe_reason(a, mem.get("p"))
                    left.append(f"left for you: '{label}' ({why})")
                    failed.append({"label": label, "kind": a.get("kind"), "expected": _expected(a), "reason": why})
        folder = snapshots.save(here, posting["id"], title, reason, page, fields, _debug_tail(debug_path, title),
                                left, debug_path)
        items = mem.setdefault("snap_items", []) if mem is not None else []
        items.append({"page": title, "folder": folder.name, "reason": reason, "fields": failed})
        draft = snapshots.write_draft(here, posting, items)
        print(f"   snapshot saved: {folder}")
        print(f"   fix draft written: {draft}  (read it; nothing was changed or run)")
        return folder
    except Exception as e:
        print(f"   (the failure snapshot could not be saved: {type(e).__name__})")
        return None


def _refill(page, mem, resume_path, notes):
    """Auto-advance: required fields still empty although ApplyMe has an answer for them (e.g. skipped because a
    saved draft's value seemed to be there): one more try each. True if anything was tried."""
    try:
        qs = page.evaluate(READ_JS)
    except Exception:
        return False
    tried = False
    for q in qs:
        a = mem["decided"].get(q["key"])
        if not a or a.get("ask") or a.get("idle") or q["has_value"] or not q["required"] or q["kind"] == "file":
            continue
        if q["key"] in mem["gave_up"] or mem["tries"].get(q["key"], 0) >= MAX_FIELD_TRIES:
            continue
        _skip_log(mem, q, "retried before pausing (it has an answer but was still empty)")
        _try_field(page, q, a, mem, resume_path, notes)
        tried = True
    return tried


def _skip_log(mem, q, why):
    """Debug line: a field ApplyMe didn't fill (or retried) and why. Field id and reason only, never values."""
    if mem.get("debug"):
        with open(mem["debug"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"skip": str(q["aid"])[:60], "why": why}) + "\n")


def _page_summary(mem, title):
    """(filled, [double-check labels], [(left-for-you label, reason)]) for one page: labels and reasons only."""
    keys = mem.get("page_keys", {}).get(title, [])
    filled, guesses, left = 0, [], []
    for k in keys:
        a = mem["decided"].get(k)
        if not a:
            continue
        label = _short(str(a.get("label") or k).split(": ", 1)[-1], 50)
        if a.get("ask"):
            left.append((label, _safe_reason(a, mem.get("p"))))
        elif a.get("value") not in (None, "", []) and not a.get("idle"):
            filled += 1
            if a.get("guess"):
                guesses.append(label)
    return filled, guesses, left


def _print_page_summary(mem, title):
    filled, guesses, left = _page_summary(mem, title)
    print(f"   page '{title}': filled {filled}, {len(guesses)} guess(es) to double-check, {len(left)} left for you")
    for g in guesses:
        print(f"     double-check: '{g}'")


def _print_full_summary(mem, why):
    print(f"\n   ===== auto-advance stopped: {why}")
    print("   Summary of all pages:")
    for title in mem.get("page_order", []):
        filled, guesses, left = _page_summary(mem, title)
        print(f"   - '{title}': filled {filled}")
        for g in guesses:
            print(f"       double-check: '{g}'")
        for label, reason in left:
            print(f"       left for you: '{label}' ({reason})")
    if not mem.get("page_order"):
        print("   (no application page was filled)")


def fill_pages(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, entries, notes, watch=False,
               debug_path=None, relogin=None, auto_advance=False):
    """Page after page until the Review page (see _fill_pages). If the run stops before Review, a failure
    snapshot is saved under reports/snapshots and TASK_DRAFT.md is written (no code is ever changed)."""
    mem = {}
    answers, cost, review = _fill_pages(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, entries,
                                        notes, watch, debug_path, relogin, auto_advance, mem)
    if not review and not mem.get("snapped_stop"):
        reason = next((x for x in reversed(notes) if not x.startswith("continued your draft")), "") or \
            "stopped before the Review page"
        _snapshot(page, posting, here, step_title(page) or "page", reason, mem, debug_path)
    return answers, cost, review


def _fill_pages(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, entries, notes, watch=False,
                debug_path=None, relogin=None, auto_advance=False, mem=None):
    """Page after page until the Review page. Returns (answers, cost, reached_review).

    Per page: pass 1 and 2 fill (each pass re-reads the page up to 3 times, for fields that appear late), then
    Save and Continue. If Workday still shows errors on pass 3, it pauses and lists the fields for Ali to fix.

    auto_advance: no pause after each page; Save and Continue is clicked by itself (the same guarded button), but it
    STOPS and waits for Ali (saying why) at the Review page (always the end), a required field left for him, an
    unfamiliar page, a captcha / lockout / unusual-activity / sign-in problem, a Save and Continue that fails or
    doesn't change the page, the same page twice in a row, and a disability signature/date or "I certify" box.
    Enter (wait_for_ali -> True) = "I handled it, carry on"; s = stop. A full summary of all pages is printed at
    the stop."""
    page.set_default_timeout(STEP_TIMEOUT_MS)  # no click/type/wait can hang the run
    mem = {} if mem is None else mem
    mem.update({"tries": {}, "actions": {}, "gave_up": set(), "decided": {}, "options": {}, "added": set(),
                "prefilled": {}, "uploaded": set(), "p": p, "debug": debug_path, "page_keys": {}, "page_order": []})
    entries = dict(entries, education=one_education(entries, p))  # one education entry: your college
    cost, passes, relogins, first = 0.0, {}, 0, True
    tag = f"#{posting['id']}"
    moved_from = None  # auto-advance: the page Save and Continue just left (same page again = a loop)

    def stop_for_ali(why, ask):
        """auto-advance: print why, save a failure snapshot, and wait. True = Ali handled it and ApplyMe carries on."""
        print(f"\n   AUTO-ADVANCE PAUSED: {why}")
        _snapshot(page, posting, here, step_title(page) or "page", why, mem, debug_path)
        if wait_for_ali(f"{tag}: {ask} Press Enter to carry on, or type s to stop here."):
            return True
        mem["snapped_stop"] = True
        notes.append(f"stopped: {why}")
        _print_full_summary(mem, why)
        return False

    for _ in range(30):  # ~6 pages x up to 3 passes, plus sign-ins; each page is capped separately
        s = settle(page)
        if auto_advance:
            bad = _trouble(page)
            if bad:
                if stop_for_ali(f"the page shows '{bad}' (captcha / lockout / sign-in problem): ApplyMe never "
                                f"gets past these", "Sort it out in the tab yourself."):
                    continue
                return _answers(mem, notes), cost, False
        if s != "form":  # a sign-in / account / verify page is never read or filled as an application page
            if auto_advance and s == "other":
                if stop_for_ali("this page isn't a Workday application page ApplyMe can recognise",
                                "Look at the tab and move it to the next application page yourself."):
                    continue
                return _answers(mem, notes), cost, False
            if relogins >= 2 or relogin is None:
                notes.append(f"Workday keeps showing a '{s}' page instead of the application: finish it yourself")
                if auto_advance:
                    _print_full_summary(mem, f"Workday keeps showing a '{s}' page (sign-in problem)")
                break
            relogins += 1
            if not relogin():
                notes.append(f"not signed in: finish signing in, then run: python applyme.py open 1 --id {posting['id']}")
                if auto_advance:
                    _print_full_summary(mem, "sign-in problem: not signed in")
                break
            continue
        title = step_title(page) or "(page with no title)"
        step = re.search(r"step (\d+) of \d+", title, re.I)
        if first and step and int(step.group(1)) > 1:  # a draft: Workday opened it where you left off
            notes.append(f"continued your draft from '{title}': the pages before it were already saved and "
                         f"weren't redone")
        first = False
        if re.search(r"\breview\b", title, re.I) or page.locator(", ".join(
                f'{AID(a)}:has-text("Submit")' for a in NEXT_AIDS)).count():
            notes.append("stopped on the Review page: read everything, then click Submit yourself")
            if auto_advance:
                _print_full_summary(mem, "reached the Review page (final stop): read everything, then click Submit "
                                         "yourself")
            return _answers(mem, notes), cost, True
        if auto_advance:
            if not KNOWN_PAGE_RE.search(title):
                if stop_for_ali(f"unfamiliar page '{title}': ApplyMe doesn't know this kind of page",
                                "Fill it and click Save and Continue yourself."):
                    moved_from = None
                    continue
                return _answers(mem, notes), cost, False
            if moved_from == title:
                moved_from = None
                if stop_for_ali(f"'{title}' appeared again right after Save and Continue (a loop)",
                                "Check the page and fix what Workday asks for."):
                    continue
                return _answers(mem, notes), cost, False
        passes[title] = passes.get(title, 0) + 1
        if passes[title] > MAX_PAGE_PASSES:
            notes.append(f"'{title}' still had errors after your fixes: finish it yourself")
            if auto_advance:
                _print_full_summary(mem, f"'{title}' still had errors after your fixes")
            break
        if title not in mem["page_order"]:
            mem["page_order"].append(title)
        if passes[title] < MAX_PAGE_PASSES:
            cost += _do_pass(con, cfg, here, page, posting, p, ask_fn, entries, resume_path, title, notes,
                             debug_path, mem)
            if auto_advance:
                _print_page_summary(mem, title)
                missing, certify = _page_state(page, mem, title)
                if missing and _refill(page, mem, resume_path, notes):
                    missing, certify = _page_state(page, mem, title)  # some had an answer: tried once more
                if missing:
                    for label, reason in missing:
                        print(f"   left for you (required): '{label}' ({reason})")
                    if not stop_for_ali(f"{len(missing)} required field(s) on '{title}' are left for you",
                                        "Fill them in the tab (ApplyMe then clicks Save and Continue)."):
                        return _answers(mem, notes), cost, False
                elif certify:
                    if not stop_for_ali(f"'{title}' has a signature/date or 'I certify' box ApplyMe never fills: "
                                        + ", ".join(f"'{c}'" for c in certify),
                                        "Fill/tick those yourself (ApplyMe then clicks Save and Continue)."):
                        return _answers(mem, notes), cost, False
            elif watch and not wait_for_ali(f"{tag} page '{title}' is filled (pass {passes[title]}). Look it over; "
                                            f"press Enter to Save and Continue."):
                notes.append(f"stopped on '{title}' at your request")
                break
        else:  # 3rd time on a failing page: no more filling, tell Ali exactly which fields
            fix = fields_to_fix(page, mem)
            print(f"\n   '{title}' is still failing after {MAX_PAGE_PASSES - 1} passes. Please fix these by hand:")
            for line in fix or ["(no field is marked; read the red message at the top of the page)"]:
                print(f"     - {line}")
            if not wait_for_ali(f"{tag}: fix those fields in the tab, then press Enter (ApplyMe clicks Save and "
                                f"Continue once). Type s to stop here."):
                notes.append(f"stopped on '{title}' at your request")
                if auto_advance:
                    _print_full_summary(mem, f"stopped on '{title}' at your request")
                break
        result = save_and_continue(page, debug_path)
        if result == "missing":
            notes.append(f"no Save and Continue button found on '{title}': continue yourself")
            if auto_advance:
                _print_full_summary(mem, f"no Save and Continue button found on '{title}'")
            break
        if result == "refused":
            notes.append(f"the button on '{title}' isn't Save and Continue (the guard refused it): continue yourself")
            if auto_advance:
                _print_full_summary(mem, f"the button on '{title}' isn't Save and Continue (the guard refused it)")
            break
        if result == "stuck":
            print(f"\n   Save and Continue on '{title}' didn't move the page after {MAX_SAVE_CLICKS} tries "
                  f"(each a different way of clicking).")
            print(f"   Workday says: {workday_messages(page, p) or '(no message on the page)'}")
            if not wait_for_ali(f"{tag}: click Save and Continue yourself in the tab (fix anything Workday asks "
                                f"for first), then press Enter. Type s to stop here."):
                notes.append(f"stopped on '{title}' at your request (Save and Continue didn't respond)")
                if auto_advance:
                    _print_full_summary(mem, f"Save and Continue on '{title}' didn't change the page")
                break
        elif result == "errors":
            notes.append(f"'{title}' pass {passes[title]}: Workday still wants: " + ", ".join(fields_to_fix(page, mem)))
            if auto_advance:
                print(f"   Workday says: {workday_messages(page, p) or '(no message on the page)'}")
                if not stop_for_ali(f"Save and Continue on '{title}' failed: Workday still wants: "
                                    + (", ".join(fields_to_fix(page, mem)) or "(see the red message)"),
                                    "Fix those fields in the tab."):
                    return _answers(mem, notes), cost, False
        elif result == "moved":
            moved_from = title
    else:
        if auto_advance:
            _print_full_summary(mem, "too many steps without reaching the Review page")
    return _answers(mem, notes), cost, False


# ------------------------------------------------------------------ Save and Continue
MAX_SAVE_CLICKS = 3
NEXT_AIDS = ("bottom-navigation-next-button", "pageFooterNextButton")
NEXT_TEXT = re.compile(r"^\s*(save\s*(and|&)\s*continue|next|continue)\s*$", re.I)

# What the page looks like right now (no field values): step, address, error texts, and whether any error is new
# (Workday redraws its error messages when it re-checks the page, even when the text is the same).
SIG_JS = r"""
(mark) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const errs = [...document.querySelectorAll('[data-automation-id="errorMessage"], [data-automation-id="errorBanner"], [role="alert"]')].filter(vis);
  let fresh = 0;
  for (const e of errs) { if (!e.__applymeSeen) fresh++; if (mark) e.__applymeSeen = 1; }
  const step = document.querySelector('[data-automation-id="progressBarActiveStep"]');
  return {url: location.pathname + location.hash, step: step ? step.innerText : '', errs: errs.length, fresh: fresh,
          busy: !!document.querySelector('[data-automation-id="loadingSpinner"], [role="progressbar"]:not([aria-valuenow])')};
}
"""


def next_button(page):
    """The form's own Save and Continue button: Workday's footer button by its automation id, else a button whose
    whole text is Save and Continue / Next / Continue outside the page header. Last match = the footer one."""
    for aid in NEXT_AIDS:
        loc = page.locator(AID(aid)).filter(visible=True)
        if loc.count():
            return loc.last
    loc = page.locator("button:not(header button)").filter(has_text=NEXT_TEXT).filter(visible=True)
    return loc.last if loc.count() else None


def _sig(page, mark=False):
    try:
        return page.evaluate(SIG_JS, mark)
    except Exception:  # the page is navigating: that counts as a change
        return None


def _responded(page, before, wait_s=8):
    """Did Workday react to the click? 'moved' (new step/page), 'errors' (it re-checked the page and shows errors),
    or None (nothing happened)."""
    end = time.time() + wait_s
    while time.time() < end:
        page.wait_for_timeout(500)
        now = _sig(page)
        if now is None or now["url"] != before["url"] or now["step"] != before["step"]:
            return "moved"
        if now["busy"]:
            continue
        if now["fresh"] or now["errs"] != before["errs"]:
            return "errors"
    return None


def click_verified(page, btn, what, debug_path, before_fn, changed_fn):
    """Click a page's own button and check that the page changed. Up to 3 tries, each a different way: the click
    layer Workday puts right next to that button (never the header's), a normal click on the button, then a
    forced click or the button's own click(). The guard checks the button's text before every try.
    Returns changed_fn's result ('moved', 'errors'...), 'stuck' or 'refused'."""
    try:
        guard.check(guard.element_text(btn), "nav")
    except GuardError:
        return "refused"
    overlay = btn.locator('xpath=../*[@data-automation-id="click_filter"]')
    ways = ([("overlay", overlay.first, "click"), ("button", btn, "click")] if overlay.count() else
            [("button", btn, "click"), ("button-force", btn, "force")]) + [("button-js", btn, "js")]
    for name, target, how in ways[:MAX_SAVE_CLICKS]:
        before = before_fn()
        try:
            btn.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            safe_click(target, "nav", how=how, timeout=5000)
        except GuardError:
            return "refused"
        except Exception:  # e.g. another layer is on top of the button: try the next way
            r = None
        else:
            r = changed_fn(before) if before else "moved"
        if debug_path:  # which button and way of clicking: no values
            with open(debug_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"click": what, "way": name, "result": r or "no change"}) + "\n")
        if r:
            return r
    return "stuck"


def save_and_continue(page, debug_path=None):
    """Click the form's own Save and Continue (Submit is always refused). Returns 'moved', 'errors', 'stuck',
    'missing' or 'refused'."""
    btn = next_button(page)
    if btn is None:
        return "missing"
    result = click_verified(page, btn, "Save and Continue", debug_path, lambda: _sig(page, mark=True),
                            lambda before: _responded(page, before))
    if result == "moved":
        settle(page)
    return result


# ------------------------------------------------------------------ the Apply step (new or draft application)
APPLY_TEXT = re.compile(r"^\s*(apply|apply now|apply for this job|start (your )?application|"
                        r"continue (your )?application|resume (your )?application)\s*$", re.I)
DRAFT_TEXT = re.compile(r"continue|resume", re.I)
APPLY_BTN_SEL = ('button:not(header button), a[role="button"]:not(header a), a[data-automation-id]:not(header a), '
                 '[role="dialog"] button')

PAGE_KEY_JS = r"""
() => [location.pathname + location.search + location.hash,
       [...document.querySelectorAll('button, a[role=button], [data-automation-id=progressBarActiveStep]')]
         .filter(e => e.getBoundingClientRect().width > 0).map(e => (e.innerText || '').trim().slice(0, 40)).join('|')]
"""


def apply_button(page):
    """The job page's (or its pop-up's) own Apply button: Workday's adventureButton, else a button whose whole
    text is Apply / Start Your Application / Continue Your Application / Resume Application. A draft
    (Continue/Resume) wins over starting a new application."""
    found = []
    for loc in (page.locator(AID("adventureButton")).filter(visible=True),
                page.locator(APPLY_BTN_SEL).filter(has_text=APPLY_TEXT).filter(visible=True)):
        for i in range(loc.count()):
            el = loc.nth(i)
            if APPLY_TEXT.match(" ".join(guard.element_text(el).split())):
                found.append(el)
    found.sort(key=lambda el: not DRAFT_TEXT.search(guard.element_text(el)))
    return found[0] if found else None


def _page_key(page):
    try:
        return page.evaluate(PAGE_KEY_JS)
    except Exception:
        return None


def _page_changed(page, before, wait_s=8):
    end = time.time() + wait_s
    while time.time() < end:
        page.wait_for_timeout(500)
        if _page_key(page) != before:
            return "moved"
    return None


def open_application(page, debug_path=None):
    """Job page -> Apply / Start / Continue Your Application -> Apply Manually (always, when offered; never
    'Autofill with Resume' or 'Use My Last Application': the guard refuses both). Stops at the sign-in page or
    the form. Returns (ok, notes, resumed)."""
    notes, resumed = [], False
    for _ in range(4):
        s = settle(page, timeout=15)
        if s == "apply_choice":
            btn, what = page.locator(AID("applyManually")).filter(visible=True).first, "Apply Manually"
        elif s in ("job", "other"):
            btn = apply_button(page)
            if btn is None:
                if s == "other":
                    return True, notes, resumed  # not a job page (e.g. a security check): handled by sign-in
                return False, notes + ["no Apply button on the job page (the posting may be closed)"], resumed
            what = " ".join(guard.element_text(btn).split())
        else:  # sign-in, create account or the form itself
            return True, notes, resumed
        r = click_verified(page, btn, what, debug_path, lambda: _page_key(page),
                           lambda before: _page_changed(page, before))
        if r == "refused":
            return False, notes + [f"the guard refused to click '{what}': continue yourself"], resumed
        if r == "stuck":
            return False, notes + [f"clicking '{what}' didn't change the page after {MAX_SAVE_CLICKS} tries: "
                                   f"click it yourself, then run the command again"], resumed
        if DRAFT_TEXT.search(what):
            resumed = True
            notes.append(f"you had a draft application: clicked '{what}' to continue it")
    return True, notes, resumed


def _redact(text, p):
    """Blank out anything that looks like your details (name, email, phone, address, long numbers)."""
    personal = [p.get(k) for k in ("name", "email", "phone", "links", "emergency_contact")] + \
        [(p.get("location") or {}).get(k) for k in ("street_address", "zip", "city")]
    secrets = [str(v) for v in _flat(personal) if isinstance(v, (str, int)) and len(str(v)) >= 3]
    for s in sorted(secrets, key=len, reverse=True):
        text = text.replace(s, "…")
    text = re.sub(r"\S+@\S+", "…", text)
    return re.sub(r"\d[\d\s().-]{3,}\d", "…", text)


def workday_messages(page, p):
    """Workday's own error/alert text on the page, with anything that looks like your details blanked out."""
    return _redact(errors_text(page), p or {})


def _safe_reason(a, p):
    """Why a field was left for you, without any value: the problem, or the note cut before anything it wanted."""
    r = a.get("problem") or a.get("note") or "needs your answer"
    if re.search(r"Claude could not answer|not covered by your profile|not answered \(dry run\)|unclear field", r):
        r = "question not recognized"
    r = re.split(r";\s*ApplyMe stopped|\(wanted|: fill it yourself \(", r)[0].strip(" ;:")
    return _redact(r, p or {})[:140] or "needs your answer"


def _report_left(mem):
    """At the end of each page pass: one line per field left for you, with its reason (never a value).
    Each field is reported once."""
    done = mem.setdefault("reported", set())
    for key, a in mem["decided"].items():
        if a.get("ask") and key not in done:
            done.add(key)
            if a.get("per_box_reported"):
                continue  # one line per unticked box was already printed
            label = _short(str(a.get("label") or key).split(": ", 1)[-1], 50)
            print(f"   left for you: '{label}' ({_safe_reason(a, mem.get('p'))})")


def _flat(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _flat(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _flat(v)
    else:
        yield x


def _answers(mem, notes):
    if mem["prefilled"]:
        notes.append("already had a value, so ApplyMe didn't touch them (check them): "
                     + ", ".join(sorted(set(mem["prefilled"].values()))[:20]))
    return list(mem["decided"].values())


def fields_to_fix(page, mem):
    """Field labels (never values) that Workday marks as wrong or that are required and still empty."""
    out = []
    try:
        qs = page.evaluate(READ_JS)
    except Exception:
        qs = []
    for q in qs:
        why = ("marked as an error" if q["invalid"] else "required and empty" if q["required"] and not q["has_value"]
               else None)
        if why:
            a = mem["decided"].get(q["key"])
            extra = f"; ApplyMe gave up: {a['problem']}" if a and a.get("problem") else ""  # reason, never a value
            out.append(f"{q['label'] or q['aid']} ({why}{extra})")
    return out


def _wait_cloudflare(page, posting, wait_for_ali):
    for _ in range(20):  # Cloudflare's "Just a moment" check usually clears by itself in a real browser
        if browser.blocker(page) != "captcha":
            return True
        time.sleep(1)
    return wait_for_ali(f"#{posting['id']}: the page shows a security check. Please complete it yourself in that tab.")


# When a page shows no fields: what IS on it, as names and counts only (never text or values), so the next fix can
# target the real markup.
STRUCTURE_JS = r"""
() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const count = (sel, attr) => { const m = {}; for (const e of document.querySelectorAll(sel)) if (vis(e)) {
      const k = e.getAttribute(attr).replace(/[0-9a-f]{8,}/gi, '#'); m[k] = (m[k] || 0) + 1; }
    return Object.entries(m).sort((a, b) => b[1] - a[1]).slice(0, 40); };
  const chain = e => { const c = []; for (let p = e.parentElement; p && p !== document.body && c.length < 8; p = p.parentElement)
      c.push(p.tagName.toLowerCase() + (p.getAttribute('data-automation-id') ? '[aid=' + p.getAttribute('data-automation-id').replace(/[0-9a-f]{8,}/gi, '#') + ']' : '') +
             (p.hasAttribute('data-fkit-id') ? '[fkit]' : '') + (p.getAttribute('role') ? '[role=' + p.getAttribute('role') + ']' : ''));
    return c; };
  const btns = [...document.querySelectorAll('button[aria-haspopup="listbox"], [role="combobox"]')].filter(vis);
  return {automation_ids: count('[data-automation-id]', 'data-automation-id'),
          fkit_ids: count('[data-fkit-id]', 'data-fkit-id').length,
          list_buttons: btns.length, inputs: [...document.querySelectorAll('input:not([type=hidden]), textarea')].filter(vis).length,
          list_button_ancestors: btns.slice(0, 5).map(chain)};
}
"""


def _log_label(label):
    """A field's label for the debug file only when it's a short field name ("Degree", "Postal Code"); a longer
    label is a question, and question text is never logged (the field id identifies it)."""
    s = " ".join(str(label or "").split())
    return s if len(s) <= 30 else None


def _short(label, n=40):
    """A short version of a question for logs and the terminal (never the whole question text)."""
    s = " ".join(str(label or "").split())
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _do_pass(con, cfg, here, page, posting, p, ask_fn, entries, resume_path, title, notes, debug_path, mem):
    """One pass over a page: read -> fill only EMPTY fields -> re-read (up to 3 rounds). Returns the Claude cost."""
    cost = 0.0
    if re.search(r"experience", title, re.I) and title not in mem["added"]:
        mem["added"].add(title)
        try:
            add_sections(page, entries)
        except PWTimeout:
            notes.append("the Add button for work experience/education didn't respond: add the sections yourself")
    for rnd in range(1, MAX_ROUNDS + 1):
        qs = page.evaluate(READ_JS)
        if rnd == 1 and not qs:  # questions can load a moment after the page title: wait up to ~5 s for them
            for _ in range(10):
                page.wait_for_timeout(500)
                qs = page.evaluate(READ_JS)
                if qs:
                    break
        if debug_path:  # short labels, kinds and yes/no flags only: never values, never long question text
            with open(debug_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"step": title, "round": rnd, "fields": [
                    dict({k: q[k] for k in ("kind", "aid", "attr", "nth", "section", "required", "has_value", "invalid")},
                         label=_log_label(q["label"])) for q in qs]}) + "\n")
        if not qs and rnd == 1:
            print(f"   no fields found on '{title}': the page's layout (names only) was written to the debug file")
            notes.append(f"ApplyMe found no fields on '{title}': fill it yourself")
            if debug_path:
                try:
                    shape = page.evaluate(STRUCTURE_JS)
                except Exception as e:
                    shape = {"error": type(e).__name__}
                with open(debug_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"no_fields_on": title, "page_structure": shape}) + "\n")
        keys = mem.setdefault("page_keys", {}).setdefault(title, [])
        keys += [q["key"] for q in qs if q["key"] not in keys]
        for q in qs:  # remember what was already filled before ApplyMe touched it
            if q["has_value"] and q["key"] not in mem["decided"] and q["key"] not in mem["tries"]:
                mem["prefilled"][q["key"]] = q["label"] or q["aid"]
        todo = [q for q in qs if not q["has_value"] and q["key"] not in mem["gave_up"]
                and mem["tries"].get(q["key"], 0) < MAX_FIELD_TRIES
                and not (q["key"] in mem["decided"] and mem["decided"][q["key"]].get("idle"))]
        if not todo:
            break
        cost += _decide(con, cfg, here, page, posting, p, ask_fn, entries, title, notes,
                        [q for q in todo if q["key"] not in mem["decided"]], mem)
        acted = False
        for q in todo:
            a = mem["decided"][q["key"]]
            if a.get("idle"):
                _skip_log(mem, q, "left for you" if a.get("ask") else "no answer (left blank)")
                continue
            if has_value(page, q):  # it got a value meanwhile (Workday filled or copied it): leave it
                _skip_log(mem, q, "already showed a value when ApplyMe got to it")
                continue
            _try_field(page, q, a, mem, resume_path, notes)
            acted = True
        if not acted:
            break
    _report_left(mem)
    return cost


def _decide(con, cfg, here, page, posting, p, ask_fn, entries, title, notes, qs, mem):
    """Decide answers ONCE per field (so you're never asked the same thing twice). Returns the Claude cost."""
    if not qs:
        return 0.0
    for q in qs:
        if q["kind"] == "select":
            if q["key"] not in mem["options"]:
                try:
                    mem["options"][q["key"]] = read_select_options(page, q, mem)
                except LoopGuard:
                    mem["options"][q["key"]] = []
            q["options"] = mem["options"][q["key"]]
    rest = []
    signature_page = re.search(r"self.?identif|disabilit", title, re.I)
    cc305 = None  # the Voluntary Self-Identification of Disability form (CC-305): read the page once, if needed

    def keep(q, value, source, note="", guess=False, ask=False):
        mem["decided"][q["key"]] = {"key": q["key"], "label": f"{q['section']}: {q['label']}" if q["section"]
                                    else q["label"], "kind": q["kind"], "required": q["required"], "value": value,
                                    "source": source, "guess": guess, "ask": ask, "note": note,
                                    "idle": value in (None, "", [])}
    for q in qs:
        if q["kind"] == "file":
            if "cover" in q["label"].lower():
                keep(q, None, "left blank", "cover letter field: not filled (approve a letter first)")
            else:
                keep(q, "resume.pdf", "resume.pdf (unchanged)")
            continue
        r = resume_answer(q, entries, {}, p)
        if r is not None:
            keep(q, r["value"], "resume (word for word)" if not r.get("guess") else "resume", r["note"],
                 bool(r.get("guess")), r["value"] is None and q["required"])
            continue
        if signature_page and cc305 is None:
            cc305 = bool(CC305_RE.search(body_text(page) or ""))
        if cc305 and re.fullmatch(r"name|your name", engine.norm(q["label"])) and q["kind"] == "text":
            keep(q, f"{p['name']['first']} {p['name']['last']}", "profile (CC-305 name)",
                 "CC-305 disability form: your full name (you approved this): check it", guess=True)
            continue
        if cc305 and re.fullmatch(r"date|today s date|date signed", engine.norm(q["label"])):
            keep(q, date.today().strftime("%m/%d/%Y"), "today (CC-305 date)",
                 "CC-305 disability form: today's date: check it", guess=True)
            continue
        if cc305 and re.match(r"employee id", engine.norm(q["label"])):
            keep(q, None, "left blank", "CC-305 employee ID: left blank")
            continue
        if signature_page and re.search(r"^(name|your name|date|today'?s date|signature)", engine.norm(q["label"])):
            keep(q, None, "left for you", "signature (name/date) on the disability form: you sign it", ask=True)
            continue
        rest.append(q)
    planned, cost = engine.plan(con, cfg, here, rest, posting, posting["fit_note"], ask_fn)
    for a in planned:
        q = next(x for x in rest if x["key"] == a["key"])
        a["idle"] = a["value"] in (None, "", []) or (q["kind"] == "checkbox" and not str(a["value"]).lower()
                                                      .startswith(("y", "true", "i ")) and a["value"] is not True)
        mem["decided"][a["key"]] = a
        if mem.get("debug") and (q["kind"] == "checkbox" or a.get("source") == "consent rule"):
            action = "left for you" if a.get("ask") else "leave as is" if a["idle"] else \
                "tick" if q["kind"] == "checkbox" else "pick option"
            with open(mem["debug"], "a", encoding="utf-8") as f:
                f.write(json.dumps({"consent_decision": str(q["aid"])[:40], "kind": q["kind"], "rule": _rule_key(a),
                                    "action": action, "reason": _safe_reason(a, p) if a.get("ask") else None}) + "\n")
    return cost


def _try_field(page, q, a, mem, resume_path, notes):
    """Fill one EMPTY field: at most 2 tries in total (across all passes), each checked once afterwards. If
    Workday reformats the value (postal code, phone), that's fine: any value that stays counts."""
    if q["kind"] == "file":
        if q["key"] not in mem["uploaded"]:  # uploaded once, ever
            mem["uploaded"].add(q["key"])
            mem["tries"][q["key"]] = MAX_FIELD_TRIES
            box(page, q).locator("input[type=file]").first.set_input_files(str(resume_path))
            print(f"   uploaded resume: {resume_path}")
            notes.append(f"attached resume (unchanged): {resume_path}")
            page.wait_for_timeout(3000)
        return
    problem = None
    while mem["tries"].get(q["key"], 0) < MAX_FIELD_TRIES:
        mem["tries"][q["key"]] = mem["tries"].get(q["key"], 0) + 1
        try:
            problem = fill(page, q, a, mem)
        except (LoopGuard, FieldTimeout) as e:  # a timeout is not retried: leave it and move on
            problem = str(e)
            break
        except GuardError as e:
            problem = f"guard: {e}"
            break
        if problem in SCHOOL_FINAL:  # the whole search already ran (or the box misbehaves): never search again
            break
        if not problem:
            page.wait_for_timeout(500)
            if not box(page, q).count() or has_value(page, q):  # checked once: it stuck (maybe reformatted),
                return                                              # or the question hid itself once answered
            problem = "the field didn't keep the value"
    _close_list(page)
    mem["gave_up"].add(q["key"])
    wanted = a["value"]
    a.update(value=None, ask=True, idle=True, problem=problem,
             note=f"{problem}; ApplyMe stopped touching it: fill it yourself (wanted: {browser._show(wanted)})")
