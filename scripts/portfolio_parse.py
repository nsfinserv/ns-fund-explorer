"""Read AMC monthly portfolio files (SEBI format) into one common shape.

SEBI asks every AMC to publish each scheme's month-end portfolio as a
spreadsheet. The layout differs a little between AMCs, but the table always
has the instrument name, ISIN, industry or rating, quantity, market value and
"% to net assets". This parser finds that table by its headings, so it works
for single-scheme files (HDFC, PPFAS), multi-sheet files (SBI) and zips of
files (ICICI, ABSL) without per-AMC code.

  python scripts/portfolio_parse.py <file-or-folder> [...]   -> prints a summary
  python scripts/portfolio_parse.py --all                    -> parses data/raw/portfolios and portfolios/inbox

Output per scheme:
  {"name", "date", "src", "rows": [[name, isin, sector_or_rating, qty, value_lakh, weight_pct, ytm_pct, cls], ...],
   "kv": {...AMC-reported figures found in the sheet...}, "sum": total weight}
"""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw" / "portfolios"
INBOX = ROOT / "portfolios" / "inbox"
STORE = ROOT / "data" / "store" / "portfolios"

PARSER = "v13"            # change this when the reader is improved: every saved file is then read again
EXCEL = (".xlsx", ".xlsm", ".xls", ".xlsb", ".ods")

# ------------------------------------------------------------------ reading cells

def sheets_of(data: bytes, name: str):
    """Yield (sheet_name, rows) for a spreadsheet given as bytes."""
    try:
        from python_calamine import CalamineWorkbook
        wb = CalamineWorkbook.from_filelike(io.BytesIO(data))
        for sn in wb.sheet_names:
            try:
                rows = wb.get_sheet_by_name(sn).to_python(skip_empty_area=False)
            except Exception:  # noqa: BLE001
                continue
            yield sn, rows
        return
    except ImportError:
        pass
    if name.lower().endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for ws in wb.worksheets:
            yield ws.title, [list(r) for r in ws.iter_rows(values_only=True)]
    elif name.lower().endswith(".xls"):
        import xlrd  # type: ignore
        wb = xlrd.open_workbook(file_contents=data)
        for sh in wb.sheets():
            yield sh.name, [sh.row_values(i) for i in range(sh.nrows)]


def files_in(path: Path):
    """Yield (display_name, bytes) for spreadsheets in a file, folder or zip (zips can nest)."""
    if path.is_dir():
        for p in sorted(path.rglob("*")):
            if p.is_file() and p.suffix.lower() in EXCEL + (".zip",):
                yield from files_in(p)
        return
    data = path.read_bytes()
    yield from _expand(path.name, data)


def _expand(name: str, data: bytes, depth: int = 0):
    if name.lower().endswith(".zip") or (data[:2] == b"PK" and not name.lower().endswith(EXCEL)):
        if depth > 2:
            return
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            return
        for info in z.infolist():
            if info.is_dir() or "__MACOSX" in info.filename:
                continue
            low = info.filename.lower()
            if low.endswith(EXCEL + (".zip",)):
                yield from _expand(f"{name}/{info.filename}", z.read(info), depth + 1)
        return
    if name.lower().endswith(EXCEL):
        yield name, data


# ------------------------------------------------------------------ helpers

def txt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\s+", " ", str(v)).strip()


def num(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("$", "").replace("₹", "").replace("^", "").replace("#", "")
    s = s.replace("(", "-").replace(")", "")
    neg_pct = s.endswith("%")
    s = s.rstrip("%").strip()
    if s in ("", "-", "NIL", "Nil", "nil", "NA", "N.A.", "--"):
        return None
    try:
        x = float(s)
    except ValueError:
        return None
    return x if not neg_pct else x  # a "%"-suffixed cell is already in percent


ISIN_RE = re.compile(r"^(IN[A-Z0-9]{10}|[A-Z]{2}[A-Z0-9]{9}\d)$")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def as_date(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, (int, float)) and 40000 < v < 60000:          # Excel serial
        return dt.date(1899, 12, 30) + dt.timedelta(days=int(v))
    s = txt(v).lower()
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?[\s\-/.,]*([a-z]{3,9})[\s\-/.,]*(\d{4})", s)
    if m and m.group(2)[:3] in MONTHS:
        try:
            return dt.date(int(m.group(3)), MONTHS[m.group(2)[:3]], int(m.group(1)))
        except ValueError:
            pass
    m = re.search(r"([a-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})", s)
    if m and m.group(1)[:3] in MONTHS:
        try:
            return dt.date(int(m.group(3)), MONTHS[m.group(1)[:3]], int(m.group(2)))
        except ValueError:
            pass
    m = re.search(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})", s)
    if m:
        try:
            return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            pass
    return None


