"""Your skills list: ONLY what you wrote under `skills:` in profile.yaml (git-ignored), in three tiers:

  confirmed    from resume.pdf: claimed whenever a form asks
  built        built in ApplyMe: claimed too, but only if this repo really uses it (checked here, see EVIDENCE)
  in_progress  not finished: claimed only when a question names the item itself, and always flagged for double-check

Used for checkbox groups ("select all that apply": a box is checked only if its label, or one part of a grouped label
like "C, C#, C++", is on the list) and for text questions like "list your programming languages" or "which languages
do you speak" (comma-separated, confirmed + built only). No Claude call. `python applyme.py skills` prints the list."""
import functools
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# How a form may name one of YOUR skills (never adds a skill: only other spellings of the same one).
# "C, C#, C++" counts for C++ and "Java/JavaScript" for JavaScript through label_parts(); "Node" is NOT JavaScript.
ALIASES = {"JavaScript": ["JS", "ECMAScript"], "Raspberry Pi 4B": ["Raspberry Pi"], "Farsi": ["Persian"],
           "REST APIs": ["REST", "RESTful APIs"], "Anthropic API": ["Claude API"], "WebSocket": ["WebSockets"],
           "Socket.IO": ["SocketIO"], "macOS": ["Mac OS", "OS X"], "UNIX": ["Unix"]}

# Built skills: where this repo uses each one (file glob, pattern). A built skill without evidence is dropped.
EVIDENCE = {
    "SQL": ("db.py", r"CREATE TABLE|SELECT "),
    "SQLite": ("db.py", r"\bsqlite3\b"),
    "Playwright": ("autofill/*.py", r"\bplaywright\b"),
    "Git": (".gitignore", r"."),
    "GitHub": ("sources.py", r"github(usercontent)?\.com"),
    "REST APIs": ("fetch.py", r"requests\.(get|post)|api"),
    "Anthropic API": ("budget.py", r"\banthropic\b"),
    "YAML": ("applyme.py", r"\bimport yaml\b"),
    "Claude Code": ("CLAUDE.md", r"."),
    "Windows": ("autofill/accounts.py", r"\bkeyring\b|Credential Manager"),
}

# Skill names forms often use (yours or not): only used to recognise that a checkbox group is about skills.
KNOWN = ["Python", "C", "C++", "C#", "Java", "JavaScript", "TypeScript", "Go", "Rust", "Kotlin", "Swift", "Ruby",
         "PHP", "R", "Scala", "MATLAB", "Bash", "HTML", "CSS", "SQL", "HQL", "MySQL", "PostgreSQL", "Postgres",
         "MariaDB", "Oracle", "SQLite", "MongoDB", "Spark", "Hadoop", "React", "Node.js", "Angular", "Vue", "Django",
         "Flask", "Spring", "SpringBoot", "Spring Boot", ".NET", "Docker", "Kubernetes", "AWS", "Azure", "GCP", "Git",
         "Linux", "Excel", "Tableau", "Power BI", "Assembly", "Verilog", "VHDL", "Embedded C", "Arduino"]

TIERS = ("confirmed", "built", "in_progress")


def base(name):
    """'English (fluent)' -> 'English' (the level stays in text answers, not in matching)."""
    return re.sub(r"\s*\([^)]*\)", "", str(name)).strip()


def key(s):
    """How a skill and a part of a form label are compared: 'Node.js' = 'NodeJS'; C, C#, C++ stay apart;
    a plural 's' doesn't matter ('REST API' = 'REST APIs')."""
    k = re.sub(r"[\s.\-_]", "", str(s).lower())
    return k[:-1] if len(k) > 3 and k.endswith("s") and not k.endswith("ss") else k


def label_parts(label):
    """'C, C#, C++' -> ['C', 'C#', 'C++']; 'Java/JavaScript' -> ['Java', 'JavaScript']; 'SQL (MySQL)' -> both."""
    return [x.strip() for x in re.split(r"[,/&()|;]|\band\b|\bor\b", str(label)) if x.strip()]


@functools.lru_cache(maxsize=None)
def built_in_repo(name, root=ROOT):
    """True if this repo really uses the built skill `name` (see EVIDENCE)."""
    ev = EVIDENCE.get(name)
    if not ev:
        return False
    glob, rx = ev
    for f in Path(root).glob(glob):
        try:
            if re.search(rx, f.read_text(encoding="utf-8", errors="ignore")):
                return True
        except OSError:
            pass
    return False


