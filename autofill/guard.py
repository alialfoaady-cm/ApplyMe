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
