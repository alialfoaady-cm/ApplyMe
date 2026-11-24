"""Workday (Phase 4b). One tab per role:
  job page -> Apply -> Apply Manually -> sign in / create account -> each page: read, answer, fill,
  Save and Continue -> STOP on the Review page (the button there is Submit: Ali clicks it).

Every click goes through guard.safe_click. Enter is never pressed. Passwords come from / go to Windows Credential
Manager only (accounts.py) and are typed with fill(); errors from password typing are replaced with a fixed message.
Page structure is read from Workday's data-automation-id markers. A per-page diagnostic file (labels and field
types only, never values) is written to reports/wd_debug_<#>.jsonl to help fix new page layouts.
"""
import json
import re
import time
from urllib.parse import urlsplit

from autofill import accounts, browser, engine, guard, resume_entries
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
  if (boxes.length) return [...boxes].some(b => b.checked);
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
  const labelOf = r => { const l = r.id && document.querySelector(`label[for="${CSS.escape(r.id)}"]`); return clean(l ? l.innerText : r.value); };
  for (const c of document.querySelectorAll('[data-automation-id^="formField-"]')) {
    if (!vis(c)) continue;
    const aid = c.getAttribute('data-automation-id');
    seen[aid] = (seen[aid] || 0) + 1;                       // counted exactly like the Python locator does
    if (c.querySelector('input[type=password]')) continue;  // password fields are never read
    const lab = c.querySelector('label, legend');
    let label = clean(lab ? (lab.innerText || lab.textContent) : (c.getAttribute('aria-label') || ''));
    const required = /\*\s*$/.test(label) || !!c.querySelector('[aria-required="true"], [required]');
    label = clean(label.replace(/\*+\s*$/, ''));
    const q = {key: aid + '#' + seen[aid], aid, nth: seen[aid], label, required, section: sectionOf(c),
               options: [], kind: 'text', description: ''};
    if (c.querySelector('[data-automation-id^="dateSection"]')) q.kind = 'date';
    else if (widgetOf(c) === 'dropdown') q.kind = 'select';  // click to open a list, click an option: never typed in
    else if (c.querySelector('[data-uxi-widget-type="selectinput"], [data-automation-id="multiselectInputContainer"], [data-automation-id="searchBox"]')) q.kind = 'combo';
    else if (c.querySelector('button[aria-haspopup="listbox"]')) q.kind = 'select';
    else if (c.querySelector('input[type=radio]')) { q.kind = 'radio'; q.options = [...c.querySelectorAll('input[type=radio]')].map(labelOf); }
    else if (c.querySelectorAll('input[type=checkbox]').length > 1) { q.kind = 'multi'; q.options = [...c.querySelectorAll('input[type=checkbox]')].map(labelOf); }
    else if (c.querySelector('input[type=checkbox]')) {
      q.kind = 'checkbox';
      const l = labelOf(c.querySelector('input[type=checkbox]'));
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
    """The field's container, found fresh every time from its stable identity."""
    return page.locator(AID(q["aid"])).filter(visible=True).nth(q["nth"] - 1)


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
  const texts = opts.map(o => clean(o.innerText));
  const loading = !texts.length || texts.some(x => /^loading\b/i.test(x)) ||
                  !!list.querySelector('[data-automation-id="loadingSpinner"], [aria-busy="true"]') || list.getAttribute('aria-busy') === 'true';
  return {from, texts, chips, loading};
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
    while (not r["texts"] or r["loading"]) and time.time() < end:
        page.wait_for_timeout(250)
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
            f.write(json.dumps({"open_dropdown": q.get("label") or q["aid"], "field": q["aid"], "control": control,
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
SCHOOL_NOT_CLEARED = "the search box could not be emptied"
SCHOOL_BAD_TEXT = "the search box didn't hold exactly the typed search"
SCHOOL_FINAL = (SCHOOL_NOT_FOUND, FIELD_NOT_FOUND, DEGREE_NOT_FOUND, DROPDOWN_NO_MATCH, LIST_NOT_OPEN, SCHOOL_NOT_CLEARED,
                SCHOOL_BAD_TEXT)  # the whole list was already checked: never tried again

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


def _may_log_options(q):
    L = engine.norm(q.get("label", ""))
    return bool(LOG_OPTIONS_RE.search(L)) and not NO_LOG_RE.search(L)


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
    log = {"dropdown_outcome": q.get("label") or q["aid"], "field": q["aid"], "options_shown": 0, "matched": False,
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
    if _may_log_options(q):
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
        return DROPDOWN_NO_MATCH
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
    """Year-only box: the year. Month + year boxes: both (a missing month is left for Ali). Digits only, no Enter."""
    my = parse_date(value)
    if not my:
        return "could not read the date"
    month, year = my
    c = box(page, q)
    has_m, has_y = c.locator(AID("dateSectionMonth-input")).count(), c.locator(AID("dateSectionYear-input")).count()
    if not has_y:
        return "date field not found"
    if has_m and not month:
        return "this box needs a month too"
    _act(mem, q, "type date")
    if has_m:
        _type_segment(c, "Month", f"{month:02d}")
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
            _act(mem, q, "check")
            c.locator("input[type=checkbox]").first.check(force=True)
        elif k == "multi":
            wanted = {engine.norm(x) for x in (v if isinstance(v, list) else [v])}
            _act(mem, q, "check")
            for i in range(c.locator("input[type=checkbox]").count()):
                cb = c.locator("input[type=checkbox]").nth(i)
                if engine.norm(_label(cb)) in wanted:
                    cb.check(force=True)
    except (GuardError, LoopGuard):
        raise
    except PWTimeout:
        _close_list(page)
        raise FieldTimeout(f"timed out after {STEP_TIMEOUT_MS // 1000} s") from None
    except Exception as e:
        _close_list(page)
        return f"could not fill ({type(e).__name__})"
    return None


def _label(loc):
    return loc.evaluate("""e => { const l = e.id && document.querySelector(`label[for="${CSS.escape(e.id)}"]`);
                               return l ? l.innerText : (e.value || ''); }""")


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


def sign_in(page, con, cfg, here, posting, host, p, wait_for_ali, watch):
    """Returns (ok, notes). Looks at what Workday is showing (sign-in form, create-account form, 'verify your email',
    security check, application form) and handles it, until the application form appears. Every click is checked:
    if the page didn't change, it says why or tries another way of clicking. Pauses for email verification,
    security checks and sign-in errors; never solves them."""
    notes, tag, tries = [], f"#{posting['id']} {posting['company_name']}", 0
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
            ok, n = _create_account(page, con, cfg, posting, host, p, wait_for_ali)
            notes += n
            if not ok:
                return False, notes
            continue
        # s == "signin"
        if not row:
            if not _click_button(page, "createAccountLink", "Create Account"):
                return False, notes + ["no Create Account button found: sign in or create the account yourself"]
            continue
        pw = accounts.password_for(row)
        if not pw:
            return False, notes + ["account recorded but its password is missing from Windows Credential Manager"]
        if tries >= 3:
            if not wait_for_ali(f"{tag}: Sign In still hasn't gone through after 3 tries. Please sign in yourself in "
                                f"that tab (password: python applyme.py accounts show \"{row['company']}\"), then "
                                f"press Enter."):
                return False, notes
            tries = 0
            continue
        if not _type_login(page, row["login_email"], pw):
            notes.append("the password box didn't take the whole saved password")
        _click_button(page, "signInSubmitButton", "Sign In", skip=tries)  # each retry clicks a different way
        tries += 1
        if settle(page, leave="signin", timeout=20) != "signin":
            accounts.touch(con, host)
            notes.append(f"signed in with the saved {row['company']} account")
            continue
        err = errors_text(page)
        print(f"   Sign In attempt {tries}: still on the sign-in page" + (f'. Workday says: "{err}"' if err else ""))
        if VERIFY_RE.search(err) or re.search(r"not (been |yet )?(verified|activated)|unverified", err, re.I):
            if not wait_for_ali(f"{tag}: Workday says the email isn't verified yet. Click the link in the email "
                                f"Workday sent to {row['login_email']}, then press Enter (ApplyMe signs in again)."):
                return False, notes
            tries = 0
        elif LOCKED_RE.search(err) or BAD_LOGIN_RE.search(err):
            if not wait_for_ali(f"{tag}: Workday refused the sign-in (\"{err[:160]}\"). Please sign in yourself in "
                                f"that tab (password: python applyme.py accounts show \"{row['company']}\"), then "
                                f"press Enter."):
                return False, notes
    return settle(page) == "form", notes


def _create_account(page, con, cfg, posting, host, p, wait_for_ali):
    """Fill and send Workday's Create Account form. Returns (ok, notes)."""
    notes, tag, email = [], f"#{posting['id']} {posting['company_name']}", p.get("email")
    # The account terms/privacy box goes through the consent rules (a pure "I certify" box would pause instead).
    cb = page.locator(f'input{AID("createAccountCheckbox")}, input[type=checkbox]').filter(visible=True)
    if not cb.count():  # Workday sometimes hides the real checkbox under a styled one
        cb = page.locator(f'input{AID("createAccountCheckbox")}')
    if cb.count():
        text = cb.first.evaluate("e => (e.closest('div') || e).innerText || ''") or ""
        q = {"key": "acct", "label": " ".join(text.split())[:300] or "account terms", "kind": "checkbox",
             "options": [], "description": ""}
        r = engine.consent_answer(q, p)
        if not (r and str(r[0]).lower().startswith("y")):
            if not wait_for_ali(f"{tag}: the Create Account form has a box that isn't a privacy consent "
                                f"(\"{q['label'][:120]}\"). Tick it yourself if you agree, then press Enter."):
                return False, notes
        elif not cb.first.is_checked():
            cb.first.check(force=True)
            if not cb.first.is_checked():
                cb.first.click(force=True)
            notes.append(f"account form: ticked the privacy-consent box ({r[2]})")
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
              debug_path=None):
    """Returns (answers, notes, cost, reached_review)."""
    host = urlsplit(posting["url"]).netloc.lower()
    notes, cost = [], 0.0
    page.set_default_timeout(STEP_TIMEOUT_MS)  # every click/type/wait: 10 s at most (loading the job page: 60 s)
    page.goto(posting["url"], wait_until="domcontentloaded", timeout=60000)
    if not _wait_cloudflare(page, posting, wait_for_ali):
        return [], ["skipped: security check"], 0.0, False
    page.wait_for_timeout(2500)
    cookie = page.locator(f'{AID("legalNoticeAcceptButton")}:visible')
    if cookie.count():
        safe_click(cookie.first, "nav")  # "Accept Cookies" (privacy consent = Yes in your consent rules)
    ok, n, _resumed = open_application(page, debug_path)  # Apply / Start / Continue Your Application -> Manually
    notes += n
    if not ok:
        return [], notes, 0.0, False
    if not _wait_cloudflare(page, posting, wait_for_ali):
        return [], ["skipped: security check"], 0.0, False
    if dry_run:
        return [], ["dry run: stopped at the sign-in step"], 0.0, False

    ok, n = sign_in(page, con, cfg, here, posting, host, p, wait_for_ali, watch)
    notes += n
    if not ok:
        notes.append(f"not signed in: finish signing in, then run: python applyme.py open 1 --id {posting['id']}")
        return [], notes, cost, False
    entries, problems, c = resume_entries.get(con, cfg, here)
    cost += c
    notes += [f"resume entries: {x}" for x in problems]

    def relogin():
        ok, n = sign_in(page, con, cfg, here, posting, host, p, wait_for_ali, watch)
        notes.extend(n)
        return ok
    answers, c, review = fill_pages(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, entries,
                                    notes, watch=watch, debug_path=debug_path, relogin=relogin)
    return answers, notes, cost + c, review


def fill_pages(con, cfg, here, page, posting, p, ask_fn, wait_for_ali, resume_path, entries, notes, watch=False,
               debug_path=None, relogin=None):
    """Page after page until the Review page. Returns (answers, cost, reached_review).

    Per page: pass 1 and 2 fill (each pass re-reads the page up to 3 times, for fields that appear late), then
    Save and Continue. If Workday still shows errors on pass 3, it pauses and lists the fields for Ali to fix."""
    page.set_default_timeout(STEP_TIMEOUT_MS)  # no click/type/wait can hang the run
    mem = {"tries": {}, "actions": {}, "gave_up": set(), "decided": {}, "options": {}, "added": set(),
           "prefilled": {}, "uploaded": set(), "p": p, "debug": debug_path}
    entries = dict(entries, education=one_education(entries, p))  # one education entry: your college
    cost, passes, relogins, first = 0.0, {}, 0, True
    tag = f"#{posting['id']}"
    for _ in range(30):  # ~6 pages x up to 3 passes, plus sign-ins; each page is capped separately
        s = settle(page)
        if s != "form":  # a sign-in / account / verify page is never read or filled as an application page
            if relogins >= 2 or relogin is None:
                notes.append(f"Workday keeps showing a '{s}' page instead of the application: finish it yourself")
                break
            relogins += 1
            if not relogin():
                notes.append(f"not signed in: finish signing in, then run: python applyme.py open 1 --id {posting['id']}")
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
            return _answers(mem, notes), cost, True
        passes[title] = passes.get(title, 0) + 1
        if passes[title] > MAX_PAGE_PASSES:
            notes.append(f"'{title}' still had errors after your fixes: finish it yourself")
            break
        if passes[title] < MAX_PAGE_PASSES:
            cost += _do_pass(con, cfg, here, page, posting, p, ask_fn, entries, resume_path, title, notes,
                             debug_path, mem)
            if watch and not wait_for_ali(f"{tag} page '{title}' is filled (pass {passes[title]}). Look it over; "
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
                break
        result = save_and_continue(page, debug_path)
        if result == "missing":
            notes.append(f"no Save and Continue button found on '{title}': continue yourself")
            break
        if result == "refused":
            notes.append(f"the button on '{title}' isn't Save and Continue (the guard refused it): continue yourself")
            break
        if result == "stuck":
            print(f"\n   Save and Continue on '{title}' didn't move the page after {MAX_SAVE_CLICKS} tries "
                  f"(each a different way of clicking).")
            print(f"   Workday says: {workday_messages(page, p) or '(no message on the page)'}")
            if not wait_for_ali(f"{tag}: click Save and Continue yourself in the tab (fix anything Workday asks "
                                f"for first), then press Enter. Type s to stop here."):
                notes.append(f"stopped on '{title}' at your request (Save and Continue didn't respond)")
                break
        elif result == "errors":
            notes.append(f"'{title}' pass {passes[title]}: Workday still wants: " + ", ".join(fields_to_fix(page, mem)))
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
    r = re.split(r";\s*ApplyMe stopped|\(wanted|: fill it yourself \(", r)[0].strip(" ;:")
    return _redact(r, p or {})[:140] or "needs your answer"


def _report_left(mem):
    """At the end of each page pass: one line per field left for you, with its reason (never a value).
    Each field is reported once."""
    done = mem.setdefault("reported", set())
    for key, a in mem["decided"].items():
        if a.get("ask") and key not in done:
            done.add(key)
            label = str(a.get("label") or key).split(": ", 1)[-1][:60]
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
        if debug_path:  # labels, kinds and yes/no flags only: never values
            with open(debug_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"step": title, "round": rnd, "fields": [
                    {k: q[k] for k in ("label", "kind", "aid", "nth", "section", "required", "has_value", "invalid")}
                    for q in qs]}) + "\n")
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
                continue
            if has_value(page, q):  # it got a value meanwhile (Workday filled or copied it): leave it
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
