"""Download each fund house's latest monthly portfolio file, plus AMFI's market-cap list.

AMFI's Portfolio Disclosure page only links to each AMC's own page, so a small
headless browser (Playwright + Chromium) opens those pages the way a visitor
would and collects the spreadsheet links. It handles plain links (HDFC, SBI,
ABSL, Nippon, PPFAS), pages that build links with JavaScript, and "Download"
buttons that open the file in a new window (ICICI).

  python scripts/portfolio_fetch.py pending      -> prints how many fund houses still need last month's file
  python scripts/portfolio_fetch.py              -> downloads what is missing (and AMFI's market-cap list)
  python scripts/portfolio_fetch.py diagnose     -> shows what the robot finds on every page, downloads nothing
  python scripts/portfolio_fetch.py marketcap    -> only AMFI's large / mid / small cap list

Files go to data/raw/portfolios/<amc>/<YYYY-MM>/ and are read by portfolio_parse.py.
If a fund house's site blocks the robot, put its Excel or zip in portfolios/inbox/
(through the GitHub website) and the next run reads it.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((Path(__file__).resolve().parent / "portfolio_sources.json").read_text())
RAW = ROOT / "data" / "raw" / "portfolios"
STATE = ROOT / "data" / "store" / "portfolios" / "fetch_state.json"
MCAP = ROOT / "data" / "store" / "marketcap.json"
FILE_RE = re.compile(r"\.(xlsx|xlsm|xls|xlsb|zip)(\?|#|$)", re.I)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
MON_RE = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov[a-z]*|dec(?:em[a-z]*)?)"


def log(m):
    print(m, flush=True)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(s: dict):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1))


def expected_month(today: dt.date | None = None) -> str:
    """The month whose portfolio should be out: last month (AMCs publish by the 10th)."""
    t = today or dt.date.today()
    y, m = (t.year, t.month - 1) if t.month > 1 else (t.year - 1, 12)
    return f"{y:04d}-{m:02d}"


def month_in(text: str) -> str | None:
    """Find a portfolio month in a link's URL or text. Returns 'YYYY-MM'.

    Month names win over plain numbers, because upload folders like '/2026-11/'
    often hold last month's file."""
    text = unquote(text)
    if len(re.findall(r"_20(?=[a-z\d_-])", text, re.I)) >= 4:       # "axis_20liquid_20fund_20-_2031_20october_202025"
        text = re.sub(r"_20(?=\D|\d\d(?:_20|\d\d|$|\D))", " ", text)
    s = text.lower().replace("_", " ").replace("-", " ").replace("%20", " ")
    s = re.sub(r"\s+", " ", s)

    today = dt.date.today()

    def ok(y, m):   # a real month, and not in the future
        return 2015 <= y and 1 <= m <= 12 and (y, m) <= (today.year, today.month)

    tiers = []
    named = []
    for mm, dd, yy in re.findall(MON_RE + r"\s?(\d{1,2})(?:st|nd|rd|th)?,? (\d{4})\b", s):    # October 31, 2026
        named.append((int(yy), MONTHS.index(mm[:3]) + 1))
    for dd, mm, yy in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)? ?" + MON_RE + r" ?(\d{4}|\d{2})\b(?! ?\d)", s):  # 31 Oct 26
        named.append((int(yy) + (2000 if len(yy) == 2 else 0), MONTHS.index(mm[:3]) + 1))
    for mm, yy in re.findall(MON_RE + r"[ ,.']*(\d{4}|\d{2})\b(?![ ,.']*\d)", s):              # October 2026 / Oct 26
        named.append((int(yy) + (2000 if len(yy) == 2 else 0), MONTHS.index(mm[:3]) + 1))
    tiers.append(named)
    tiers.append([(int(y), int(m)) for d, m, y in re.findall(r"\b(\d{2}) ?(\d{2}) ?(20\d{2})\b", s) if 1 <= int(d) <= 31])
    tiers.append([(int(y), int(m)) for y, m in re.findall(r"\b(20\d{2}) ?(\d{2})\b", s)])
    for t in tiers:
        good = [f"{y:04d}-{m:02d}" for y, m in t if ok(y, m)]
        if good:
            return max(good)
    return None


