"""Pack site/data into a few files for the private "NS fund tools" page.

  python scripts/pack_page.py <site/data folder> <page folder>

Writes <page>/data/funds.json, packs.json, d-0..9.json (returns, falls, ratios) and p-0..4.json (holdings).
packs.json says which file holds each category. It stops with an error if the data looks incomplete.
"""
import json
import shutil
import sys
from pathlib import Path


def spread(files, n):
    bins = [[0, []] for _ in range(n)]
    for f in sorted(files, key=lambda f: -f.stat().st_size):
        b = min(bins, key=lambda b: b[0])
        b[0] += f.stat().st_size
        b[1].append(f)
    return [b[1] for b in bins]


def main(src, page):
    src, out = Path(src), Path(page) / "data"
    j = json.loads((src / "funds.json").read_text())
    n, h = len(j["funds"]), sum(1 for f in j["funds"] if f.get("pm"))
    if n < 1500 or h < 1000:
        raise SystemExit(f"Data looks incomplete: {n} funds, {h} with holdings. Page not updated.")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shutil.copy(src / "funds.json", out / "funds.json")
    ids = {c["id"] for c in j["meta"]["cats"]}
    where = {"d": {}, "p": {}}
    for kind, count, cut in (("d", 10, len("-R.json")), ("p", 5, len(".json"))):
        for i, part in enumerate(spread([f for f in (src / kind).glob("*.json") if f.name[:-cut] in ids], count)):
            pack = {f.name[:-cut]: json.loads(f.read_text()) for f in sorted(part)}
            (out / f"{kind}-{i}.json").write_text(json.dumps(pack, separators=(",", ":"), ensure_ascii=False))
            where[kind].update({k: i for k in pack})
    (out / "packs.json").write_text(json.dumps(where, separators=(",", ":")))
    print(f"{n} funds, {h} with holdings, NAVs up to {j['meta']['asOf']}, {len(list(out.iterdir()))} files")


main(*sys.argv[1:3])
