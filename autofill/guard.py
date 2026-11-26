"""The submit guard. Every click the autofill makes goes through safe_click(), which refuses anything that could
submit an application. Hard rule 1: Ali clicks Submit himself.

Two kinds of clicks are allowed:
  nav    - moving through a form: only button texts on NAV_ALLOWED
  option - picking an answer (a Yes/No button, a dropdown item): only the exact option text we chose
Anything whose text matches DENIED is refused in both cases, whatever the button type.
The autofill never presses Enter in a field (Enter can submit a form); it only fills, selects, ticks and uploads.
The one exception is search_enter(): Enter inside a Workday dropdown's search box, to run that search, checked
on the focused element right before the key press.
"""
import re

DENIED = re.compile(r"\b(submit|submitting|send|finish|finalize|complete|confirm|done|sign and)\b", re.I)
NAV_ALLOWED = {"apply", "apply now", "apply for this job", "apply manually", "next", "continue", "save and continue",
               "add", "add another", "upload", "continue with google", "sign in with google", "log in with google",
               "login with google",
               # Phase 4b (Workday): account + cookie banner. Passwords come from Windows Credential Manager.
               "create account", "sign in", "accept cookies",
               # the Apply step on Workday job pages, for a new application or a saved draft
               "start your application", "start application", "continue your application", "continue application",
               "resume application", "resume your application"}


class GuardError(Exception):
    pass


def _norm(text):
    return " ".join((text or "").replace("→", " ").replace("&", " and ").split()).strip(" .:*>").lower()


def check(text, purpose, chosen=None):
    """Raise GuardError if this click is not allowed. Pure function (tested in tests/test_guard.py)."""
    t = _norm(text)
    if DENIED.search(t):
        raise GuardError(f'refused to click "{text.strip()}" (could submit the application)')
    if purpose == "nav":
        if t not in NAV_ALLOWED:
            raise GuardError(f'refused to click "{text.strip()}" (not on the allowed list)')
    elif purpose == "dropdown":  # opening a dropdown list (its shown text is the current choice or "Select One")
        pass
    elif purpose == "option":
        if chosen is None or t != _norm(chosen):
            raise GuardError(f'refused to click "{text.strip()}" (not the chosen answer "{chosen}")')
    else:
        raise GuardError(f"unknown click purpose {purpose!r}")


# Enter is allowed in exactly one place: the search box of a Workday dropdown/prompt (School or University,
# Field of Study, How Did You Hear, Skills...), where Enter only runs the search. Checked on the FOCUSED element
# right before the key press. Returns '' when allowed, else the reason.
SEARCH_ENTER_JS = r"""
(target) => {
  const el = document.activeElement;
  if (!el || el !== target) return 'the search box is not the focused element';
  if (el.tagName !== 'INPUT') return 'the focused element is not a text box';
  if (!['', 'text', 'search'].includes((el.getAttribute('type') || '').toLowerCase())) return 'not a search box';
  const prompt = el.closest('[data-automation-id="multiselectInputContainer"], [data-uxi-widget-type="selectinput"], ' +
                             '[role="listbox"], [data-automation-id="searchBox"]');
  const searchy = el.getAttribute('data-automation-id') === 'searchBox' || el.getAttribute('role') === 'combobox' ||
                  el.getAttribute('aria-haspopup') === 'listbox' || el.getAttribute('data-uxi-widget-type') === 'selectinput';
  if (!prompt && !searchy) return 'not a dropdown search box';
  const field = el.closest('[data-automation-id^="formField-"]') || el.parentElement;
  const near = [...field.querySelectorAll('button, [role=button], input[type=submit]')]
    .map(b => (b.innerText || b.value || b.getAttribute('aria-label') || '').trim());
  if (near.some(t => /\b(submit|send|finish|finalize|complete|confirm|done)\b/i.test(t))) return 'a submit-like button is in that field';
  if (el.form && el.form.querySelector('[type=submit]')) return 'the box is inside a form with a submit button';
  return '';
}
"""


def check_search_enter(locator):
    """Raise GuardError unless the focused element is this dropdown search box."""
    try:
        reason = locator.evaluate(SEARCH_ENTER_JS, timeout=5000)
    except Exception:
        reason = "could not check the focused element"
    if reason:
        raise GuardError(f"refused to press Enter ({reason})")


def search_enter(page, locator):
    """Press Enter to run a dropdown's search, only after check_search_enter passes."""
    check_search_enter(locator)
    page.keyboard.press("Enter")