def month_guess(name: str) -> str | None:
    """'..._30th_Nov_21254.xls': a month-end without a year is the latest such month. The date inside the file decides later."""
    m = re.search(r"(?<!\d)(28|29|30|31)(?:st|nd|rd|th)? ?" + MON_RE + r"(?![a-z])", re.sub(r"[_\-.]+", " ", name.lower()))
    if not m:
        return None
    y, em = map(int, expected_month().split("-"))
    mm = MONTHS.index(m.group(2)[:3]) + 1
    return f"{y if mm <= em else y - 1:04d}-{mm:02d}"


def pick(cands: list[tuple[str, str]], amc: dict) -> dict[str, list[str]]:
    """Group usable portfolio links by month. cands: [(url, link text)]."""
    exc = re.compile(CFG["exclude_default"] + ("|" + amc["exclude"] if amc.get("exclude") else ""), re.I)
    inc = re.compile(amc["include"], re.I) if amc.get("include") else None
    also = re.compile(amc["also"], re.I) if amc.get("also") else None      # wanted even if a word in it is on the exclude list
    by_month: dict[str, list[str]] = {}
    for url, text in cands:
        blob = unquote(url) + " " + text
        fname = unquote(url).split("?")[0].rsplit("/", 1)[-1]
        if not (also and also.search(text)) and exc.search(re.sub(r"[_\s]+", " ", fname + (" " + text if not text.startswith("~") else ""))):   # "~" = nearby words, not a real label
            continue
        if inc and not inc.search(blob):
            continue
        if not inc and not re.search(r"portfolio|monthly|disclosure|holding", blob, re.I):
            continue
        m = month_in(fname) or month_in(text) or month_guess(fname) or month_in(url)
        if not m or m > expected_month():        # a month that has not ended has no month-end portfolio
            continue
        lst = by_month.setdefault(m, [])
        if url not in lst:
            lst.append(url)
    return by_month


HARVEST_JS = r"""
async () => {
  const FILE = /\.(xlsx|xlsm|xls|xlsb|zip)(\?|#|$)/i;
  const out = [];
  const tx = e => (e.textContent || '').trim().replace(/\s+/g, ' ');
  for (const a of document.querySelectorAll('a[href]')) {
    if (!FILE.test(a.href)) continue;
    let t = tx(a) || a.title || '', p = a;
    // "Download" says nothing: use the words of the row it sits in, as long as the row holds this one file only
    while (t.length < 14 && (p = p.parentElement) && p !== document.body) {
      if ([...p.querySelectorAll('a[href]')].filter(x => FILE.test(x.href)).some(x => x.href !== a.href)) break;
      if (tx(p).length > 260) break;
      if (tx(p).length > t.length) t = tx(p);
    }
    out.push([a.href, t.slice(0, 200)]);
  }
  if (!out.length) {
    const caught = [];
    const wo = window.open; window.open = function (u) { caught.push(String(u)); return null; };
    const ac = HTMLAnchorElement.prototype.click; HTMLAnchorElement.prototype.click = function () { caught.push(this.href); };
    const btns = [...document.querySelectorAll('button,a,[role=button],span,div')]
      .filter(b => /^\s*download\s*$/i.test(b.textContent || '') && b.children.length < 3).slice(0, 6);
    for (const b of btns) {
      let label = '';
      let p = b;
      for (let i = 0; i < 5 && p && !label; i++) { p = p.parentElement; if (p && /portfolio|monthly/i.test(p.textContent)) label = p.textContent.trim().replace(/\s+/g, ' ').slice(0, 160); }
      const n0 = caught.length;
      try { b.click(); } catch (e) {}
      await new Promise(r => setTimeout(r, 1200));
      for (let k = n0; k < caught.length; k++) out.push([caught[k], label]);
    }
    window.open = wo; HTMLAnchorElement.prototype.click = ac;
  }
  return out;
}
"""


# File links inside page data (JSON, scripts, HTML), with the words just before them as the label.
EXT_IN_TEXT = re.compile(r"\.(?:xlsx|xlsm|xlsb|xls|zip)(?=[\"'<\\?#&\s|)]|$)", re.I)
STOP_LEFT = set("\"'<>|()\n\t`=,;")