def entries(p, root=ROOT):
    """[(name as you wrote it, tier, category)] from profile.yaml skills; built skills without evidence dropped."""
    sk = p.get("skills")
    if not isinstance(sk, dict):
        return []
    out = []
    for tier in TIERS:
        cats = sk.get(tier) or {}
        if not isinstance(cats, dict):
            continue
        for cat, names in cats.items():
            for n in names or []:
                if tier == "built" and not built_in_repo(str(n), root):
                    continue
                out.append((str(n), tier, str(cat)))
    return out


def dropped(p, root=ROOT):
    """Built skills in profile.yaml that this repo doesn't show (never used)."""
    built = (p.get("skills") or {}).get("built") or {}
    return [str(n) for names in built.values() for n in names or [] if not built_in_repo(str(n), root)]


def my_keys(p):
    """{match key: (name, tier)} for every skill on your list and its other spellings."""
    out = {}
    for name, tier, _ in entries(p):
        for k in [key(base(name))] + [key(a) for a in ALIASES.get(base(name), [])]:
            if k:
                out.setdefault(k, (base(name), tier))
    return out


def match(label, keys):
    """(name, tier) of the first part of a box label that is one of your skills, else None."""
    for part in label_parts(label) or [label]:
        hit = keys.get(key(part))
        if hit:
            return hit
    return keys.get(key(label))


# ---------------------------------------------------------------- text questions ("list your languages")
TEXT_SKIP = re.compile(r"\b(years?|how (many|long|much)|rate|rating|level|describe|explain|example|tell us|why|"
                       r"proficiency in each|certif\w*)\b", re.I)
TEXT_CATS = [  # (question pattern, (tier, category) pairs it lists)
    (re.compile(r"\blanguages? (do|can|that) you speak\b|\bspoken languages?\b|\blanguages? you speak\b|"
                r"\bspeak any (other )?languages?\b|\bwhat languages do you (know|speak)\b(?!.*program)", re.I),
     [("confirmed", "spoken_languages")]),
    (re.compile(r"\b(programming|coding|computer|software) languages?\b", re.I),
     [("confirmed", "languages"), ("built", "languages")]),
    (re.compile(r"\bframeworks?\b|\blibraries\b", re.I), [("confirmed", "frameworks_libraries")]),
    (re.compile(r"\btechnical skills\b|\btechnolog(y|ies)\b|\btech stack\b", re.I),
     [("confirmed", "languages"), ("built", "languages"), ("confirmed", "frameworks_libraries"),
      ("confirmed", "hardware_systems"), ("built", "tools")]),
    (re.compile(r"\b(developer|software|technical|programming|development) tools\b|"
                r"\btools (have you|you('ve| have)) (used|worked with)\b|\btools (are you|you are) familiar", re.I), [("built", "tools")]),
]
ASKS_FOR_LIST = re.compile(r"^\s*(please\s+)?(list|name|enter|provide|what|which)\b|\blist\b", re.I)


def text_answer(label, p):
    """Comma-separated answer for 'list your programming languages' / 'which languages do you speak' style text
    questions (confirmed + built only, never in_progress), else None."""
    if not ASKS_FOR_LIST.search(label or "") or TEXT_SKIP.search(label or ""):
        return None
    have = entries(p)
    for rx, wanted in TEXT_CATS:
        if rx.search(label):
            names = [n for n, tier, cat in have if (tier, cat) in wanted]
            if re.search(r"other than english", label, re.I):
                names = [n for n in names if base(n).lower() != "english"]
            names = list(dict.fromkeys(names))
            return ", ".join(names) if names else None
    return None


# ---------------------------------------------------------------- `python applyme.py skills`
def show(here=ROOT):
    import yaml
    path = Path(here) / "profile.yaml"
    p = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance((p or {}).get("skills"), dict):
        print("No skills list in profile.yaml yet (see profile.example.yaml for the layout).")
        return False
    have = entries(p, Path(here))
    titles = {"confirmed": "Confirmed (from resume.pdf, always claimed when a form asks)",
              "built": "Built in ApplyMe (checked against this repo, claimed when a form asks)",
              "in_progress": "In progress (claimed ONLY when a question names it, always flagged for you)"}
    for tier in TIERS:
        print(f"\n{titles[tier]}:")
        cats = {}
        for n, t, c in have:
            if t == tier:
                cats.setdefault(c, []).append(n)
        for c, names in cats.items():
            print(f"  {c.replace('_', ' ')}: {', '.join(names)}")
    gone = dropped(p, Path(here))
    if gone:
        print("\nDropped (built, but this repo doesn't use it): " + ", ".join(gone))
    else:
        print("\nEvery built skill was found in this repo; none dropped.")
    print("Never claimed: anything not listed above (e.g. Node, C, Java, R, Postgres, Spark, Scala, Kotlin).")
    return True