# section words -> asset class
SECTIONS = [
    ("deriv", r"derivative|futures?\b|options?\b|interest rate swap|\birs\b"),
    ("arb", r"arbitrage|hedged"),
    ("feq", r"foreign|overseas|international|global|adr|gdr"),
    ("reit", r"\breits?\b|\binvits?\b|real estate investment|infrastructure investment trust"),
    ("mf", r"mutual fund units|units of mutual|exchange traded fund|\betf\b|fund units|investment funds|\bmf units"),
    ("gold", r"gold|silver|commodit"),
    ("cash", r"treps|tri-?party|reverse repo|\brepo\b|cblo|cash|net receivable|net current|current assets|margin|"
             r"call money|net payable|others? \(|corporate debt market development|cdmdf"),
    ("gsec", r"government securit|g-?sec|state development|\bsdl\b|treasury bill|t-?bill|sovereign|central government"),
    ("mm", r"money market|certificate of deposit|commercial paper|\bcd\b|\bcp\b"),
    ("debt", r"debt|bond|debenture|ncd|non convertible|securitis|pass through|ptc|zero coupon|fixed income|"
             r"privately placed"),
    ("eq", r"equity|shares|preference|warrants"),
]
SEC_RE = [(k, re.compile(p, re.I)) for k, p in SECTIONS]
STOP_RE = re.compile(r"^(grand[\s_]*total|total\s*net\s*assets|net\s*assets)\b", re.I)
SKIP_RE = re.compile(r"^(sub[\s-]*total|total\b|\(?[a-z]\)\s*(unlisted|listed)|nil$)", re.I)
SUBHEAD_RE = re.compile(r"^\(?[a-z0-9]{1,3}[).]\s*(listed|unlisted|privately|securiti[sz]ed|awaiting)|^(listed|unlisted)\b", re.I)
CASH_NAME_RE = re.compile(r"treps|tri-?party|reverse repo|\brepo\b|cblo|net receivable|net current asset|"
                          r"cash|margin|call money|net payable|current liabilit", re.I)

KV_PATTERNS = {
    "turnover": r"portfolio turnover(?! ratio \(excluding)",
    "turnover_ex": r"portfolio turnover ratio \(excluding",
    "avgmat": r"average maturity|residual maturity|weighted average maturity",
    "moddur": r"modified duration",
    "macdur": r"maca\w{3,6} duration",
    "ytm": r"(annuali[sz]ed )?(portfolio )?(yield to maturity|ytm)(?! ~)|portfolio yield",
    "sd": r"^standard deviation(?!.*bench)",
    "sharpe": r"^sharpe",
    "beta": r"^beta\b",
}
KV_RE = {k: re.compile(p, re.I) for k, p in KV_PATTERNS.items()}


def find_cols(row) -> dict | None:
    cells = [txt(c).lower() for c in row]
    col = {}
    for i, c in enumerate(cells):
        if not c:
            continue
        if "isin" in c and "isin" not in col:
            col["isin"] = i
        elif re.search(r"%\s*(to|of)\s*(the\s*)?(net\s*assets?|nav|aum|net asset value)|% to net|% of net|"
                       r"percentage (to|of) (net|nav|aum)|% to aum|% of aum|% to nav|% of nav|^%$", c) and "pct" not in col:
            col["pct"] = i
        elif re.search(r"name of (the )?(instrument|security|issuer)|^instrument|^security|^issuer|^company|"
                       r"^particulars|^name$|scrip", c) and "name" not in col:
            col["name"] = i
        elif re.search(r"industry|rating|sector", c) and "sec" not in col:
            col["sec"] = i
        elif re.search(r"quantity|no\.? of (shares|units)|^units$|^qty", c) and "qty" not in col:
            col["qty"] = i
        elif re.search(r"market\s*/?\s*fair value|market value|fair value|value \(rs|value \(₹|amount \(rs", c) and "val" not in col:
            col["val"] = i
        elif re.search(r"\bytm\b|yield to maturity|^yield", c) and "ytm" not in col:
            col["ytm"] = i
    if "pct" in col and ("isin" in col or "name" in col) and len(col) >= 3:
        if "name" not in col:
            # name column is usually just left of ISIN
            col["name"] = max(0, col["isin"] - 1)
        return col
    return None


def scheme_title(rows, start: int, end: int, sheet: str) -> tuple[str, dt.date | None]:
    """Find the scheme name and portfolio date in the rows above a table."""
    name, date = "", None
    for r in rows[max(0, start - 14): end]:
        cells = [c for c in r if txt(c)]
        for j, c in enumerate(cells):
            t = txt(c)
            tl = t.lower()
            if date is None and ("as on" in tl or "as at" in tl or "statement" in tl):
                date = as_date(t) or next((as_date(x) for x in cells[j + 1: j + 3] if as_date(x)), None)
            if not name and re.search(r"scheme\s*name|name of (the )?scheme", tl):
                rest = re.split(r"scheme\s*name\s*:?|name of (?:the )?scheme\s*:?", t, flags=re.I)[-1].strip(" :-")
                name = rest or (txt(cells[j + 1]) if j + 1 < len(cells) else "")
        if not name:
            for c in cells[:3]:
                t = txt(c)
                if re.search(r"\b(fund|etf|fof|plan|scheme)\b", t, re.I) and not re.search(
                        r"mutual fund$|^portfolio|statement|as on|asset management|^sr\.? ?no", t, re.I) and len(t) < 160:
                    name = t
                    break
    name = re.split(r"\s*\((?:an |a )?open[- ]ended|\s*\(an? ", name, flags=re.I)[0].strip(" :-")
    if not name:
        name = sheet
    return name, date