def links_in_text(body: str, base: str) -> list[tuple[str, str]]:
    t = body.replace("\\/", "/").replace("\\u002F", "/").replace("\\u0026", "&").replace("\\u0027", "'").replace("&amp;", "&").replace('\\"', '"')
    out = []
    for m in EXT_IN_TEXT.finditer(t):
        a = m.start()
        while a > 0 and m.start() - a < 400 and t[a - 1] not in STOP_LEFT:      # walk back to where the link begins
            a -= 1
        q = re.match(r"\?[^\"'<>\s|)\\]{1,600}", t[m.end():m.end() + 600])
        end = m.end() + (q.end() if q else 0)
        u = t[a:end].strip()
        h = max(u.rfind("https://"), u.rfind("http://"))
        u = u[h:] if h > 0 else u
        if len(u) < 8 or ("/" not in u):
            continue
        around = t[max(0, a - 220): a] + " " + t[end: end + 160]
        label = re.sub(r"[{}\[\]\"',:<>/=]+", " ", re.sub(r"https?:\S+", " ", around))
        out.append((urljoin(base, u), "~" + re.sub(r"\s+", " ", label)[-300:]))
    return out


class Watcher:
    """Remembers file links in the data a page loads for itself, the way a visitor's browser receives them."""

    def __init__(self, page):
        self.links: list[tuple[str, str]] = []
        self.downloads: list[str] = []
        self.status = None
        self.caught: list[tuple[str, str]] = []
        self.keep: str | None = None
        page.on("download", self.got_file)
        page.on("response", self.seen)

    def got_file(self, d):
        if not self.keep:
            self.downloads.append(d.url)
            d.cancel()
            return
        TMP.mkdir(parents=True, exist_ok=True)
        f = TMP / (f"{len(list(TMP.iterdir())):04d}_" + re.sub(r"[^\w.\- ]+", "_", d.suggested_filename or "file.xlsx"))
        try:
            d.save_as(f)
            self.caught.append((f.as_uri(), self.keep + " " + (d.suggested_filename or "")))
        except Exception as e:  # noqa: BLE001
            log(f"    download failed: {str(e)[:100]}")

    def seen(self, resp):
        try:
            if resp.request.resource_type not in ("xhr", "fetch", "document", "script"):
                return
            ct = (resp.headers or {}).get("content-type", "")
            if not re.search(r"json|html|text|javascript", ct):
                return
            if resp.request.resource_type == "script" and int((resp.headers or {}).get("content-length") or 0) > 4_000_000:
                return
            self.links += links_in_text(resp.text(), resp.url)
        except Exception:  # noqa: BLE001
            pass


PORT_WORDS = re.compile(r"monthly\s*portfolio|portfolio\s*(disclosure|holding|statement)|month[- ]?(end|ly)\s*(scheme\s*)?portfolio|"
                        r"^\W*\d*\.?\s*portfolios?\W*$|portfolios? of (the )?schemes?|scheme\s*portfolio|consolidated? .*portfolio|statutory disclosure", re.I)

CLICKABLE_JS = r"""
(src) => {
  const re = new RegExp(src, 'i'), out = [];
  document.querySelectorAll('[data-pfk]').forEach(e => e.removeAttribute('data-pfk'));
  const all = document.querySelectorAll('a,button,[role=tab],[role=button],summary,li,h2,h3,h4,h5,label,span,p,div');
  let k = 0;
  for (const e of all) {
    const t = (e.textContent || '').trim().replace(/\s+/g, ' ');
    if (!t || t.length > 90 || !re.test(t)) continue;
    if ([...e.children].some(c => (c.textContent || '').trim().replace(/\s+/g, ' ') === t)) continue;   // innermost only
    const b = e.getBoundingClientRect(); if (!b.width || !b.height) continue;
    const a = e.closest('a[href]');
    e.setAttribute('data-pfk', ++k); out.push([k, t, a ? a.href : '']);
    if (k >= 14) break;
  }
  return out;
}
"""


def words(t: str) -> str:
    """{Month} {Mon} {YYYY} {MM} {YY} {FY} for the month we are looking for."""
    y, m = map(int, expected_month().split("-"))
    full = dt.date(y, m, 1).strftime("%B")
    fy = f"{y}-{y + 1}" if m > 3 else f"{y - 1}-{y}"
    for k, v in {"{Month}": full, "{Mon}": full[:3], "{YYYY}": str(y), "{MM}": f"{m:02d}", "{YY}": str(y)[2:], "{FY}": fy, "{FYS}": fy.replace("-", " ?- ?")}.items():
        t = t.replace(k, v)
    return t


def settle(page, ms=1800):
    try:
        page.wait_for_load_state("networkidle", timeout=9000)
    except Exception:  # noqa: BLE001
        pass
    page.wait_for_timeout(ms)