# Space / ArrowDown are allowed ONLY on a focused dropdown BUTTON (they just open its list). Never Enter.
DROPDOWN_KEYS = ("Space", "ArrowDown")
DROPDOWN_KEY_JS = r"""
(target) => {
  const el = document.activeElement;
  if (!el || el !== target) return 'the dropdown is not the focused element';
  if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable) return 'the focused element is a text box';
  const dropdown = el.getAttribute('aria-haspopup') === 'listbox' || el.getAttribute('role') === 'combobox';
  if (!dropdown) return 'the focused element is not a dropdown button';
  if (el.closest('form') && el.type === 'submit') return 'it could submit a form';  // a key on it would submit
  return '';
}
"""


def press_dropdown_key(locator, key):
    """Press Space or ArrowDown on a dropdown button to open its list, after checking the focused element IS that
    dropdown button (not a text box, not a submit button). Enter is never allowed here."""
    if key not in DROPDOWN_KEYS:
        raise GuardError(f"refused to press {key} on a dropdown (only Space or ArrowDown)")
    check(element_text(locator), "dropdown")
    try:
        reason = locator.evaluate(DROPDOWN_KEY_JS, timeout=5000)
    except Exception:
        reason = "could not check the focused element"
    if reason:
        raise GuardError(f"refused to press {key} ({reason})")
    locator.press(key, timeout=5000)


def element_text(locator):
    for get in (lambda: locator.inner_text(timeout=2000), lambda: locator.get_attribute("aria-label"),
                lambda: locator.get_attribute("value")):
        try:
            t = get()
        except Exception:
            t = None
        if t and t.strip():
            return t
    return ""


def safe_click(locator, purpose, chosen=None, how="click", timeout=None):
    """The text check always runs first, whatever the way of clicking:
    how='click' a normal mouse click, 'force' a mouse click without waiting for the page to settle, 'js' the element's own click() (when an invisible layer swallows the mouse)."""
    check(element_text(locator), purpose, chosen)
    if how == "js":
        locator.evaluate("e => e.click()")
    elif how == "force":
        locator.click(force=True, timeout=timeout or 5000)
    else:
        locator.click(timeout=timeout) if timeout else locator.click()


# Checkbox groups ("select all that apply"). Space is allowed ONLY while a checkbox inside such a group (2+
# checkboxes in one question) has focus: never on a text box, a button, Submit, or a lone "I certify" / "I agree"
# box. Clicks may only land on a checkbox's own parts (the box, its label text, its small square or its wrapper).
CERTIFY = re.compile(r"\b(i certify|certif(y|ied|ication)|attest\w*|i agree|i accept|true and (accurate|correct|complete)"
                     r"|acknowledg\w*|signature|sign)\b", re.I)
# A single CONSENT box (terms, privacy, updates) may be ticked too, but never one that certifies a fact.
CERT_ONLY = re.compile(r"\b(i certify|certif(y|ied|ies|ication)|attest\w*|true and (accurate|correct|complete)|"
                       r"accurate and complete|signature|e-?sign\w*|under penalty|i confirm)\b", re.I)
CHECKBOX_SPACE_JS = r"""
(target, single) => {
  const el = document.activeElement;
  if (!el || el !== target) return 'the checkbox is not the focused element';
  const type = (el.getAttribute('type') || '').toLowerCase();
  const isBox = (el.tagName === 'INPUT' && type === 'checkbox') || el.getAttribute('role') === 'checkbox';
  if (!isBox) {
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable) return 'the focused element is a text box';
    if (el.tagName === 'BUTTON' || el.getAttribute('role') === 'button' || type === 'submit') return 'the focused element is a button';
    return 'the focused element is not a checkbox';
  }
  const group = el.closest('fieldset, [role=group], [data-automation-id^="formField-"], [data-fkit-id], [data-applyme-q]');
  const n = group ? group.querySelectorAll('input[type=checkbox], [role=checkbox]').length : 0;
  if (n < 2 && !single) return 'not in a "select all that apply" group';
  return '';
}
"""
CHECKBOX_PART_JS = r"""
(t) => {
  const bad = 'button, a[href], [role=button], [role=link], input[type=submit], input[type=button], input[type=text], ' +
              'input[type=email], input[type=tel], input[type=search], input:not([type]), textarea, select';
  if (t.matches(bad) || t.querySelector(bad)) return 'it is (or holds) a button, link or text box';
  const boxes = t.matches('input[type=checkbox], [role=checkbox]') ? 1 : t.querySelectorAll('input[type=checkbox], [role=checkbox]').length;
  if (boxes > 1) return 'it holds more than one checkbox';
  return '';
}
"""