NOT_NAME = re.compile(r"investment manager|asset management|\(live schemes\)|riskometer|risk class|benchmark|scheme can take|"
                      r"^(back|sr|sl)\b|registered office|e-?mail|website|www\.|^mutual fund units|^units? of|^scheme code|"
                      r"inter scheme|call options|per the latest|risk of the scheme|^\s*[\w ]*mutual fund\s*$|^monthly portfolio|^portfolio statement|"
                      r"^(direct|regular) plan|as a percentage|market value of|suitable for|investors should", re.I)


def clean_title(t: str) -> str:
    """The scheme name out of a title cell that may also hold the description, the date or 'portfolio statement of'."""
    t = txt(t)
    m = re.search(r"(?:portfolio(?: statement)?|statement|disclosure)s?\s+(?:of|for|-|:)\s+(.+?)\s*(?:as (?:on|at|of)\b|for the (?:month|period)|$)", t, re.I)
    if m and re.search(r"fund|etf|fof|plan", m.group(1), re.I):
        t = m.group(1)
    t = re.sub(r"^\s*(?:total\s*:\s*)?(?:name of (?:the )?scheme|scheme(?: name)?)\s*[:\-]\s*", "", t, flags=re.I)
    t = re.split(r"\s*[\-\u2013(,:]*\s*\(?\s*\b(?:an?|the)?\s*open[\s-]*ended\b|\s*[\-\u2013(]+\s*an?\s+(?:equity|debt|hybrid|index|fund of)|"
                 r"\s*\(?\b(?:erstwhile|formerly|earlier known|previously)\b", t, flags=re.I)[0]
    t = re.split(r"\s+(?:portfolio )?as (?:on|at) ", t, flags=re.I)[0]
    return t.strip(" :-\u2013(.,")


def title_names(rows, start: int, h: int, sheet: str) -> list[str]:
    """Every cell above the table that could be the scheme's name, nearest to the top first."""
    out, said = [], set()
    for r in rows[start:h]:
        for c in [c for c in r if txt(c)][:4]:
            if not isinstance(c, str):
                continue
            t = clean_title(c)
            if 6 <= len(t) <= 130 and re.search(r"\b(fund|etf|fof|plan|yojana|bees|scheme)s?\b", t, re.I) and not NOT_NAME.search(t) and t not in out:
                out.append(t)
                if re.match(r"\s*(name of (the )?)?scheme( name)?\s*[:\-]", c, re.I):
                    said.add(t)
    if not out and rows:                                # an index fund whose title leaves out the word "fund"
        t = clean_title(next((txt(c) for c in rows[0] if txt(c)), ""))
        if 12 <= len(t) <= 90 and re.search(r"\bindex\b", t, re.I) and not NOT_NAME.search(t):
            out.append(t + " Fund")
    out.sort(key=lambda t: t not in said)               # a line that says "Scheme: ..." comes first
    return out[:5]


def index_names(sheets: list) -> dict[str, str]:
    """Many files start with an index: sheet code -> scheme name."""
    codes = {txt(sn).lower().strip() for sn, _ in sheets}
    out = {}
    for sn, rows in sheets[:3] + [x for x in sheets[3:] if re.search(r"index|scheme|list|summary", x[0], re.I) and len(x[1]) < 400]:
        found = {}
        for r in rows[:400]:
            cells = [txt(c) for c in r if txt(c)]
            code = next((c for c in cells if c.lower() in codes and len(c) <= 31), None)
            name = next((clean_title(c) for c in cells if c != code and len(c) > 8 and re.search(r"fund|etf|fof|plan|scheme", c, re.I)
                         and not NOT_NAME.search(c)), None)
            if code and name:
                found.setdefault(code.lower(), name)
        if len(found) >= 2:
            for k, v in found.items():
                out.setdefault(k, v)
    return out