def choose_dates(page) -> list[str]:
    """Pick the year and month in ordinary drop-down lists on the page."""
    did = []
    y, m = map(int, expected_month().split("-"))
    full = dt.date(y, m, 1).strftime("%B")
    for frame in page.frames:
        for rx in (rf"^\s*(fy)?\s*({y}\s*-\s*{y + 1}|{y}\s*-\s*{str(y + 1)[2:]}|{y})\s*$" if m > 3 else rf"^\s*{y}\s*$",
                   r"month(ly|[- ]end)?\s*portfolio", rf"^\s*({full}|{full[:3]})\b[\s,'-]*({y})?\s*$"):
            try:
                sels = frame.query_selector_all("select")
            except Exception:  # noqa: BLE001
                break
            for s in sels:
                try:
                    opts = s.evaluate("e=>[...e.options].map(o=>o.textContent.trim())")
                    hit = next((o for o in opts if re.search(rx, o, re.I)), None)
                    if hit:
                        s.select_option(label=hit, timeout=4000)
                        did.append(hit)
                        settle(page, 900)
                except Exception:  # noqa: BLE001
                    continue
    if did:
        for b in page.query_selector_all("button,input[type=submit],a.btn,a.button")[:80]:
            try:
                if re.fullmatch(r"\s*(search|submit|go|view|apply|filter|show|get|proceed)\s*", b.inner_text() or b.get_attribute("value") or "", re.I) and b.is_visible():
                    b.click(timeout=3000)
                    settle(page)
                    break
            except Exception:  # noqa: BLE001
                continue
    return did


TMP = Path(tempfile.gettempdir()) / "pf"


def click_and_catch(page, loc, label: str, w) -> int:
    """Click something that starts a download or opens the file in a new window, and keep what comes."""
    n0 = len(w.caught)
    pops = []
    on_pop = lambda pg: pops.append(pg)  # noqa: E731
    page.context.on("page", on_pop)
    w.keep = label
    try:
        loc.click(timeout=6000)
        for _ in range(24):
            page.wait_for_timeout(500)
            if len(w.caught) > n0 or pops:
                break
        for pg in pops:
            try:
                pg.wait_for_load_state("commit", timeout=8000)
            except Exception:  # noqa: BLE001
                pass
            if pg.url.startswith("http"):
                w.caught.append((pg.url, label))
            pg.close()
    finally:
        w.keep = None
        page.context.remove_listener("page", on_pop)
    return len(w.caught) - n0


def gather(page, w) -> int:
    n0 = len(w.caught)
    have = {u for u, _ in w.caught}
    for u, t in page.evaluate(HARVEST_JS):
        u = urljoin(page.url, u)
        if FILE_RE.search(u) and u not in have:
            have.add(u)
            w.caught.append((u, t))
    return len(w.caught) - n0


