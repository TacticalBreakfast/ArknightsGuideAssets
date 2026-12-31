#!/usr/bin/env python3
"""Save yituliu's operator statistics (who owns, promotes and masters whom on CN)
as processed/m3_rates.json.

Source: the API behind https://ark.yituliu.cn/survey/operator-progression-statistics,
built from accounts CN players upload to the site. It needs no login, but it's
unofficial: it exists for their own page and can change without notice. Their
content is CC BY-NC 4.0, so anything showing these numbers must credit them with
a link. It only ever gives current totals, with no date and no history; past
numbers are only in this file's git history.

Output:
  source, licence   for the credit line
  updated           the day the numbers last changed (UTC)
  operators         {char id: {...}}, every operator yituliu has, as player counts:
    sample    players whose upload is recent enough to know this operator
              (so newer operators have a smaller one)
    own       of those, how many own them
    e2        of the owners, how many have them at Elite 2
    m3        [S1, S2, S3] at M3, one entry per skill that can be mastered
    modules   {type: [n1, n2, n3]}: how many have the module at exactly level 1,
              2 and 3. Types: X, Y and D (delta). Only modules that exist,
              so a real 0 differs from "has none". The ones that only work
              in IS or RA are left out: they're cheap or free, and an
              operator can have several.

If the reply fails or looks wrong (see check()), nothing is written and the
script exits 1, which fails the workflow run and sends the email. The last good
file stays in place. If no number changed, the file is left alone.
"""

import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

URL = "https://auth.yituliu.cn/open/ak-operator-statistics/result"
SOURCE = "https://ark.yituliu.cn/survey/operator-progression-statistics"
LICENCE = "CC BY-NC 4.0"
OUTPUT_PATH = Path("processed/m3_rates.json")
ATTEMPTS = 3
MIN_OPERATORS = 400   # 443 as of writing, and it only grows
MODULE_FIELDS = {"X": "modX", "Y": "modY", "D": "modD"}   # by typeName2; IS and RA ones are A and B


def load_json(path: str):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def fetch() -> list:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = json.load(resp)
            if payload.get("code") != 200 or not isinstance(payload.get("data"), list):
                raise ValueError(f"unexpected reply: {str(payload)[:200]}")
            return payload["data"]
        except (OSError, ValueError, AttributeError) as e:
            print(f"Attempt {attempt}/{ATTEMPTS} failed: {e}", file=sys.stderr)
            if attempt < ATTEMPTS:
                time.sleep(20 * attempt)
    raise SystemExit("ERROR: yituliu's statistics couldn't be fetched; keeping the last file.")


def game_modules(tables: dict, char_id: str) -> list:
    """The X / Y / D modules the operator has."""
    has = {tables["equipDict"][e]["typeName2"] for e in tables["charEquip"].get(char_id, [])}
    return [kind for kind in MODULE_FIELDS if kind in has]


def convert(raw: list, characters: dict, equips: dict) -> dict:
    operators = {}
    for r in raw:
        char_id = r["charId"]
        char = characters.get(char_id)
        if char is None:
            print(f"Skipped {char_id}: not in excel-cn yet")
            continue
        # "Rank 3" is the third mastery step; 3-stars and below have none.
        # Counts for a level are missing when nobody has it.
        skills = [s for s in char["skills"] if s.get("levelUpCostCond")]
        operators[char_id] = {
            "sample": r["sampleSize"],
            "own": r["own"],
            "e2": r["elite"].get("2", 0),
            "m3": [r[f"skill{i}"].get("3", 0) for i in range(1, len(skills) + 1)],
            "modules": {kind: [r[MODULE_FIELDS[kind]].get(str(n), 0) for n in (1, 2, 3)]
                        for kind in game_modules(equips, char_id)},
        }
    return dict(sorted(operators.items()))


def check(new: dict, old: dict) -> list:
    """What's wrong with the numbers, if anything."""
    problems = []
    if len(new) < MIN_OPERATORS:
        problems.append(f"only {len(new)} operators")
    if missing := sorted(set(old) - set(new)):
        problems.append(f"{len(missing)} operators are gone: {', '.join(missing[:10])}")
    for char_id, op in new.items():
        parts = [op["e2"], *op["m3"], *(sum(levels) for levels in op["modules"].values())]
        if not 0 <= op["own"] <= op["sample"] or min(parts) < 0 or max(parts) > op["own"]:
            problems.append(f"{char_id} has impossible counts: {op}")
    if old and new:
        before, after = (max(op["sample"] for op in ops.values()) for ops in (old, new))
        if after < before / 2:
            problems.append(f"the sample fell from {before} to {after} players")
    # A renamed field would read as 0 everywhere.
    for name, total in (("E2", sum(op["e2"] for op in new.values())),
                        ("M3", sum(sum(op["m3"]) for op in new.values())),
                        ("module", sum(sum(map(sum, op["modules"].values())) for op in new.values()))):
        if new and not total:
            problems.append(f"every {name} count is 0")
    return problems


def write(operators: dict) -> None:
    head = {"source": SOURCE, "licence": LICENCE,
            "updated": datetime.now(timezone.utc).date().isoformat()}
    # One operator per line, so a diff shows who changed.
    lines = [f"    {json.dumps(k)}: {json.dumps(v)}" for k, v in operators.items()]
    text = json.dumps(head, indent=2)[:-2] + ',\n  "operators": {\n' + ",\n".join(lines) + "\n  }\n}\n"
    json.loads(text)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(text, encoding="utf-8")


def main() -> None:
    old = load_json(str(OUTPUT_PATH))["operators"] if OUTPUT_PATH.exists() else {}
    characters = {**load_json("excel-cn/character_table.json"),
                  **load_json("excel-cn/char_patch_table.json")["patchChars"]}
    try:
        new = convert(fetch(), characters, load_json("excel-cn/uniequip_table.json"))
    except (KeyError, TypeError, AttributeError) as e:
        raise SystemExit(f"ERROR: yituliu's reply has changed shape ({type(e).__name__}: {e}); keeping the last file.")
    if problems := check(new, old):
        raise SystemExit("ERROR: the numbers look wrong; keeping the last file.\n  " + "\n  ".join(problems[:20]))
    if new == old:
        print("No numbers changed.")
        return
    write(new)
    print(f"Saved {len(new)} operators, {max(op['sample'] for op in new.values())} players.")


if __name__ == "__main__":
    main()
