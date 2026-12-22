"""Portfolio files RK downloads by hand, for fund houses whose sites do not serve the robot.

  OWN_KEY=... python scripts/own_files.py lock <folder with Excel files>   read them and keep them, locked, in kept/own-files.enc
  OWN_KEY=... python scripts/own_files.py add <data folder>                put them into funds.json and p/*.json

Only funds that have no holdings yet, or older ones, are filled in. The same checks apply as for the robot's files.
"""
import gzip
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import portfolio_build as PB  # noqa: E402
import portfolio_parse as PP  # noqa: E402

KEPT = PB.ROOT / "kept" / "own-files.enc"
# how the files of each fund house are named; the title inside the file is the second try
HOUSES = [("HSBC Mutual Fund", r"\bhsbc\b"), ("PGIM India Mutual Fund", r"\bpgim\b"), ("WhiteOak Capital Mutual Fund", r"\bwoc\b|whiteoak"),
          ("Old Bridge Mutual Fund", r"\bobmf\b|old ?bridge"), ("Kotak Mahindra Mutual Fund", r"\bkotak\b"), ("Tata Mutual Fund", r"\btata\b"),
          ("Edelweiss Mutual Fund", r"edelweiss"), ("Union Mutual Fund", r"\bunion\b"), ("Canara Robeco Mutual Fund", r"canara"),
          ("Mahindra Manulife Mutual Fund", r"manulife"), ("Navi Mutual Fund", r"\bnavi\b"), ("AlphaGrep Mutual Fund", r"alphagrep")]


def crypt(data: bytes, *mode: str) -> bytes:
    if not os.environ.get("OWN_KEY"):
        raise SystemExit("FAILED: OWN_KEY is not set, so RK's own files cannot be opened. Page not updated.")
    r = subprocess.run(["openssl", "enc", *mode, "-aes-256-cbc", "-pbkdf2", "-salt", "-pass", "env:OWN_KEY"], input=data, capture_output=True)
    if r.returncode:
        raise SystemExit("FAILED: RK's own files could not be opened or locked: " + r.stderr.decode()[:200])
    return r.stdout


def kept() -> dict:
    return json.loads(gzip.decompress(crypt(KEPT.read_bytes(), "-d"))) if KEPT.exists() else {}


def lock(folder: str) -> None:
    store = kept()                                      # {month: {fund house: [schemes]}}
    n = Counter()
    for f in sorted(p for p in Path(folder).rglob("*") if p.suffix.lower() in PP.EXCEL + (".zip",) and not p.name.startswith(".")
                    and "__MACOSX" not in p.parts):
        schemes = [s for s in PP.parse_file(f) if s["ok"]]
        words = re.sub(r"[_\-]+", " ", f.name) + " | " + " | ".join(s["name"] for s in schemes)
        house = next((h for h, rx in HOUSES if re.search(rx, words, re.I)), None)
        if not house or not schemes:
            print("not used:", f.name, "- no fund house found" if not house else "- no complete portfolio found")
            continue
        for s in schemes:
            m = (s.get("date") or "")[:7] or PP.name_month(s["src"])
            if not PP.real_month(m) or (s.get("date") and not PP.month_end(s["date"])):
                print("not used:", f.name, "- date", s.get("date") or m)
                continue
            lst = store.setdefault(m, {}).setdefault(house, [])
            lst[:] = [x for x in lst if (x["src"], x["sheet"], x["name"]) != (s["src"], s["sheet"], s["name"])] + [s]
            n[(house, m)] += 1
    for m in sorted(store)[:-3]:                        # three months are enough
        del store[m]
    KEPT.parent.mkdir(exist_ok=True)
    KEPT.write_bytes(crypt(gzip.compress(json.dumps(store, separators=(",", ":")).encode())))
    print(dict(n), KEPT.stat().st_size, "bytes")


def add(data: str) -> None:
    store = kept()
    if not store:
        return
    data = Path(data)
    j = json.loads((data / "funds.json").read_text())
    amcs, cats = j["meta"]["amcs"], j["meta"]["cats"]
    newest = {h: m for m in sorted(store) for h in store[m]}
    todo = [f for f in j["funds"] if amcs[f["a"]] in newest and (f.get("pm") or "") < newest[amcs[f["a"]]]]
    with tempfile.TemporaryDirectory() as t:
        for m, houses in store.items():
            (Path(t) / m).mkdir()
            for h, schemes in houses.items():
                (Path(t) / m / (PB.amc_key(h) + ".json")).write_text(json.dumps({"amc": h, "month": m, "schemes": schemes}))
        PB.STORE, PB.MCAP = Path(t), data.parent / "check" / "marketcap.json"
        if not PB.load_mcap()[0]:
            raise SystemExit("FAILED: AMFI's large/mid/small cap list is missing. Page not updated.")
        summary, detail, _ = PB.attach(todo, amcs)
    by_cat = defaultdict(dict)
    for f in todo:
        if f["id"] in summary:
            f.update(summary[f["id"]])
            by_cat[cats[f["c"]]["id"]][str(f["id"])] = detail[f["id"]]
    for c, new in by_cat.items():
        p = data / "p" / f"{c}.json"
        old = json.loads(p.read_text()) if p.exists() else {}
        p.write_text(json.dumps({**old, **new}, separators=(",", ":"), ensure_ascii=False))
    (data / "funds.json").write_text(json.dumps(j, separators=(",", ":"), ensure_ascii=False))
    print("Added from RK's own files:", dict(Counter(amcs[f["a"]] for f in todo if f["id"] in summary)),
          "| still without:", [f["n"] for f in todo if f["id"] not in summary])


{"lock": lock, "add": add}[sys.argv[1]](sys.argv[2])