def run_steps(page, steps: list[dict], w) -> list[str]:
    did = []
    for st in steps:
        try:
            if "css_click" in st:
                page.locator(words(st["css_click"])).nth(st.get("nth", 0)).click(timeout=8000)
            elif "css_select" in st:
                opt = re.compile(words(st["option"]), re.I)
                sel = page.locator(st["css_select"]).first
                hit = next(o for o in sel.evaluate("e=>[...e.options].map(o=>o.textContent.trim())") if opt.search(o))
                sel.select_option(label=hit, timeout=5000)
            elif "pick" in st:                              # a drawn list: open it, then click the option
                page.locator(st["pick"]).nth(st.get("nth", 0)).click(timeout=8000)
                page.wait_for_timeout(1200)
                o = page.get_by_text(re.compile(r"^\s*" + words(st["option"]) + r"\s*$", re.I))
                vis = [o.nth(i) for i in range(o.count()) if o.nth(i).is_visible()]
                vis[-1].click(timeout=5000)
            elif "catch" in st:                             # click it and keep the file it gives
                loc = page.locator(words(st["catch"]))
                label = words(st.get("label", "monthly portfolio {Month} {YYYY}"))
                todo, n, why = list(range(min(loc.count(), st.get("max", 60)))), 0, ""
                for _ in range(3):                          # a click that gave nothing is tried again
                    left = []
                    for i in todo:
                        try:
                            got = click_and_catch(page, loc.nth(i), label, w)
                        except Exception as e:  # noqa: BLE001
                            got, why = 0, str(e)[:80]
                        n += got
                        if not got:
                            left.append(i)
                        page.wait_for_timeout(st.get("pause", 1200))
                    todo = left
                    if not todo:
                        break
                did.append(f"caught {n} of {loc.count()}" + (f", nothing from {[loc.nth(i).inner_text()[:30] for i in todo]} {why}" if todo else ""))
            elif "pages" in st or "tabs" in st:             # page 1, 2, 3 ... or one tab after another, keeping the links of each
                total = gather(page, w)
                for i in range(st.get("max", 12) if "pages" in st else len(st["tabs"])):
                    if "pages" in st:
                        loc = page.locator(st["pages"])
                    else:
                        loc = page.get_by_text(re.compile(r"^\s*" + re.escape(st["tabs"][i]) + r"\s*$", re.I))
                    vis = next((loc.nth(k) for k in range(min(loc.count(), 12)) if loc.nth(k).is_visible()), None)
                    if vis is None:
                        if "pages" in st:
                            break
                        continue
                    vis.click(timeout=6000)
                    settle(page, st.get("pause", 2500))
                    new = gather(page, w)
                    total += new
                    if "pages" in st and not new:
                        break
                did.append(f"{total} links over pages/tabs")
            elif "each" in st:                              # one scheme at a time from a drawn list
                btn = page.locator(st["each"]).nth(st.get("nth", 0))
                btn.click(timeout=8000)
                page.wait_for_timeout(1500)
                names = [t.strip() for t in page.locator(st["options"]).all_inner_texts() if t.strip()]
                names = [n for n in dict.fromkeys(names) if not re.search(st.get("skip", "$^"), n, re.I)]
                page.keyboard.press("Escape")
                got = 0
                todo, again = names[:200], []
                for k, name in enumerate(todo * 2):         # the second round is only for the ones that gave nothing
                    if k >= len(todo) and name not in again:
                        continue
                    before = got
                    try:
                        if not page.locator(st["options"]).first.is_visible():
                            btn.click(timeout=5000)
                            page.wait_for_timeout(500)
                        page.locator(st["options"]).filter(has_text=re.compile(r"^\s*" + re.escape(name) + r"\s*$")).first.click(timeout=5000)
                        page.wait_for_timeout(st.get("pause", 1500))
                        a = page.locator(words(st["file"]))
                        for i in range(min(a.count(), 2)):
                            href = a.nth(i).get_attribute("href") or ""
                            if FILE_RE.search(href):
                                w.caught.append((urljoin(page.url, href), f"monthly portfolio {name} " + words("{Month} {YYYY}")))
                                got += 1
                            else:
                                got += click_and_catch(page, a.nth(i), f"monthly portfolio {name} " + words("{Month} {YYYY}"), w)
                    except Exception as e:  # noqa: BLE001
                        if got == 0 and name == names[0]:
                            did.append(f"first scheme failed: {str(e)[:90]}")
                    if got == before:
                        again.append(name)
                did.append(f"{got} files for {len(names)} schemes")
                left = [n for n in names if again.count(n) > 1]
                if left:
                    log(f"    no file for: {left}")
            elif "goto" in st:
                page.goto(words(st["goto"]), wait_until="domcontentloaded", timeout=60000)
            elif "click" in st:
                rx = re.compile(words(st["click"]), re.I)
                loc = page.get_by_text(rx)
                for i in range(min(loc.count(), 8)):
                    if loc.nth(i).is_visible():
                        loc.nth(i).click(timeout=6000)
                        break
                else:
                    raise RuntimeError("not on page")
            elif "choose" in st:
                f, o = st["choose"]["field"], words(st["choose"]["option"])
                sel = page.get_by_label(re.compile(f, re.I))
                try:
                    sel.first.select_option(label=o, timeout=4000)
                except Exception:  # noqa: BLE001 - a drawn list, not a <select>
                    page.get_by_text(re.compile(f, re.I)).first.click(timeout=5000)
                    page.wait_for_timeout(800)
                    page.get_by_text(re.compile(rf"^\s*{re.escape(o)}\s*$", re.I)).last.click(timeout=5000)
            settle(page, st.get("wait", 1200))
            did.append("ok " + str(st)[:60])
        except Exception as e:  # noqa: BLE001
            did.append(f"FAILED {str(st)[:60]}: {str(e)[:60]}")
    return did


def collect(page, w: Watcher) -> list[tuple[str, str]]:
    found = []
    for frame in page.frames:
        try:
            found += [(urljoin(frame.url, u), t) for u, t in frame.evaluate(HARVEST_JS) if u]
        except Exception:  # noqa: BLE001
            continue
    try:
        found += links_in_text(page.content(), page.url)
    except Exception:  # noqa: BLE001
        pass
    found += [(u, "") for u in w.downloads] + w.links
    seen, out = set(), []
    for u, t in w.caught:                          # files already in hand, or opened in a new window
        if u not in seen:
            seen.add(u)
            out.append((u, t))
    for u, t in found:
        if FILE_RE.search(u) and u.startswith("http") and u not in seen:
            seen.add(u)
            out.append((u, t))
    return out


