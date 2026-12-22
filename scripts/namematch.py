"""Match scheme names from AMC files / AMFI risk data to AMFI NAV scheme names.

AMC portfolio files name a scheme once ("HDFC Value Fund"), while AMFI's NAV
file lists each plan and option ("HDFC Value Fund - Growth Option - Direct Plan").
We strip plan/option words, normalise spelling, and pick the closest scheme of
the same fund house. Anything below the score threshold is left unmatched and
reported, never guessed.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

PLAN_WORDS = r"""
 regular|direct|plan|plans|option|options|growth|idcw|dividend|payout|reinvestment|reinvest|
 bonus|cumulative|daily|weekly|fortnightly|monthly|quarterly|half[- ]?yearly|annual|yearly|retail|institutional|
 super|premium|sweep|transfer|of|capital|withdrawal|income|distribution|cum|scheme|the|an|a|open|ended|
 erstwhile|formerly|known|as|earlier|renamed|series|segregated|portfolio|main
"""
PLAN_RE = re.compile(r"\b(?:" + PLAN_WORDS.replace("\n", "").replace(" ", "") + r")\b", re.I)
SYNONYMS = [
    (r"^\s*[a-z]{1,3}\d{1,4}\s*[-:]\s*", ""),                       # "IB01-Groww Large Cap Fund"
    (r"\bdividend yield\b", "divyield"), (r"\bdividend(?= (opportunit|leader|aristocrat|quality|point))", "divd"),
    (r"\bchildren\W?s\b", "children"), (r"\badvt\b", "adv"), (r"\bbbp\b", ""),
    (r"\bfund of funds?\b", "fof"),
    # AMFI renamed the debt categories in 2026; some files still use the old words
    (r"\blow duration\b", "ultra short to short term"), (r"\bultra short(?: duration)?(?! (?:to|term))\b", "ultra short term"),
    (r"\bmedium to long duration\b", "medium to long term"), (r"\b(short|medium|long) duration\b", r"\1 term"),
    (r"\bdynamic (bond|debt)\b", "dynamic term"), (r"\b(floater|floating rate)\b", "floating interest rates"),
    (r"\b(bluechip|blue chip)\b", "large cap"),
    (r"\b(largecap)\b", "large cap"), (r"\b(midcap)\b", "mid cap"), (r"\b(smallcap)\b", "small cap"),
    (r"\b(multicap)\b", "multi cap"), (r"\b(flexicap)\b", "flexi cap"),
    (r"\btax saver\b", "elss"), (r"\btax saving\b", "elss"), (r"\btax relief\b", "elss"),
    (r"\bbal(anced)? adv(antage)?\b", "balanced advantage"),
    (r"\bpsu\b", "psu"), (r"&", " and "), (r"\betf\b", "etf"),
    (r"\bopp(s|ortunities|ortunity)?\b", "opportunities"),
    (r"\bmgmt\b", "management"), (r"\bltd\b", "limited"), (r"\bpru\b", "prudential"),
    (r"\bmf\b", ""), (r"\bmutual fund\b", ""), (r"\bfund\b", ""),
]


def amc_stem(amc: str) -> str:
    s = re.sub(r"\b(mutual fund|mf|asset management|company|limited|ltd|amc)\b", " ", amc.lower())
    return re.sub(r"[^a-z0-9 ]", " ", s).split()[0] if s.strip() else ""


def norm(name: str, amc: str | None = None) -> str:
    s = name.lower().replace("\u2019", "'").replace("\u2018", "'")
    s = re.sub(r"\(.*?\)", " ", s)                         # (erstwhile ...), (G)
    s = re.sub(r"\[.*?\]", " ", s)
    for pat, rep in SYNONYMS:
        s = re.sub(pat, rep, s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = PLAN_RE.sub(" ", s)
    if amc:
        for w in re.sub(r"[^a-z0-9 ]", " ", amc.lower()).split():
            if w not in {"mutual", "fund", "india"}:
                s = re.sub(rf"\b{re.escape(w)}\b", " ", s)
    return " ".join(s.split())


# Words that separate one scheme from another. If they differ, it is a different scheme, however alike the rest is.
KEY_WORDS = set("large mid small micro multi flexi next equal ultra short medium long overnight liquid money constant "
                "momentum quality value alpha low volatility gold silver conservative moderate progressive aggressive "
                "balanced dynamic arbitrage savings credit corporate gilt sdl psu private passive active direct hybrid "
                "debt equity contra focused elss global overseas us nasdaq shariah growth asset sector".split())


def kind(name: str) -> str:
    n = name.lower()
    if re.search(r"\bfof\b|fund of funds?\b", n):
        return "fof"
    return "etf" if re.search(r"\betf\b|exchange traded", n) else "fund"


def same_scheme(name_a: str, name_b: str, na: str, nb: str) -> bool:
    """An ETF, a fund of funds and an index fund on the same index hold different things: never mix them."""
    ka, kb = kind(name_a), kind(name_b)
    if "etf" in (ka, kb) and ka != kb:
        return False
    if ka != kb and na.replace("fof", "").split() != nb.replace("fof", "").split():
        return False
    ta, tb = set(na.split()), set(nb.split())
    return not ((ta ^ tb) & KEY_WORDS) and ("index" in ta) == ("index" in tb)


def score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    ta, tb = set(a.split()), set(b.split())
    jac = len(ta & tb) / len(ta | tb)
    seq = SequenceMatcher(None, a, b).ratio()
    exact = 1.0 if a == b else 0.0
    # numbers (e.g. "nifty 50" vs "nifty next 50", "2027" target maturity) must agree
    na, nb = set(re.findall(r"\d+", a)), set(re.findall(r"\d+", b))
    num_pen = 0.35 if na != nb else 0.0
    return max(exact, 0.55 * jac + 0.45 * seq) - num_pen


def best_match(name: str, candidates: dict[str, str], amc: str | None = None, threshold: float = 0.72):
    """candidates: {key: scheme name}. Returns (key, score) or (None, best_score)."""
    n = norm(name, amc)
    best, bs, bn = None, 0.0, None
    second = 0.0
    for k, v in candidates.items():
        nv = norm(v, amc)
        sc = score(n, nv)
        if not same_scheme(name, v, n, nv):
            continue
        if sc > bs:
            if nv != bn:
                second = bs
            best, bs, bn = k, sc, nv
        elif sc > second and nv != bn:
            second = sc
    # reject ties between two different schemes (e.g. "Nifty 50 Index" vs "Nifty 50 ETF")
    if best is None or bs < threshold or (bs - second < 0.03 and bs < 0.98):
        return None, bs
    return best, bs
