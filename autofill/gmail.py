"""Gmail (IMAP, read-only) for Workday account emails: the "verify your email" link, so Ali never has to click it.

- Login: Ali's Gmail address (profile.yaml email) + a Google APP PASSWORD, stored ONLY in Windows Credential Manager
  (same keyring vault as the company passwords) as "applyme-gmail". Set once with `python applyme.py gmail set`
  (hidden prompt). Never written to a file, log, report or the repo, never printed, never sent to Claude.
- Narrow: the SEARCH runs on Gmail's side and only asks for emails from a Workday / careers sender, or whose subject
  says verify / confirm / activate / reset / password, received today; of those, only the ones from the last
  15 minutes are opened. No other email is ever fetched, read, summarized, logged or printed.
- Read-only: the inbox is opened read-only and bodies are fetched with BODY.PEEK (nothing is marked as read).
  Nothing is ever sent, deleted, moved, flagged or marked.
- A link is used only if it points at the company's own Workday site (same host, or the same Workday tenant on
  myworkdayjobs.com / myworkday.com). Anything else is refused and Ali is told.
- Log lines: found yes/no, sender domain, link domain. Never subjects, bodies, addresses or links themselves.
"""
import email
import html
import imaplib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from urllib.parse import urlsplit

import budget

SERVICE = "applyme-gmail"
HOST = "imap.gmail.com"
WINDOW_MIN = 15          # only emails from the last 15 minutes
WAIT_S = 120             # poll for up to ~2 minutes
POLL_S = 10
SENDERS = ("workday", "careers")                       # myworkday.com, workday.com, careers@company...
SUBJECT_WORDS = ("verify", "confirm", "activate", "reset", "password")
LINK_PATH = {"verify": re.compile(r"verif|activat|confirm", re.I), "reset": re.compile(r"reset|password", re.I)}
WORKDAY_DOMAINS = ("myworkdayjobs.com", "myworkday.com", "myworkdaysite.com")
_used_links = set()      # a link is opened once per run


class GmailError(Exception):
    pass


def _keyring():
    import keyring
    return keyring


def app_password(address):
    """The Gmail app password from Credential Manager (memory only; registered so it can never reach Claude)."""
    if not address:
        return None
    try:
        pw = _keyring().get_password(SERVICE, address)
    except Exception:
        return None
    if pw:
        budget.SECRETS.add(pw)
    return pw


def configured(address):
    return bool(app_password(address))


def _connect(address, factory=None):
    pw = app_password(address)
    if not pw:
        raise GmailError("Gmail isn't set up (run: python applyme.py gmail set)")
    try:
        m = (factory or imaplib.IMAP4_SSL)(HOST)
        m.login(address, pw)
    except Exception:
        raise GmailError("could not sign in to Gmail (check the app password: python applyme.py gmail set)") from None
    typ, _ = m.select("INBOX", readonly=True)  # read-only: nothing can be changed or marked
    if typ != "OK":
        raise GmailError("could not open the Gmail inbox")
    return m


def _or(terms):
    expr = terms[-1]
    for t in reversed(terms[:-1]):
        expr = f"OR {t} {expr}"
    return expr


def tenant(company_host):
    """'aptiv.wd5.myworkdayjobs.com' -> 'aptiv' (Workday sends this company's emails from aptiv@myworkday.com)."""
    return (company_host or "").lower().split(".")[0]


def _criteria(now, window_min=WINDOW_MIN, company_host=None):
    """Server-side search: received since (now - window) AND (Workday/careers sender OR subject keyword).
    company_host (the 24-hour look-back): ALSO only from this company's Workday sender, so other companies'
    emails are never fetched."""
    since = (now - timedelta(minutes=window_min)).strftime("%d-%b-%Y")
    expr = _or([f'FROM "{s}"' for s in SENDERS] + [f'SUBJECT "{w}"' for w in SUBJECT_WORDS])
    if company_host:
        expr = f'FROM "{tenant(company_host)}" ' + _or(['FROM "workday"'] + [f'SUBJECT "{w}"' for w in SUBJECT_WORDS])
    return f"SINCE {since} {expr}"