def harvest(page, amc: dict, notes: list | None = None) -> list[tuple[str, str]]:
    """Open the fund house's disclosure page and look for file links: first as it loads, then after the
    set steps or, without steps, after choosing the month and opening anything named 'monthly portfolio'."""
    notes = notes if notes is not None else []
    exp = expected_month()
    w = Watcher(page)
    r = page.goto(amc["url"], wait_until="domcontentloaded", timeout=60000)
    w.status = r.status if r else None
    settle(page, 3000)
    notes.append(f"status {w.status}, title {page.title()[:70]!r}")
    if w.status in (401, 403, 429):       # the site does not want robots here: leave it alone
        notes.append("site refuses robots")
        return []
    if amc.get("steps"):
        notes += run_steps(page, amc["steps"], w)
    found = collect(page, w)
    if exp in pick(found, amc) or amc.get("steps"):
        return found
    did = choose_dates(page)
    if did:
        notes.append(f"chose {did}")
        found = collect(page, w)
        if exp in pick(found, amc):
            return found
    tried = set()
    start = page.url
    for _ in range(5):
        items = [x for x in page.evaluate(CLICKABLE_JS, PORT_WORDS.pattern) if x[1].lower() not in tried]
        items.sort(key=lambda x: (0 if re.search("month", x[1], re.I) else 1, len(x[1])))
        items = [x for x in items if not re.search("fortnight|half|annual|debt scheme", x[1], re.I)]
        if not items:
            break
        k, t, href = items[0]
        tried.add(t.lower())
        try:
            el = page.query_selector(f'[data-pfk="{k}"]')
            el.scroll_into_view_if_needed(timeout=3000)
            el.click(timeout=5000)
            settle(page)
            notes.append(f"opened {t[:50]!r}" + (f" -> {page.url[:90]}" if page.url != start else ""))
        except Exception as e:  # noqa: BLE001
            notes.append(f"could not open {t[:40]!r}: {str(e)[:50]}")
            continue
        did = choose_dates(page)
        if did:
            notes.append(f"chose {did}")
        found = collect(page, w)
        if exp in pick(found, amc):
            break
    return found