def check_checkbox_label(label, consent=False):
    """A box in a "select all that apply" group may be ticked only if its label is not Submit-like and not a
    certification / agreement. consent=True (a single consent box the consent rule chose): agreement wording is
    fine (ticking a box never submits), but a box that certifies a fact is still refused."""
    t = _norm(label)
    if consent:
        if CERT_ONLY.search(t):
            raise GuardError(f'refused to tick "{label.strip()}" (it certifies a fact: that one is yours)')
        return
    if DENIED.search(t) or CERTIFY.search(t):
        raise GuardError(f'refused to tick "{label.strip()}" (submit-like or a certification/agreement box)')


def click_checkbox_part(locator, label, how="click", timeout=2000, consent=False):
    """Click a checkbox, its label text, its small square or its wrapper (how='click' or 'force'), after checking
    the box's label and that the target is only that checkbox's part (no button, link or text box in it)."""
    check_checkbox_label(label, consent)
    reason = locator.evaluate(CHECKBOX_PART_JS, timeout=5000)
    if reason:
        raise GuardError(f"refused to click for checkbox ({reason})")
    locator.click(force=(how == "force"), timeout=timeout)


def press_checkbox_space(page, locator, label, consent=False):
    """Press Space on a FOCUSED checkbox in a "select all that apply" group (or, consent=True, on that single
    consent box), after checking it. Never Enter, never on a text box or button."""
    check_checkbox_label(label, consent)
    try:
        reason = locator.evaluate(CHECKBOX_SPACE_JS, consent, timeout=5000)
    except Exception:
        reason = "could not check the focused element"
    if reason:
        raise GuardError(f"refused to press Space ({reason})")
    page.keyboard.press("Space")


# ---------------------------------------------------------------- the ONE password-reset exception (Ali, Nov 2026)
# On a Workday SIGN-IN page ApplyMe may click the "Forgot your password?" link (found by meaning), and on the
# resulting RESET page it may click the single reset button even though Workday labels it "Submit" or "Send" -
# but ONLY when every check below passes on the page itself. Anywhere else Submit/Send/Finish/Confirm stay refused.
FORGOT_LINK_RE = re.compile(r"^(forgot(ten)? (your |my )?password|reset (your |my )?password|"
                            r"trouble (signing|logging) in|can'?t (sign|log) in|need help signing in)\??$", re.I)
RESET_BUTTON_RE = re.compile(r"^(submit|send|reset|reset password|send (reset )?(link|email)|email me( a link)?)$",
                             re.I)
APP_CONTENT = ('[data-automation-id="progressBarActiveStep"], [data-automation-id="pageFooterNextButton"], '
               '[data-automation-id="bottom-navigation-next-button"], [data-automation-id="applyManually"], '
               '[data-automation-id="adventureButton"], [data-automation-id="jobPostingHeader"], '
               '[data-automation-id^="formField-"]')