def file_title(fname: str) -> str:
    """'Monthly HDFC Arbitrage Fund - 30 November 2026.xlsx' -> 'HDFC Arbitrage Fund'"""
    n = re.sub(r"\.(xlsx|xlsm|xlsb|xls)$", "", fname.split("/")[-1], flags=re.I)
    n = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n.replace("_", " "))
    n = re.sub(r"\b(in mf|monthly|portfolio|report|statement|disclosures?|of schemes?|as on|final|sebi)\b", " ", n, flags=re.I)
    n = re.sub(r"\b\d{1,2}(st|nd|rd|th)?\b[ -]*(?=(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))|"
               r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b[ ,-]*(\d{1,2}[ ,-]+)?(20)?\d{2}\b|\b\d{6,}\b|\b[0-9a-f]{10}\b", " ", n, flags=re.I)
    n = re.sub(r"\s+", " ", n).strip(" -.,")
    return n if re.search(r"fund|etf|fof", n, re.I) else ""


def fits(rows: list) -> bool:
    """A portfolio is only believed when its weights add up to about 100% of the fund."""
    pos = sum(x[5] for x in rows if (x[5] or 0) > 0)
    net = sum(x[5] or 0 for x in rows)
    plain = sum(x[5] or 0 for x in rows if x[7] != "deriv")
    owed = pos + sum(x[5] for x in rows if (x[5] or 0) < 0 and x[7] == "cash")       # futures sold are not part of the 100%
    return any(98.5 <= v <= 101.5 for v in (net, plain, pos, owed))


def subtotals(rows: list) -> set[int]:
    """Lines without ISIN and quantity whose weight is exactly the sum of the lines right below them."""
    found: set[int] = set()
    for i in range(len(rows) - 1, -1, -1):
        x = rows[i]
        if x[1] or x[3] is not None or not x[5]:
            continue
        run, n = 0.0, 0
        for j in range(i + 1, len(rows)):
            if j in found:
                continue
            run += rows[j][5] or 0
            n += 1
            if abs(run - x[5]) <= max(1e-6, abs(x[5]) * 2e-3):
                found.add(i)
                break
    return found


def without_group_totals(rows: list) -> list:
    """Some files give a total on the group's own line ('Units of Mutual Funds  97.2'), which counts it twice."""
    if fits(rows):
        return rows
    keep = [x for x in rows if x[1] or x[3] or x[7] == "deriv" or CASH_NAME_RE.search(x[0]) or not any(rx.search(x[0]) for _, rx in SEC_RE)]
    return keep if fits(keep) else rows


def classify(section: str, name: str, sec: str, isin: str) -> str:
    nl, sl = name.lower(), sec.lower()
    if CASH_NAME_RE.search(nl) and not isin:
        return "cash"
    if isin.startswith("INF"):
        return "mf"
    if section not in ("deriv", "arb") and re.match(r"IN[E9]", isin) and len(isin) == 12:
        kind = {"01": "eq", "07": "debt", "08": "debt", "15": "debt", "14": "mm", "16": "mm", "23": "reit", "25": "reit"}.get(isin[7:9])
        if kind:                        # the ISIN itself says what the paper is
            return kind
    if section != "deriv" and (re.match(r"IN[0-8]", isin) or (not isin.startswith("INE") and re.search(
            r"\bg-?sec\b|\bgoi\b|\bsdl\b|\bsgs\b|t-?bills?\b|treasury bill|\bgovt\.? (bond|stock|sec)|government of india", nl))):
        return "gsec"                   # ISINs of central and state government securities have a digit after "IN"
    if re.match(r"mf units|units? of .*(fund|etf)", nl):
        return "mf"
    if section in ("deriv", "arb", "feq", "reit", "mf", "gold", "cash", "gsec", "mm", "debt"):
        if section in ("debt", "mm") and re.search(r"sovereign", sl):
            return "gsec"
        return section
    if re.search(r"sovereign", sl):
        return "gsec"
    if re.search(r"\b(crisil|icra|care|ind|fitch|brickwork|acuite|infomerics)\b|a1\+|\baaa\b|\baa\b", sl):
        return "debt"
    if isin.startswith("IN") and len(isin) == 12 and isin[7:9] in ("16", "14"):
        return "mm"                     # CD (16) / CP (14) ISIN pattern
    if isin and not isin.startswith("IN"):
        return "feq"
    return "eq"


def parse_block(rows, h: int, end: int, col: dict, force_scale: float | None = None) -> tuple[list, float, float]:
    out, groups = [], set()                             # groups: rows that are only a heading with its own total
    section = "eq"
    for r in rows[h + 1: end]:
        def g(k):
            i = col.get(k)
            return r[i] if i is not None and i < len(r) else None
        name = txt(g("name"))
        isin = txt(g("isin")).upper().replace(" ", "")
        pct = num(g("pct"))
        first = next((txt(c) for c in r if txt(c)), "")
        if STOP_RE.search(name or first):
            break
        if not name and first and (pct is None or CASH_NAME_RE.search(first)):      # the cash line can sit in the ISIN column
            name = first
        if not name:
            continue
        if pct is None or SKIP_RE.search(name):
            if not isin and len(name) < 120 and not SUBHEAD_RE.search(name):
                for k, rx in SEC_RE:
                    if rx.search(name):
                        section = k
                        break
            continue
        if not ISIN_RE.match(isin):
            isin = ""
        if not isin and num(g("qty")) is None and not CASH_NAME_RE.search(name):
            k = next((k for k, rx in SEC_RE if rx.search(name)), None)
            if SUBHEAD_RE.search(name) or k:
                groups.add(len(out))
                if k and not SUBHEAD_RE.search(name):
                    section = k
        sec = txt(g("sec"))
        out.append([name[:90], isin, sec[:60], num(g("qty")), num(g("val")), pct, num(g("ytm")), classify(section, name, sec, isin)])
    # headings that repeat the total of the lines below them would count the same money twice
    def adds_up(xs):
        return any(fits([[*x[:5], (x[5] or 0) * k, *x[6:]] for x in xs]) for k in (1.0, 100.0))
    plain_rows = [x for i, x in enumerate(out) if i not in groups]
    for base in (plain_rows, out):
        drop = subtotals(base)
        rest = [x for i, x in enumerate(base) if i not in drop]
        good = next((c for c in (base, rest) if len(c) < len(out) and adds_up(c)), None)
        if good:
            out = good
            break
    total = sum(x[5] for x in out if x[5] and x[5] > 0)
    # weights given as fractions (0.0749) instead of percent (7.49)
    scale = force_scale if force_scale is not None else (100.0 if 0 < total < 2.5 else 1.0)
    if force_scale is None and total and not 90 < total < 130 and fits([[*x[:5], (x[5] or 0) * 100, *x[6:]] for x in out]):
        scale = 100.0
    if scale != 1.0:
        for x in out:
            if x[5] is not None:
                x[5] *= scale
        total *= scale
    for x in out:
        if x[6] is not None and 0 < abs(x[6]) < 0.5:     # YTM given as a fraction
            x[6] *= 100
        x[5] = round(x[5], 4) if x[5] is not None else None
        x[6] = round(x[6], 3) if x[6] is not None else None
    return out, total, scale


def key_values(rows, start: int, end: int) -> dict:
    kv = {}
    for ri in range(start, min(end, len(rows))):
        r = rows[ri]
        cells = [c for c in r if txt(c) != ""]
        for j, c in enumerate(cells):
            t = txt(c)
            if not isinstance(c, str) or len(t) > 140:
                continue
            for k, rx in KV_RE.items():
                if k in kv or not rx.search(t):
                    continue
                time = k in ("avgmat", "moddur", "macdur")
                if time:                                    # "5.58 years", "44 days", "20.8 months"
                    # a sentence: the figure that follows this measure's own words ("average maturity is 814 Days / Macaulay duration is 726 Days")
                    q = re.match(r"[^0-9/;]{0,90}?\b([0-9][0-9,]*(?:\.[0-9]+)?)\s*(year|yr|month|day)s?\b", t[rx.search(t).end():], re.I)
                    if q:
                        kv[k] = round(float(q.group(1).replace(",", "")) / {"y": 1, "m": 12, "d": 365.25}[q.group(2)[0].lower()], 4)
                        continue
                    u = next((m for m in (re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(year|yr|month|day)s?\.?\s*", txt(x), re.I) for x in cells[j + 1: j + 3]) if m), None)
                    if u:
                        kv[k] = round(float(u.group(1)) / {"y": 1, "m": 12, "d": 365.25}[u.group(2)[0].lower()], 4)
                        continue
                v = next((num(x) for x in cells[j + 1: j + 4] if num(x) is not None), None)
                if v is None and ri + 1 < len(rows):
                    nxt = [x for x in rows[ri + 1] if txt(x) != ""]
                    if nxt and all(num(x) is not None for x in nxt[:1]):
                        v = num(nxt[0])
                if v is None:
                    m = re.search(r"(?:[:\-]|has been|is)\s*([0-9]+(?:\.[0-9]+)?)\s*(times|%|years?|months?|days?)?\W*$", t, re.I)
                    v = float(m.group(1)) if m else None
                    unit = (m.group(2) or "").lower()[:1] if m else ""
                    if time and unit in ("y", "m", "d"):        # "... is 1 day"
                        kv[k] = round(v / {"y": 1, "m": 12, "d": 365.25}[unit], 4)
                        continue
                if v is None:
                    continue
                if k in ("ytm",) and 0 < v < 0.5:
                    v *= 100
                if k in ("sd",) and 0 < v < 1:
                    v *= 100
                if time and re.search(r"\bin months\b|\(months\)|\d\s*months\b", t, re.I):
                    kv[k] = round(v / 12, 4)
                elif "year" in t.lower() or not re.search(r"\bdays?\b", t, re.I):
                    kv[k] = round(v, 4)
                else:
                    kv[k] = round(v / 365.25, 4)        # given in days
    return kv


def sane_times(kv: dict) -> None:
    """The Macaulay duration cannot be longer than the average maturity, nor the modified one longer than Macaulay's."""
    a, m, d = kv.get("avgmat"), kv.get("macdur"), kv.get("moddur")
    if (a and m and m > a * 1.1 + 0.02) or (m and d and d > m * 1.02 + 0.01):
        for k in ("avgmat", "macdur", "moddur"):
            kv.pop(k, None)


# SEBI potential risk class (PRC). A debt scheme's official description says it in words, for example
# "... relatively high interest rate risk and moderate credit risk" = B-III. Some files print the class itself.
_LV = r"((?:relatively\s+)?(?:low|moderate|medium|high))"
PRC_WORDS = re.compile(_LV + r"\s+interest\s+(?:rate\s+)?risk\s*(?:and|&|,|with)?\s*(?:a\s+)?" + _LV + r"\s+credit\s+(?:risk|fund)", re.I)
PRC_WORDS2 = re.compile(_LV + r"\s+credit\s+risk\s*(?:and|&|,|with)?\s*(?:a\s+)?" + _LV + r"\s+interest\s+(?:rate\s+)?risk", re.I)
PRC_CODE = re.compile(r"^\W*(?:class\s*)?([ABC])\s*[-\u2013 ]\s*(I{1,3})\W*$")


def _level(w: str) -> int:
    w = w.lower()
    return 0 if "low" in w else 2 if "high" in w else 1


def prc_of(rows) -> str | None:
    """The class, only when everything the rows say about it agrees."""
    said, codes = set(), set()
    for r in rows:
        for c in r:
            if not isinstance(c, str) or len(c) < 3:
                continue
            t = txt(c)
            for m in PRC_WORDS.finditer(t):
                said.add("ABC"[_level(m.group(2))] + "-" + "I" * (_level(m.group(1)) + 1))
            for m in PRC_WORDS2.finditer(t):
                said.add("ABC"[_level(m.group(1))] + "-" + "I" * (_level(m.group(2)) + 1))
            m = PRC_CODE.match(t) or (re.search(r"\bPRC\b.{0,24}?\b([ABC])\s*-?\s*(I{1,3})\b", t))
            if m:
                codes.add(m.group(1) + "-" + m.group(2))
    if len(said) == 1:
        one = next(iter(said))
        return one if not codes or one in codes else None
    return next(iter(codes)) if not said and len(codes) == 1 else None


def col_name(rows, h: int) -> int | None:
    col = find_cols(rows[h])
    return col.get("name") if col else None


def parse_sheet(sheet: str, rows) -> list[dict]:
    heads = []
    for i, r in enumerate(rows):
        col = find_cols(r)
        if col:
            heads.append((i, col))
    blocks, extras = [], []
    for n, (h, col) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(rows)
        hold, total, scale = parse_block(rows, h, end, col)
        if len(hold) < 1 or total < 5:
            extras.append((h, end, col))     # derivative / disclosure tables, not a portfolio
            continue
        blocks.append((h, hold, total, scale))
    out = []
    last = -1
    for n, (h, hold, total, scale) in enumerate(blocks):
        nxt = blocks[n + 1][0] if n + 1 < len(blocks) else len(rows)
        kv_end = nxt - 14 if n + 1 < len(blocks) else len(rows)
        start = max(0, h - 14, last)
        name, date = scheme_title(rows, h, h, sheet)
        names = title_names(rows, start, h, sheet)
        last = h + 1 + len(hold)                      # the next title starts after these holdings
        hold = without_group_totals(hold)
        total = sum(x[5] for x in hold if (x[5] or 0) > 0)
        # futures sold against shares the fund holds (arbitrage / hedging), from the main table or a derivatives table
        shorts = [[r[0], r[5]] for r in hold if r[7] == "deriv" and (r[5] or 0) < 0]
        for eh, eend, ecol in extras:
            if h < eh < nxt:
                drows, _, _ = parse_block(rows, eh, eend, ecol, force_scale=scale)
                side = any(re.fullmatch(r"long\s*/\s*short", txt(c).strip(), re.I) for c in rows[eh])     # a "Long/Short" column
                shorts += [[r[0], r[5]] for r in drows if (r[5] or 0) < 0 and (side or re.search(r"fut|short", r[0], re.I))]
        if not shorts:                                # a column on the share's own line: "derivative exposure as % to net assets"
            k = next((i for i, c in enumerate(rows[h]) if re.search(r"derivative exposure.*%", txt(c), re.I)), None)
            if k is not None and col_name(rows, h) is not None:
                for r in rows[h + 1: nxt]:
                    nm = txt(r[col_name(rows, h)])
                    v = num(r[k]) if k < len(r) else None
                    if STOP_RE.search(next((txt(c) for c in r if txt(c)), "")):
                        break
                    if nm and v is not None and v < 0 and not SKIP_RE.search(nm):
                        shorts.append([nm[:90], round(v * scale, 4)])
        for x in hold:
            x[0] = re.sub(r"^(EQ|NCD|CP|CD|TB|GS|SD|MF|ZCB|PTC|FRB|BOND) - (?=\S)", "", x[0])
        out.append({"name": names[0] if names else name, "names": names, "ok": fits(hold), "row": h, "date": date.isoformat() if date else None, "sheet": sheet,
                    "rows": hold, "sum": round(total, 2), "kv": key_values(rows, h, max(h + 1, kv_end)),
                    "shorts": shorts})
        above = prc_of(rows[max(0, h - 14): h])
        prc = above or (prc_of(rows) if len(blocks) == 1 else None)
        if prc:
            out[-1]["prc"] = prc
    # a separate table of futures sold against the shares the fund holds (it does not add up to 100% itself)
    main = None
    for x in out:
        if x["ok"]:
            main = x
        elif main:
            neg = [[q[0], q[5]] for q in x["rows"] if (q[5] or 0) < 0]
            held = {q[0].lower() for q in main["rows"] if q[7] in ("eq", "arb")}
            hit = [q for q in neg if q[0].lower() in held]
            if hit and not main["shorts"]:
                k = 100.0 if sum(-q[1] for q in hit) < 1.5 else 1.0
                main["shorts"] = [[n, w * k] for n, w in hit]
    return out


def in_months(kv: dict, sheets) -> None:
    """HSBC prints "Macaulay Duration 20.81" without a unit; its notes say the average maturity is 22.42 months."""
    for _, rows in sheets:
        for r in rows:
            for c in r:
                m = isinstance(c, str) and re.search(r"average maturity\b.{0,80}?\b([0-9]+(?:\.[0-9]+)?)\s*months\b", c, re.I)
                if m:
                    a = float(m.group(1))
                    kv["avgmat"] = round(a / 12, 4)
                    for k in ("macdur", "moddur"):
                        if kv.get(k) and a / 12 * 1.05 < kv[k] <= a * 1.05:      # longer than the average maturity unless it is in months too
                            kv[k] = round(kv[k] / 12, 4)
                    return


def copied_durations(schemes: list[dict]) -> None:
    """A fund house can paste one scheme's duration into another scheme's sheet. Where two schemes state the very same
    duration, it is left out for the one whose average maturity is more than twice as long."""
    seen = {}
    for s in schemes:
        d = s["kv"].get("macdur")
        if s["ok"] and d and d > 0.25:
            seen.setdefault(d, []).append(s)
    for d, group in seen.items():
        if len(group) > 1:
            for s in group:
                if s["kv"].get("avgmat") and d < s["kv"]["avgmat"] * 0.5:
                    s["kv"].pop("macdur", None)


def notes_shorts(sheets) -> list:
    """'Disclosure in Derivatives | Quantity | Market Value | % to net assets' on a notes sheet: futures sold (quantity below zero)."""
    out = []
    for _, rows in sheets:
        for h, r in enumerate(rows):
            cells = [txt(c).lower() for c in r]
            if not any("disclosure in derivatives" in c for c in cells):
                continue
            q = next((i for i, c in enumerate(cells) if c.startswith("quantity")), None)
            k = next((i for i, c in enumerate(cells) if re.search(r"% ?to net", c)), None)
            n = next(i for i, c in enumerate(cells) if "disclosure in derivatives" in c)
            if q is None or k is None:
                continue
            for x in rows[h + 1:]:
                if not txt(x[n]):
                    break
                a, b = num(x[q]) if q < len(x) else None, num(x[k]) if k < len(x) else None
                if a is not None and b and a < 0:
                    out.append([txt(x[n])[:90], -abs(b)])
    if out and sum(-x[1] for x in out) < 1.5:           # given as fractions of 1
        out = [[n, w * 100] for n, w in out]
    return [[n, round(w, 4)] for n, w in out]


def parse_file(path: Path) -> list[dict]:
    res = []
    for fname, data in files_in(path):
        try:
            sheets = list(sheets_of(data, fname))
            idx = index_names(sheets) if len(sheets) > 1 else {}
            mine = []
            for sn, rows in sheets:
                for s in parse_sheet(sn, rows):
                    s["src"] = fname.split("/")[-1][:120]
                    mine.append(s)
            whole = [x for x in mine if x["ok"]]
            if len(whole) == 1 and not whole[0]["shorts"]:
                whole[0]["shorts"] = notes_shorts(sheets)
            if len(whole) == 1:
                in_months(whole[0]["kv"], sheets)
            for x in mine:
                sane_times(x["kv"])
            copied_durations(mine)
            for s in mine:
                extra = [idx.get(s["sheet"].strip().lower())]
                if len({x["sheet"] for x in mine if x["ok"]}) <= 1:
                    extra.append(file_title(fname))
                if sum(x["sheet"] == s["sheet"] for x in mine) == 1 and len(s["sheet"]) > 8:
                    extra.append(s["sheet"])
                s["names"] = list(dict.fromkeys(([extra[0]] if extra[0] else []) + s["names"] + [e for e in extra[1:] if e]))[:6]
                if s["names"]:
                    s["name"] = s["names"][0]
            res += mine
        except Exception as e:  # noqa: BLE001
            print(f"[parse] could not read {fname}: {e}")
    # same scheme twice (consolidated + single files): keep the fuller one
    best = {}
    for s in res:
        k = (s["src"], s["sheet"], s.pop("row"))
        if k not in best or len(s["rows"]) > len(best[k]["rows"]):
            best[k] = s
    return list(best.values())


# ------------------------------------------------------------------ batch: raw folders and inbox

def real_month(m: str | None) -> bool:
    """'YYYY-MM' that is a real month and not after the current one."""
    if not m or not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", m):
        return False
    return m <= dt.date.today().strftime("%Y-%m")


def name_month(src: str) -> str | None:
    from portfolio_fetch import month_guess, month_in
    return month_in(src) or month_guess(src)


def month_end(d: str) -> bool:
    x = dt.date.fromisoformat(d)
    return (x + dt.timedelta(days=4)).month != x.month


def months_between(a: str, b: str) -> int:
    return abs((int(a[:4]) - int(b[:4])) * 12 + int(a[5:7]) - int(b[5:7]))


def month_of(schemes: list[dict], fallback: str | None) -> str | None:
    ds = sorted(s["date"] for s in schemes if s.get("date"))
    if ds and real_month(ds[len(ds) // 2][:7]):
        return ds[len(ds) // 2][:7]
    return fallback if real_month(fallback) else None


def parse_all() -> int:
    """data/raw/portfolios/<amc>/<YYYY-MM>/* and portfolios/inbox/** -> data/store/portfolios/<YYYY-MM>/<amc>.json"""
    STORE.mkdir(parents=True, exist_ok=True)
    for d in [p for p in STORE.iterdir() if p.is_dir() and (not real_month(p.name) or months_between(p.name, dt.date.today().strftime("%Y-%m")) > 14)]:   # misdated leftovers
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
        print(f"[parse] removed {d.name}: not a real past month")
    done = 0
    if RAW_DIR.exists():
        for amc_dir in sorted(p for p in RAW_DIR.iterdir() if p.is_dir()):
            for mdir in sorted(p for p in amc_dir.iterdir() if p.is_dir()):
                marker = mdir / "_parsed.txt"
                stamp = max((f.stat().st_mtime for f in mdir.rglob("*") if f.is_file() and f != marker), default=0)
                if marker.exists() and marker.stat().st_mtime >= stamp and marker.read_text() == PARSER:
                    continue
                schemes = []
                for f in sorted(mdir.iterdir()):
                    if f.is_file() and f != marker:
                        schemes += parse_file(f)
                marker.write_text(PARSER)
                meta = json.loads((mdir / "_source.json").read_text()) if (mdir / "_source.json").exists() else {}
                groups = {}
                for x in schemes:                  # each scheme's own "as on" date decides its month
                    m = (x.get("date") or "")[:7] or name_month(x["src"]) or mdir.name
                    x["v"] = PARSER
                    groups.setdefault(m, []).append(x)
                for m, part in sorted(groups.items()):
                    part = [x for x in part if not x.get("date") or month_end(x["date"])]      # no mid-month or weekly lists
                    if not part:
                        continue
                    if not real_month(m) or months_between(m, mdir.name) > 2:
                        print(f"[parse] {amc_dir.name} {mdir.name}: {len(part)} old schemes dated {m} left out")
                        continue
                    out = STORE / m / f"{amc_dir.name}.json"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    if m != mdir.name and out.exists():
                        have = json.loads(out.read_text())["schemes"]
                        seen = {(x["src"], x["sheet"], x["name"]) for x in part}
                        part += [x for x in have if x.get("v") == PARSER and (x["src"], x["sheet"], x["name"]) not in seen]
                    out.write_text(json.dumps({"amc": meta.get("amc", amc_dir.name), "month": m,
                                               "files": meta.get("files", []), "schemes": part}, separators=(",", ":")))
                    print(f"[parse] {amc_dir.name} {mdir.name}: {len(part)} schemes for {m}, {sum(x['ok'] for x in part)} add up to 100%")
                done += 1
    if INBOX.exists():
        files = [p for p in INBOX.rglob("*") if p.is_file() and p.suffix.lower() in EXCEL + (".zip",)]
        for f in files:
            schemes = parse_file(f)
            if not schemes:
                print(f"[parse] inbox {f.name}: no portfolio table found")
                continue
            m = month_of(schemes, None)
            if not m:
                print(f"[parse] inbox {f.name}: no 'as on' date found, skipped")
                continue
            slug = "inbox-" + re.sub(r"[^a-z0-9]+", "-", f.stem.lower()).strip("-")[:60]
            out = STORE / m / f"{slug}.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"amc": None, "month": m, "files": [f.name], "schemes": schemes, "inbox": True},
                                      separators=(",", ":")))
            print(f"[parse] inbox {f.name}: {len(schemes)} schemes for {m}")
            done += 1
    return done


def main(argv):
    if argv and argv[0] == "--all":
        parse_all()
        return
    for a in argv:
        for s in parse_file(Path(a)):
            cls = {}
            for r in s["rows"]:
                cls[r[7]] = cls.get(r[7], 0) + (r[5] or 0)
            print(f"{s['src']} | {s['sheet']} | {s['name']} | {s['date']} | {len(s['rows'])} rows | sum {s['sum']} | "
                  + ", ".join(f"{k} {v:.1f}" for k, v in sorted(cls.items(), key=lambda x: -x[1])) + f" | kv {s['kv']}")


if __name__ == "__main__":
    main(sys.argv[1:])
