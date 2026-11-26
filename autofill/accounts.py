"""Career-site accounts that ApplyMe creates for Ali (hard rule 5).

- One account per company site (host), e.g. generalmotors.wd5.myworkdayjobs.com.
- Each gets a new random password (Python `secrets`), never one Ali uses, never reused between sites.
- The password lives ONLY in Windows Credential Manager, labeled "ApplyMe - <company> (<host>)".
  The database table site_accounts records company / site / host / login email / dates, with no password column.
- Passwords are never printed (except `accounts show`, on request), logged, written to files (except
  `accounts export`, on request, with a warning) or sent to Claude (budget.SECRETS blocks that).
"""
import csv
import secrets
import string
from datetime import date
from pathlib import Path

import budget
import db

LOWER, UPPER, DIGITS, SYMBOLS = string.ascii_lowercase, string.ascii_uppercase, string.digits, "!@#$%*-_+=?"


def _keyring():
    import keyring
    return keyring


def label(company, host):
    return f"ApplyMe - {company} ({host})"


def new_password(length=20, avoid=()):
    """Random password with lower, upper, digit and symbol; starts with a letter (some sites require it)."""
    pool = LOWER + UPPER + DIGITS + SYMBOLS
    while True:
        chars = [secrets.choice(LOWER + UPPER)] + [secrets.choice(pool) for _ in range(length - 1)]
        pw = "".join(chars)
        if (any(c in LOWER for c in pw) and any(c in UPPER for c in pw) and any(c in DIGITS for c in pw)
                and any(c in SYMBOLS for c in pw) and pw not in avoid):
            return pw


def find(con, host):
    return con.execute("SELECT * FROM site_accounts WHERE host=?", (host,)).fetchone()


def password_for(row):
    """Read a password from Credential Manager (memory only) and register it so it can never reach Claude."""
    pw = _keyring().get_password(label(row["company"], row["host"]), row["login_email"])
    if pw:
        budget.SECRETS.add(pw)
    return pw


def _all_passwords(con):
    out = set()
    for r in con.execute("SELECT * FROM site_accounts"):
        try:
            pw = password_for(r)
        except Exception:
            pw = None
        if pw:
            out.add(pw)
    return out


def create(con, company, site, host, email, length=20):
    """Make and store the password for a new account. Returns the password (memory only)."""
    if find(con, host):
        raise ValueError(f"ApplyMe already has an account for {host}")
    pw = new_password(length, avoid=_all_passwords(con))
    kr = _keyring()
    kr.set_password(label(company, host), email, pw)
    if kr.get_password(label(company, host), email) != pw:  # read back before relying on it
        raise RuntimeError("Windows Credential Manager did not keep the password; account not created.")
    budget.SECRETS.add(pw)
    con.execute("INSERT INTO site_accounts(company, site, host, login_email, created) VALUES (?,?,?,?,?)",
                (company, site, host, email, db.now()))
    con.commit()
    return pw


def replace_password(con, host, length=20):
    """A NEW random password for an existing account (after Forgot Password), saved to Windows Credential Manager in
    place of the old one, under the same company label. Returns it (memory only, never printed)."""
    r = find(con, host)
    if not r:
        raise ValueError(f"no account recorded for {host}")
    pw = new_password(length, avoid=_all_passwords(con))
    kr = _keyring()
    kr.set_password(label(r["company"], host), r["login_email"], pw)
    if kr.get_password(label(r["company"], host), r["login_email"]) != pw:
        raise RuntimeError("Windows Credential Manager did not keep the new password.")
    budget.SECRETS.add(pw)
    touch(con, host)
    return pw


def forget(con, host):
    """Remove an account record + its stored password (used when the site never created the account)."""
    r = find(con, host)
    if not r:
        return
    try:
        _keyring().delete_password(label(r["company"], r["host"]), r["login_email"])
    except Exception:
        pass
    con.execute("DELETE FROM site_accounts WHERE host=?", (host,))
    con.commit()


def touch(con, host, verified=None):
    con.execute("UPDATE site_accounts SET last_used=? WHERE host=?", (db.now(), host))
    if verified is not None:
        con.execute("UPDATE site_accounts SET email_verified=? WHERE host=?", (int(verified), host))
    con.commit()