# The forgot link sits on Workday's SIGN-IN page, which always shows the job title and application header, so the
# "no application content" check is NOT used for the link (it is for the reset button below). Instead the page must
# be a sign-in page (an email field, a password field and a Sign In control) and the link must be the ONLY control
# whose text or accessible name means forgot/reset password.
FORGOT_PAGE_JS = r"""
(target, src) => {
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; };
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().replace(/^[ .:*>]+|[ .:*>]+$/g, '').toLowerCase();
  const name = e => norm(e.innerText || e.value || e.getAttribute('aria-label') || e.getAttribute('title'));
  const email = [...document.querySelectorAll('input')].some(i => vis(i) && ((i.getAttribute('type') || '').toLowerCase() === 'email' ||
                  /email/i.test((i.getAttribute('data-automation-id') || '') + ' ' + (i.getAttribute('name') || '') + ' ' +
                                (i.getAttribute('autocomplete') || ''))));
  const password = [...document.querySelectorAll('input[type=password]')].some(vis);
  const signIn = [...document.querySelectorAll('button, [role=button], input[type=submit], [data-automation-id="signInSubmitButton"]')]
                   .some(b => vis(b) && (b.getAttribute('data-automation-id') === 'signInSubmitButton' || /^(sign|log) ?in$/.test(name(b))));
  if (!email || !password || !signIn) return 'not a Workday sign-in page (email, password and Sign In are all required)';
  const forgot = new RegExp(src, 'i');
  const means = e => [e.innerText, e.getAttribute('aria-label'), e.getAttribute('title')].some(x => forgot.test(norm(x)));
  const links = [...document.querySelectorAll('a, button, [role=button], [role=link]')].filter(e => vis(e) && means(e));
  if (links.length !== 1 || links[0] !== target) return 'it is not the only forgot-password link on the page';
  if ((target.type || '').toLowerCase() === 'submit') return 'it is a submit button';
  return '';
}
"""
RESET_PAGE_JS = r"""
(target, [APP]) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; };
  // 1. clearly a password-reset page: a reset / forgot-password heading, or Workday's reset address
  const heads = [...document.querySelectorAll('h1, h2, h3, h4, [role=heading], legend, [data-automation-id*="Title" i]')]
                  .filter(vis).map(e => clean(e.innerText));
  const resetHeading = heads.some(h => /\b(forgot(ten)?|reset)\b.{0,20}\bpassword\b|\bpassword reset\b/i.test(h));
  const resetUrl = /myworkday(jobs|site)?\.com$/i.test(location.hostname) &&
                   /(forgot|reset)[-_]?password|passwordreset/i.test(location.pathname + location.hash);
  if (!resetHeading && !resetUrl) return 'not a password reset page';
  // 2. no application content at all
  if (document.querySelectorAll(APP).length) return 'the page has application content';  // even hidden ones
  if ([...document.querySelectorAll('button, a, [role=button]')].some(b => vis(b) && /^\s*apply\b/i.test(clean(b.innerText))))
    return 'the page has an Apply button';
  // 3. exactly one input, and it is an email field
  const inputs = [...document.querySelectorAll('input, textarea, select')].filter(e => vis(e) &&
                   !['hidden', 'submit', 'button', 'reset', 'image'].includes((e.getAttribute('type') || '').toLowerCase()));
  if (inputs.length !== 1) return `the page has ${inputs.length} inputs (exactly one email field is required)`;
  const i = inputs[0], t = (i.getAttribute('type') || '').toLowerCase();
  const isEmail = i.tagName === 'INPUT' && (t === 'email' || /email/i.test((i.getAttribute('data-automation-id') || '') + ' ' +
                  (i.getAttribute('name') || '') + ' ' + (i.getAttribute('autocomplete') || '') + ' ' + (i.getAttribute('aria-label') || '')));
  if (!isEmail) return 'the only input is not an email field';
  // 4. the target is the ONLY submit-style control on the page
  const SUBMITTY = /^(submit|send|reset|reset password|send (reset )?(link|email)|email me( a link)?|continue|next|confirm|finish|done|ok|save)$/i;
  const controls = [...document.querySelectorAll('button, input[type=submit], input[type=button], [role=button], a')]
                     .filter(b => vis(b) && (SUBMITTY.test(clean(b.innerText || b.value)) || (b.type || '').toLowerCase() === 'submit'));
  if (controls.length !== 1 || controls[0] !== target) return 'the reset button is not the only submit-style control';
  return '';
}
"""


def click_forgot_password(locator):
    """Click "Forgot your password?" (or the same thing in other words) on a Workday sign-in page. Refused if the
    text means anything else or is Submit-like, if the page lacks an email field, a password field or a Sign In
    control, or if more than one control means forgot/reset password. (The sign-in page shows the job: that's fine.)"""
    text = element_text(locator)
    names = [text] + [locator.get_attribute(a, timeout=2000) or "" for a in ("aria-label", "title")]  # accessible name
    if not any(FORGOT_LINK_RE.match(_norm(n)) for n in names) or any(DENIED.search(_norm(n)) for n in names):
        raise GuardError(f'refused to click "{text.strip()}" (not a forgot-password link)')
    try:
        reason = locator.evaluate(FORGOT_PAGE_JS, FORGOT_LINK_RE.pattern, timeout=5000)
    except Exception:
        reason = "could not check the page"
    if reason:
        raise GuardError(f'refused to click "{text.strip()}" ({reason})')
    locator.click(timeout=5000)


def click_reset_submit(locator):
    """The ONE exception to "never Submit": the single reset button on a Workday password-reset page (one email
    field, no application content, a reset heading or reset address, no other submit-style control)."""
    text = element_text(locator)
    if not RESET_BUTTON_RE.match(_norm(text)):
        raise GuardError(f'refused to click "{text.strip()}" (not a password-reset button)')
    try:
        reason = locator.evaluate(RESET_PAGE_JS, [APP_CONTENT], timeout=5000)
    except Exception:
        reason = "could not check the page"
    if reason:
        raise GuardError(f'refused to click "{text.strip()}" ({reason})')
    locator.click(timeout=5000)