def _internal_date(m, uid):
    typ, data = m.uid("FETCH", uid, "(INTERNALDATE)")
    raw = b" ".join(x if isinstance(x, bytes) else b" ".join(y for y in x if isinstance(y, bytes))
                    for x in data or [] if x)
    mt = re.search(rb'INTERNALDATE "([^"]+)"', raw)
    if not mt:
        return None
    return datetime.strptime(mt.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")


def _body(m, uid):
    typ, data = m.uid("FETCH", uid, "(BODY.PEEK[])")  # PEEK: never marks it as read
    for part in data or []:
        if isinstance(part, tuple) and len(part) > 1:
            return email.message_from_bytes(part[1])
    return None


def _texts(msg):
    out = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            try:
                out.append(part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace"))
            except Exception:
                pass
    return out


def link_ok(link, company_host):
    """The link must be on the company's own Workday site: the same host, or the same tenant on a Workday domain."""
    h = (urlsplit(link).hostname or "").lower()
    ch = (company_host or "").lower()
    if urlsplit(link).scheme != "https" or not h:
        return False
    if h == ch:
        return True
    on_workday = any(h == d or h.endswith("." + d) for d in WORKDAY_DOMAINS)
    return on_workday and h.split(".")[0] == ch.split(".")[0]


def _domain(addr_or_host):
    s = addr_or_host.rsplit("@", 1)[-1].lower()
    parts = s.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else s


def find_link(address, company_host, kind="verify", now=None, factory=None, window_min=WINDOW_MIN,
              company_only=False):
    """One look in the inbox. Returns (link or None, info). info = {found, sender_domain, link_domain, refused}.
    window_min: how far back (15 minutes normally; 24 hours, company_only, for an account made earlier)."""
    now = now or datetime.now(timezone.utc)
    info = {"found": False, "sender_domain": None, "link_domain": None, "refused": False}
    m = _connect(address, factory)
    try:
        typ, data = m.uid("SEARCH", None, _criteria(now, window_min, company_host if company_only else None))
        uids = (data[0] or b"").split() if data else []
        for uid in reversed(uids):  # newest first
            when = _internal_date(m, uid)
            if not when or now - when > timedelta(minutes=window_min):
                continue  # older than the window: never opened
            msg = _body(m, uid)
            if msg is None:
                continue
            info.update(found=True, sender_domain=_domain(parseaddr(msg.get("From", ""))[1]))
            links = []
            for t in _texts(msg):
                links += [html.unescape(x).rstrip(".,);]") for x in re.findall(r'https?://[^\s"\'<>]+', t)]
            wanted = [x for x in links if LINK_PATH[kind].search(urlsplit(x).path + "?" + urlsplit(x).query)]
            good = [x for x in wanted if link_ok(x, company_host) and x not in _used_links]
            if good:
                info["link_domain"] = (urlsplit(good[0]).hostname or "").lower()
                return good[0], info
            if wanted:  # a matching email whose link is NOT on the company's Workday site: refuse, tell Ali
                info.update(refused=True, link_domain=(urlsplit(wanted[0]).hostname or "").lower())
                return None, info
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return None, info


def wait_for_link(address, company_host, kind="verify", wait_s=None, poll_s=POLL_S, factory=None,
                  sleep=time.sleep, debug_path=None, window_min=WINDOW_MIN, company_only=False):
    """Poll Gmail for up to ~2 minutes. Returns (link or None, reason). Logs found/sender domain/link domain only."""
    wait_s = WAIT_S if wait_s is None else wait_s
    end = time.time() + wait_s
    info, reason = {}, ""
    while True:
        try:
            link, info = find_link(address, company_host, kind, factory=factory, window_min=window_min,
                                   company_only=company_only)
        except GmailError as e:
            link, reason = None, str(e)
            break
        if link or info.get("refused"):
            break
        if time.time() + poll_s > end:
            break
        sleep(poll_s)
    if info.get("refused"):
        reason = (f"the {kind} email's link goes to {info['link_domain']}, not this company's Workday site: "
                  f"ApplyMe didn't click it")
    elif not link and not reason:
        reason = (f"no {kind} email from this company in the last {window_min // 60} hours" if window_min >= 60
                  else f"no {kind} email arrived within {max(1, wait_s // 60)} minutes")
    if debug_path:
        with open(debug_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"gmail": kind, "found": bool(info.get("found")), "sender_domain":
                                info.get("sender_domain"), "link_domain": info.get("link_domain"),
                                "used": bool(link), "lookback_min": window_min, "company_only": company_only,
                                "problem": reason or None}) + "\n")
    if link:
        _used_links.add(link)
    return link, reason


# ---------------------------------------------------------------- `python applyme.py gmail set | status`
def cmd_set(address, factory=None, getpass_fn=None):
    """Ask for the app password once (hidden), save it ONLY to Windows Credential Manager, then test the sign-in
    (it opens the inbox read-only and reads nothing)."""
    import getpass
    if not address:
        print("Put your Gmail address in profile.yaml (email:) first.")
        return False
    print(f"Gmail app password for {address} (Google Account > Security > 2-Step Verification > App passwords).\n"
          "Paste it and press Enter. Typing is hidden. Empty = cancel.")
    try:
        pw = (getpass_fn or getpass.getpass)("  App password: ").replace(" ", "")
    except (EOFError, KeyboardInterrupt):
        pw = ""
    if not pw:
        print("Cancelled. Nothing saved.")
        return False
    budget.SECRETS.add(pw)
    kr = _keyring()
    kr.set_password(SERVICE, address, pw)
    if kr.get_password(SERVICE, address) != pw:
        print("Windows Credential Manager did not keep it. Try again.")
        return False
    print(f'Saved in Windows Credential Manager as "{SERVICE}".')
    return cmd_status(address, factory)


def cmd_status(address, factory=None):
    if not configured(address):
        print("Gmail: not set up (run: python applyme.py gmail set).")
        return False
    try:
        m = _connect(address, factory)
        m.logout()
    except GmailError as e:
        print(f"Gmail: {e}")
        return False
    print("Gmail: signed in OK (read-only; no email was read).")
    return True