# ------------------------------------------------------------------ commands
def cmd_list(con):
    rows = con.execute("SELECT * FROM site_accounts ORDER BY company").fetchall()
    if not rows:
        print("No accounts yet. ApplyMe creates one the first time it applies on a company's Workday site.")
        return
    print(f"{len(rows)} account(s) created by ApplyMe (passwords are in Windows Credential Manager, not shown):\n")
    print(f"  {'company':26} {'site':9} {'login email':30} {'created':10} {'email verified':14} host")
    for r in rows:
        print(f"  {r['company'][:26]:26} {r['site']:9} {r['login_email'][:30]:30} {r['created'][:10]:10} "
              f"{'yes' if r['email_verified'] else 'not yet':14} {r['host']}")
    print('\nShow one password:  python applyme.py accounts show "<company>"')


def _match(con, company):
    rows = con.execute("SELECT * FROM site_accounts WHERE lower(company) LIKE ? OR lower(host) LIKE ?",
                       (f"%{company.lower()}%", f"%{company.lower()}%")).fetchall()
    if not rows:
        print(f"No account matches '{company}'. Run: python applyme.py accounts")
    elif len(rows) > 1:
        print(f"'{company}' matches {len(rows)} accounts; be more specific:")
        for r in rows:
            print(f"  {r['company']}  ({r['host']})")
        return None
    return rows[0] if rows else None


def cmd_show(con, company):
    r = _match(con, company)
    if not r:
        return
    try:
        ok = input(f"Print the password for {r['company']} ({r['host']}) on screen? (y/N): ").strip().lower()
    except EOFError:
        ok = ""
    if ok != "y":
        print("Not shown.")
        return
    pw = password_for(r)
    if not pw:
        print("Not found in Windows Credential Manager.")
        return
    print(f"\n  Login email: {r['login_email']}\n  Password:    {pw}\n")
    print("Type  cls  to clear the screen when you're done.")


def cmd_set(con, company):
    """Replace a saved password with one Ali types (hidden). Goes ONLY to Windows Credential Manager."""
    import getpass
    r = _match(con, company)
    if not r:
        return
    print(f"New password for {r['company']} ({r['host']}), login {r['login_email']}.\n"
          "Typing is hidden (nothing shows, not even dots). Press Enter on an empty line to cancel.")
    try:
        pw = getpass.getpass("  Password: ")
        if not pw:
            print("Cancelled. Nothing changed.")
            return
        if getpass.getpass("  Type it again: ") != pw:
            print("The two didn't match. Nothing changed.")
            return
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled. Nothing changed.")
        return
    kr = _keyring()
    kr.set_password(label(r["company"], r["host"]), r["login_email"], pw)  # replaces the old one
    if kr.get_password(label(r["company"], r["host"]), r["login_email"]) != pw:
        print("Windows Credential Manager did not keep it. Try again.")
        return
    budget.SECRETS.add(pw)
    touch(con, r["host"])
    print(f'Saved in Windows Credential Manager as "{label(r["company"], r["host"])}" (old password replaced).')


def cmd_export(con, here):
    rows = con.execute("SELECT * FROM site_accounts ORDER BY company").fetchall()
    if not rows:
        print("No accounts to export.")
        return
    path = Path(here) / f"accounts_export_{date.today()}.csv"
    try:
        ok = input(f"This writes ALL {len(rows)} passwords into a plain file:\n  {path}\n"
                   "Only do this to import them into a password manager. Continue? (y/N): ").strip().lower()
    except EOFError:
        ok = ""
    if ok != "y":
        print("Nothing written.")
        return
    with path.open("w", newline="", encoding="utf-8") as f:  # Chrome / Bitwarden / 1Password import format
        w = csv.writer(f)
        w.writerow(["name", "url", "username", "password", "note"])
        for r in rows:
            w.writerow([r["company"], f"https://{r['host']}/", r["login_email"], password_for(r) or "",
                        "created by ApplyMe"])
    print(f"\nWritten: {path}\n!!! Import it into your password manager now, then DELETE this file. !!!")
    try:
        input("Press Enter after importing to delete the file now (or Ctrl+C to keep it): ")
        path.unlink(missing_ok=True)
        print("Deleted.")
    except (EOFError, KeyboardInterrupt):
        print(f"\nKept. Delete it yourself soon: {path}")