def looks_like_sheet(b: bytes) -> bool:
    return b[:2] == b"PK" or b[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def download(ctx, url: str, referer: str, dest: Path) -> bool:
    if url.startswith("file:"):
        body = Path(unquote(urlparse(url).path)).read_bytes()
        if looks_like_sheet(body):
            dest.write_bytes(body)
        return looks_like_sheet(body)
    for attempt in range(3):
        try:
            r = ctx.request.get(url, headers={"Referer": referer}, timeout=120000)
            body = r.body()
            if r.ok and looks_like_sheet(body):
                dest.write_bytes(body)
                return True
            log(f"    not a spreadsheet ({r.status}, {len(body)} bytes): {url[:120]}")
            return False
        except Exception as e:  # noqa: BLE001
            log(f"    retry {attempt + 1}: {e}")
            time.sleep(3)
    return False


def fname_for(url: str, i: int) -> str:
    n = unquote(urlparse(url).path.rsplit("/", 1)[-1]) or f"file{i}"
    if not FILE_RE.search(n):                             # viewfile.php?file=NJ-MF-Monthly-Portfolio...xlsx
        q = re.search(r"[^=&/?]+\.(?:xlsx|xlsm|xlsb|xls|zip)", unquote(urlparse(url).query), re.I)
        n = q.group(0) if q else f"{i:03d}_{n}.xlsx"
    n = re.sub(r"[^\w.\- ]+", "_", n)[:140]
    return n


def have_month(slug: str, month: str) -> bool:
    d = RAW / slug / month
    return d.exists() and any(p.suffix.lower() in (".xlsx", ".xls", ".xlsb", ".xlsm", ".zip") for p in d.iterdir())


def pending(state: dict) -> list[dict]:
    exp = expected_month()
    now = dt.date.today().strftime("%Y-%m")

    def have(a):
        m = state.get(a["slug"], {}).get("month", "")
        if state.get(a["slug"], {}).get("rev", 0) != a.get("rev", 0):      # the way we read this site was improved
            return False
        return exp <= m <= now        # a month after today is a misread date, not a download
    return [a for a in CFG["amcs"] if not have(a)]


def run(diagnose: bool = False, only: str | None = None):
    from playwright.sync_api import sync_playwright

    state = load_state()
    todo = CFG["amcs"] if diagnose else pending(state)
    if only:
        todo = [a for a in CFG["amcs"] if any(w.strip().lower() in (a["slug"] + " " + a["name"]).lower() for w in only.split(","))]
    if os.environ.get("PF_SHARD"):                      # "2/4": this machine takes every 4th fund house
        a, b = map(int, os.environ["PF_SHARD"].split("/"))
        todo = todo[a - 1::b]
    exp = expected_month()
    log(f"[pf] {len(todo)} fund houses to check (looking for {exp})")
    t_end = time.time() + float(os.environ.get("PF_MINUTES", "40")) * 60
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(accept_downloads=True, locale="en-IN", timezone_id="Asia/Kolkata",
                                  viewport={"width": 1366, "height": 900})
        for amc in todo:
            if time.time() > t_end:
                log("[pf] time limit reached; the next run continues")
                break
            slug = amc["slug"]
            st = state.setdefault(slug, {})
            page = ctx.new_page()
            try:
                notes: list[str] = []
                cands = harvest(page, amc, notes)
                if not cands and "site refuses robots" not in notes:
                    page.close()
                    page = ctx.new_page()
                    cands = harvest(page, amc, notes)
            except Exception as e:  # noqa: BLE001
                log(f"[pf] {amc['name']}: page did not load ({str(e)[:120]})")
                st.update({"checked": dt.date.today().isoformat(), "error": "page did not load"})
                page.close()
                continue
            by_month = pick(cands, amc)
            months = sorted(by_month, reverse=True)
            if diagnose:
                log(f"[pf] {amc['name']}: {len(cands)} file links, months {[(m, len(by_month[m])) for m in months[:3]]}"
                    + (f", e.g. {unquote(by_month[months[0]][0])[:170]}" if months else ""))
                log("     " + " | ".join(notes)[:700])
                if exp not in by_month:
                    for u, t in [c for c in cands if re.search("portf|month", unquote(c[0]) + c[1], re.I)][:5] or cands[:3]:
                        log(f"     link: {unquote(u)[:170]}  [{t[:110]}]")
                    try:
                        body = re.sub(r"\s+", " ", page.inner_text("body"))
                        log("     page: " + body[:300])
                        near = [body[max(0, m.start() - 160): m.start() + 340] for m in re.finditer(r"monthly|nov(ember)?\W+(20)?26|select (month|year)|portfolio", body[200:], re.I)]
                        log("     near: " + " ## ".join(near[k] for k in range(0, len(near), max(1, len(near) // 4)))[:2600])
                        log("     lists: " + str(page.evaluate("()=>[...document.querySelectorAll('select')].slice(0,6).map(s=>[...s.options].slice(0,5).map(o=>o.textContent.trim().slice(0,30)))"))[:400])
                        log("     opens: " + str([x[1:] for x in page.evaluate(CLICKABLE_JS, "portfolio|download|disclosure")])[:900])
                    except Exception as e:  # noqa: BLE001
                        log(f"     page unreadable: {str(e)[:80]}")
                page.close()
                continue
            if not months:
                log(f"[pf] {amc['name']}: no monthly portfolio link found ({len(cands)} file links on page)")
                st.update({"checked": dt.date.today().isoformat(), "error": "no link found"})
                page.close()
                continue
            # newest month, plus the one before if we have never stored it (for 'what changed')
            want = [months[0]]
            if len(months) > 1 and not have_month(slug, months[1]):
                want.append(months[1])
            for m in want:
                if have_month(slug, m) and st.get("rev", 0) == amc.get("rev", 0):
                    continue
                urls = by_month[m][:250]
                d = RAW / slug / m
                d.mkdir(parents=True, exist_ok=True)
                ok = 0
                for i, u in enumerate(urls):
                    if download(ctx, u, amc["url"], d / fname_for(u, i)):
                        ok += 1
                (d / "_source.json").write_text(json.dumps({"amc": amc["name"], "page": amc["url"], "files": urls,
                                                            "fetched": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"}))
                log(f"[pf] {amc['name']}: {m} -> {ok} of {len(urls)} files")
                if ok == 0:
                    for f in d.iterdir():
                        f.unlink()
                    d.rmdir()
            st.update({"checked": dt.date.today().isoformat(), "month": months[0] if have_month(slug, months[0]) else st.get("month", ""),
                       "error": None if have_month(slug, months[0]) else "download failed"})
            if not st["error"]:
                st["rev"] = amc.get("rev", 0)
            page.close()
            save_state(state)
        browser.close()
    save_state(state)


# ------------------------------------------------------------------ AMFI market-cap list

def marketcap():
    """AMFI's half-yearly list of listed companies ranked by average market cap
    (1-100 large, 101-250 mid, rest small), from amfiindia.com/otherdata/categorisation-of-stocks."""
    import io
    import requests
    base = "https://www.amfiindia.com"
    h = {"User-Agent": UA, "RSC": "1", "Next-Router-State-Tree": "%5B%22%22%2C%7B%7D%5D", "Accept": "text/html, */*",
         "Referer": base + "/otherdata/categorisation-of-stocks"}
    r = requests.get(base + "/otherdata/categorisation-of-stocks", headers=h, timeout=60)
    r.raise_for_status()
    i = r.text.find('"stockData":')
    if i < 0:
        raise RuntimeError("stockData not found on AMFI page")
    obj, _ = json.JSONDecoder().raw_decode(r.text, i + len('"stockData":'))
    items = []
    for year, lst in obj.items():
        for it in lst or []:
            if it.get("excelUrl"):
                items.append((str(year), str(it.get("period") or ""), it["excelUrl"]))
    if not items:
        raise RuntimeError("no Excel list on AMFI page")

    def rank(it):
        y, per, _ = it
        yy = int(re.findall(r"\d{4}", y + per)[-1]) if re.findall(r"\d{4}", y + per) else 0
        h2 = 1 if re.search(r"dec|jul|second|h2", per, re.I) else 0
        return (yy, h2)
    items.sort(key=rank, reverse=True)
    year, period, url = items[0]
    url = urljoin(base, url)
    data = requests.get(url, headers={"User-Agent": UA, "Referer": base}, timeout=120).content
    from python_calamine import CalamineWorkbook
    wb = CalamineWorkbook.from_filelike(io.BytesIO(data))
    out = {}
    for sn in wb.sheet_names:
        rows = wb.get_sheet_by_name(sn).to_python()
        hi = ii = ci = None
        for k, row in enumerate(rows[:30]):
            low = [str(c).lower() for c in row]
            if any("isin" in c for c in low) and any("categor" in c for c in low):
                hi, ii = k, next(j for j, c in enumerate(low) if "isin" in c)
                ci = max(j for j, c in enumerate(low) if "categor" in c)
                break
        if hi is None:
            continue
        for row in rows[hi + 1:]:
            if len(row) <= max(ii, ci):
                continue
            isin = str(row[ii]).strip().upper()
            cat = str(row[ci]).lower()
            if len(isin) == 12 and isin.startswith("IN"):
                out[isin] = "L" if "large" in cat else "M" if "mid" in cat else "S" if "small" in cat else None
    if len(out) < 500:
        raise RuntimeError(f"market-cap list looks too short ({len(out)} rows)")
    MCAP.parent.mkdir(parents=True, exist_ok=True)
    MCAP.write_text(json.dumps({"period": f"{period} {year}".strip(), "source": url, "isin": out}, separators=(",", ":")))
    log(f"[mcap] {len(out)} companies, {period} {year}")


def main(argv):
    cmd = argv[0] if argv else "fetch"
    if cmd == "pending":
        try:
            if not MCAP.exists() or (time.time() - MCAP.stat().st_mtime) > 20 * 86400:
                marketcap()
        except Exception as e:  # noqa: BLE001
            log(f"[mcap] could not refresh the market-cap list: {e}")
        n = len(pending(load_state()))
        log(f"[pf] {n} fund houses still need {expected_month()}")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as f:
                f.write(f"pending={n}\n")
        return
    if cmd == "marketcap":
        marketcap()
        return
    if cmd == "diagnose":
        run(diagnose=True, only=argv[1] if len(argv) > 1 else None)
        return
    try:
        if not MCAP.exists() or (time.time() - MCAP.stat().st_mtime) > 20 * 86400:
            marketcap()
    except Exception as e:  # noqa: BLE001
        log(f"[mcap] could not refresh the market-cap list: {e}")
    run(only=argv[1] if len(argv) > 1 else None)


if __name__ == "__main__":
    main(sys.argv[1:])
