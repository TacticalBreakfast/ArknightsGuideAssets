#!/usr/bin/env python3
"""Maintain processed/gold_shop.json: the EN headhunting banners that decide
which operators the Distinction ("gold") Certificate shop sells.

EN and JP run the same banners, under ids that differ only in the language code,
and JP's data usually arrives some hours sooner. So a banner is added as soon as
JP has it, under its EN id and with its EN times worked out from JP's. Once
excel-en/gacha_table.json has the banner too, everything there replaces JP's.

Sources, by banner:
  Kernel (all types)   gacha_table.json lists the operators.
  Recall (both pools)  same.
  Normal Standard      operators only exist as pictures. The JP banner's sprites
                       (gacha-jp/, from fetch_gacha_images.py) include one name
                       plate per operator, which are read with local OCR and
                       matched to JP operator names.
                       Banners from before pictures were kept come from
                       gamedata-manual/gold_shop_history.csv instead.
  Corrections          gamedata-manual/gold_shop_overrides.csv. Wins over all.

Output: {"schema", "server", "banners": [...], "attention": [...]}, banners
newest first. Operators are character ids. Each banner has:
  id, pool ("standard"/"kernel"), start, end (UTC)
  estimated_times  true while start and end are worked out from JP's. Left out
             once they come from EN's own data
  type       "normal"    rotating banner with one shop 6* and one shop 5*
             "locating"  player picks from `choices`, shop operators included
             "recall"    yearly; first 6* is a new one from `guarantee`. The
                         Kernel one replaces the normal Kernel banner, and there
                         is no Kernel shop meanwhile; the Standard one runs
                         alongside a normal Standard banner.
  shop       {"six", "five"}: the shop operators. null unless type is "normal"
  off        {"six": [...], "five": [...]}: the banner's other operators
  image      only if name plates were read: what they said, before any
             override. "five" is in left-to-right order.
  source     operators  "game", "image", "history", "override" (it names an
                        operator the source doesn't) or "missing"
             shop_five  "game", "history", "assumed" (middle of the picture)
                        or "override"

Reading a Standard banner:
  * The sprite "char2" is always the shop 6*'s art (E0/E1), and "char1" the
    other one's (E2). Which *name plate* belongs to which varies, so plates are
    paired with the nearest art using layout.json. Cross-check: E2 art covers
    far more pixels.
  * Nothing in the files marks the shop 5*. It's nearly always the middle one of
    the three, so that is assumed; the exceptions (3 of the first 183 banners)
    need an override.

gold_shop_overrides.csv: ONLY banners the script would otherwise get wrong. New
banners need no row, and neither does a correct "assumed" shop 5*. One row per
banner id, operators by EN name, filling in just the cells to change; `note`
says why. A bad row (unknown name or id, wrong rarity, repeated operator) stops
the script before anything is written.

gold_shop_history.csv: the site maintainer's own record of every Standard banner
from launch to Dec 2026. Closed: new banners don't go here. Typos can be fixed in
place. Checked like the overrides.

`attention` lists what needs a person: unreadable plates, missing pictures,
sources that disagree about who is on a banner (until there's an override), an
override naming someone the source doesn't have, and banner types never seen
before.

Banners are never dropped, even once the game data or CDN no longer has them,
and a picture's reading is kept after its sprites are gone. The file is only
written if something changed.

Usage: parse_gold_shop.py [--images DIR ...] [--summary FILE] [--await-pictures]
  --images   more folders of banner sprites to read (e.g. from git history), in
             the layout of gacha-jp/dyn/[[jp]]/ui/gacha
  --summary  write a commit message describing the changes to FILE
  --await-pictures  the JP pictures may still be on their way: leave out a new
             Standard banner that has none, instead of listing it under attention
Reading pictures needs rapidocr and onnxruntime; without them, banners already
read keep their stored reading.
"""

import argparse
import csv
import difflib
import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

GACHA_PATH = Path("excel-en/gacha_table.json")
CHARACTERS_PATH = Path("excel-en/character_table.json")
JP_GACHA_PATH = Path("excel-jp/gacha_table.json")
JP_CHARACTERS_PATH = Path("excel-jp/character_table.json")
OVERRIDES_PATH = Path("gamedata-manual/gold_shop_overrides.csv")
HISTORY_PATH = Path("gamedata-manual/gold_shop_history.csv")
IMAGES_DIR = Path("gacha-jp") / "dyn" / "[[jp]]" / "ui" / "gacha"
OUTPUT_PATH = Path("processed/gold_shop.json")

# gachaRuleType -> (pool, type). A future third pool is a new line here.
BANNER_TYPES = {
    "DOUBLE": ("standard", "normal"),
    "ATTAIN": ("standard", "recall"),
    "CLASSIC": ("kernel", "normal"),
    "CLASSIC_DOUBLE": ("kernel", "normal"),
    "FESCLASSIC": ("kernel", "locating"),
    "CLASSIC_ATTAIN": ("kernel", "recall"),
}
# Before DOUBLE existed (Aug 2025), Standard banners shared NORMAL with new
# operators' and Joint Operation banners; only their name tells them apart. Not
# trusted since: CN has reused the name for NORMAL banners beside a DOUBLE.
OLD_STANDARD_TYPE = "NORMAL"
OLD_STANDARD_UNTIL = datetime(2025, 8, 29, tzinfo=timezone.utc)
OLD_STANDARD_NAME = "Rare Operators useful in all kinds of stages"
# Banners that never affect the gold shop: new units, limited, collabs,
# Orienteering, returning players' (11 on EN, BACKFLOW on CN), and Stronghold
# Headhunting (GACHAWITHSPECIFIED6; CN, Nov 2026), which ran beside the normal
# Standard banners with a list of ten 6* and no shop operators of its own.
IGNORED_TYPES = {"SINGLE", "LIMITED", "LINKAGE", "SPECIAL", "BACKFLOW", "11", "GACHAWITHSPECIFIED6"}

# The first banner's openTime is a placeholder (1 Jan); EN launched on this day.
EN_LAUNCH = datetime(2020, 1, 16, tzinfo=timezone.utc)

# EN banners of the types above open and close this long after JP's. Only two of
# them ever opened at another offset (a Kernel one 10 h, a Standard Recall 21 h).
EN_AFTER_JP = timedelta(hours=16)

CSV_FIELDS = ["banner_id", "shop_six", "shop_five", "off_six", "off_five_1", "off_five_2", "note"]

# A plate's text must be at least this close to an operator's name, and this
# much closer than to the runner-up, unless it is exactly the name.
MIN_MATCH = 0.8
MIN_MARGIN = 0.15


class CsvError(Exception):
    pass


# --- Operators ---------------------------------------------------------------

def fold(name: str) -> str:
    name = unicodedata.normalize("NFKD", name.translate(str.maketrans("łŁøØ", "lLoO")))
    return re.sub(r"[\W_]", "", "".join(c for c in name if not unicodedata.combining(c))).lower()


class Operators:
    """5* and 6* operators by EN name, and by JP name for reading plates."""

    def __init__(self, table: dict, jp_table: dict):
        self.names, self.rarity, self.by_name, self.by_jp_name = {}, {}, {}, {}
        for char_id, char in table.items():
            rarity = int(str(char["rarity"]).removeprefix("TIER_"))
            # Unobtainable entries (Integrated Strategies stand-ins) share names
            # with real operators.
            if not char_id.startswith("char_") or rarity < 5 or char.get("isNotObtainable"):
                continue
            self.names[char_id] = char["name"]
            self.rarity[char_id] = rarity
            self.by_name.setdefault(fold(char["name"]), []).append(char_id)
            if char_id in jp_table:
                self.by_jp_name.setdefault(fold(jp_table[char_id]["name"]), []).append(char_id)

    def name(self, char_id: str) -> str:
        return self.names.get(char_id, char_id)

    def exact(self, name: str, rarity: int) -> str:
        ids = self.by_name.get(fold(name), [])
        if not ids:
            close = difflib.get_close_matches(fold(name), self.by_name, 1, 0.6)
            hint = f" (did you mean {self.name(self.by_name[close[0]][0])}?)" if close else ""
            raise CsvError(f"no 5* or 6* operator named {name!r}{hint}")
        if len(ids) > 1:
            raise CsvError(f"{name!r} could be {' or '.join(ids)}")
        if self.rarity[ids[0]] != rarity:
            raise CsvError(f"{name} is a {self.rarity[ids[0]]}*, not a {rarity}*")
        return ids[0]

    def closest(self, text: str, rarity: int) -> str | None:
        """The operator whose JP name the OCR text is, or None if unsure."""
        key = fold(text)
        if not key:
            return None
        names = {name: ids[0] for name, ids in self.by_jp_name.items() if name and self.rarity[ids[0]] == rarity}
        # A perfect reading needs no margin: some names are nearly the same as
        # another one (Lin and Ling, SilverAsh and his alternate).
        if key in names:
            return names[key]
        best, runner_up = sorted(
            ((difflib.SequenceMatcher(None, key, name).ratio(), char_id) for name, char_id in names.items()),
            reverse=True)[:2]
        if best[0] < MIN_MATCH or best[0] - runner_up[0] < MIN_MARGIN:
            return None
        return best[1]


# --- Pictures ----------------------------------------------------------------

def load_ocr():
    """The text recognizer, or None if its packages aren't installed."""
    try:
        import logging

        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        from rapidocr import RapidOCR
    except ImportError:
        return None
    engine = RapidOCR()
    logging.getLogger("RapidOCR").setLevel(logging.ERROR)
    return engine


def plate_text(engine, path: Path) -> str:
    """Read the operator name off a plate: a row of stars, and under it a square
    class icon followed by the name, all white on transparent. Only the name is
    handed to the recognizer; its own text detection misses short names."""
    import numpy as np
    from PIL import Image

    img = Image.open(path).convert("RGBA")
    pixels = np.array(img)
    white = (pixels[..., 3] > 200) & (pixels[..., :3].min(axis=-1) > 200)

    # The emptiest line around the middle separates stars from name.
    per_row = white.sum(axis=1)
    split = min(range(int(img.height * 0.3), int(img.height * 0.62)), key=lambda y: per_row[y])
    rows = np.flatnonzero(white[split:].any(axis=1))
    if not len(rows):
        return ""
    top, bottom = split + rows[0], split + rows[-1]
    columns = white[top:bottom + 1].any(axis=0)
    left, right = np.flatnonzero(columns)[[0, -1]]
    # The icon is about as wide as the line is tall; the name starts after the
    # first gap past most of that.
    height = bottom - top
    name_left = next((x for x in range(left + int(height * 0.6), right) if not columns[x]), left + height)

    backed = Image.new("RGBA", img.size, (40, 40, 40, 255))
    backed.alpha_composite(img)
    crop = backed.convert("RGB").crop((
        max(0, int(name_left) - 1), max(0, int(top) - 4),
        min(img.width, int(right) + 6), min(img.height, int(bottom) + 6)))
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    result = engine(np.array(crop)[:, :, ::-1], use_det=False, use_cls=False)
    return (result.txts or ("",))[0]


def sprite_centers(layout: dict) -> dict:
    from build_banner_images import collect_draws

    width, height = layout["sizeDelta"]
    root = (-layout["pivot"][0] * width, -layout["pivot"][1] * height, width, height)
    draws = []
    for child in layout.get("children", []):
        collect_draws(child, root, (0.0, 0.0), tuple(layout["scale"]), draws)
    return {d["sprite"]: d["x"] + d["w"] / 2 for d in draws}


def read_banner(engine, folder: Path, ops: Operators) -> tuple[dict | None, list]:
    """(reading, problems) for one Standard banner's sprites."""
    import numpy as np
    from PIL import Image

    needed = ["char1.png", "char2.png", "layout.json", *(f"name{i}.png" for i in range(1, 6))]
    missing = [name for name in needed if not (folder / name).exists()]
    if missing:
        return None, [f"picture files missing: {', '.join(missing)}"]

    x = sprite_centers(json.loads((folder / "layout.json").read_text(encoding="utf-8")))
    unplaced = [s for s in ("char1", "char2", "name1", "name2", "name3", "name4", "name5") if s not in x]
    if unplaced:
        return None, [f"not placed in the banner's layout: {', '.join(unplaced)}"]

    problems, plates = [], {}
    for i in range(1, 6):
        text = plate_text(engine, folder / f"name{i}.png")
        plates[f"name{i}"] = ops.closest(text, 6 if i <= 2 else 5)
        if plates[f"name{i}"] is None:
            problems.append(f"couldn't match name{i}.png to a {6 if i <= 2 else 5}* (read {text!r})")
    if problems:
        return None, problems
    if len(set(plates.values())) < 5:
        return None, ["the same operator was read twice: " + ", ".join(ops.name(c) for c in plates.values())]

    straight = abs(x["char1"] - x["name1"]) + abs(x["char2"] - x["name2"])
    crossed = abs(x["char1"] - x["name2"]) + abs(x["char2"] - x["name1"])
    off_plate, shop_plate = ("name1", "name2") if straight < crossed else ("name2", "name1")

    area = {s: int((np.array(Image.open(folder / f"{s}.png").convert("RGBA"))[..., 3] > 0).sum())
            for s in ("char1", "char2")}
    if area["char1"] <= area["char2"]:
        problems.append(f"the shop 6* may be {ops.name(plates[off_plate])}, not {ops.name(plates[shop_plate])}: "
                        "the art sizes are the wrong way round")

    return {
        "shop_six": plates[shop_plate],
        "off_six": plates[off_plate],
        "five": [plates[p] for p in sorted(("name3", "name4", "name5"), key=x.get)],
    }, problems


# --- Hand-made files ---------------------------------------------------------

def load_csv(path: Path, ops: Operators, known_ids: dict) -> dict:
    """banner id -> {field: char id or None}. Raises CsvError listing every
    bad row. known_ids: banner id -> type."""
    if not path.exists():
        return {}
    rows, errors = {}, []
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames not in (CSV_FIELDS, CSV_FIELDS[:-1]):  # `note` is optional
            raise CsvError(f"{path}: columns must be {','.join(CSV_FIELDS)}")
        for row in reader:
            banner_id = (row["banner_id"] or "").strip()
            where = f"{path}:{reader.line_num} {banner_id}"
            try:
                if banner_id not in known_ids:
                    raise CsvError("no such banner")
                if known_ids[banner_id] != "normal":
                    raise CsvError(f"a {known_ids[banner_id]} banner has no shop operators to set")
                if banner_id in rows:
                    raise CsvError("listed twice")
                parsed = {}
                for field in CSV_FIELDS[1:6]:
                    name = (row[field] or "").strip()
                    parsed[field] = ops.exact(name, 6 if field.endswith("six") else 5) if name else None
                filled = [c for c in parsed.values() if c]
                if len(set(filled)) < len(filled):
                    raise CsvError("the same operator is listed twice")
                if bool(parsed["off_five_1"]) != bool(parsed["off_five_2"]):
                    raise CsvError("fill in both off_five cells or neither")
                rows[banner_id] = parsed
            except CsvError as e:
                errors.append(f"{where}: {e}")
    if errors:
        raise CsvError("\n".join(errors))
    return rows


# --- Banners -----------------------------------------------------------------

def utc(epoch: int) -> str:
    return max(datetime.fromtimestamp(epoch, timezone.utc), EN_LAUNCH).strftime("%Y-%m-%dT%H:%MZ")


def en_id(jp_id: str) -> str:
    return jp_id.upper().replace("_JP_", "_EN_")


def with_jp(pools: list, jp_pools: list) -> list:
    """EN's banners, plus the ones only JP has so far as they will be on EN.
    (JP's old NORMAL banners need no care: classify() knows Standard ones by
    their EN name, so it ignores them.)"""
    known = {p["gachaPoolId"] for p in pools}
    shift = int(EN_AFTER_JP.total_seconds())
    return pools + [
        {**p, "gachaPoolId": en_id(p["gachaPoolId"]), "openTime": p["openTime"] + shift,
         "endTime": p["endTime"] + shift, "estimated": True}
        for p in jp_pools if en_id(p["gachaPoolId"]) not in known]


def classify(pool: dict) -> tuple | None:
    """(pool, type), None if the banner doesn't matter here, or raises KeyError
    for a banner type never seen before."""
    rule = str(pool["gachaRuleType"])
    if rule == OLD_STANDARD_TYPE:
        old_standard = (pool["gachaPoolName"].strip() == OLD_STANDARD_NAME
                        and pool["openTime"] < OLD_STANDARD_UNTIL.timestamp())
        return ("standard", "normal") if old_standard else None
    if rule in IGNORED_TYPES:
        return None
    return BANNER_TYPES[rule]


def normal_banner(base: dict, listed: dict | None, source: str, shop_five_source: str,
                  override: dict | None, ops: Operators, problems: list) -> dict:
    """A rotating banner. listed: {"shop_six", "off_six", "shop_five", "five"}
    from the game data, picture or history; `five` is all three."""
    override = override or {}
    listed = listed or {}

    shop_six = override.get("shop_six") or listed.get("shop_six")
    off_six = override.get("off_six") or next(
        (c for c in (listed.get("off_six"), listed.get("shop_six")) if c and c != shop_six), None)
    shop_five = override.get("shop_five") or listed.get("shop_five")
    if override.get("off_five_1"):
        off_five = [override["off_five_1"], override["off_five_2"]]
    else:
        off_five = [c for c in listed.get("five", []) if c not in (shop_six, off_six, shop_five)]

    operators = [c for c in (shop_six, off_six, shop_five, *off_five) if c]
    if not listed:
        source = shop_five_source = "missing"
    extra = set(operators) - {listed.get("shop_six"), listed.get("off_six"), *listed.get("five", [])}
    if extra:
        source = "override"
        if listed:
            problems.append(f"the override has {', '.join(sorted(ops.name(c) for c in extra))}, "
                            "who isn't on this banner according to its other source")
    if operators and (len(set(operators)) != 5 or len(off_five) != 2
                      or any(ops.rarity.get(c, r) != r for c, r in
                             ((shop_six, 6), (off_six, 6), (shop_five, 5), *((c, 5) for c in off_five)))):
        problems.append("doesn't come to two 6* and three 5*")

    return {
        **base,
        "shop": {"six": shop_six, "five": shop_five},
        "off": {"six": [off_six] if off_six else [], "five": off_five},
        "source": {"operators": source, "shop_five": "override" if override.get("shop_five") else shop_five_source},
    }


def build(pools: list, previous: dict, overrides: dict, history: dict, readings: dict,
          ops: Operators, await_pictures: bool = False) -> tuple[list, list]:
    banners, attention = {}, []
    # Banners the game data no longer has are rebuilt from the stored entry.
    current = {p["gachaPoolId"]: p for p in pools}
    for banner_id in [*previous, *(i for i in current if i not in previous)]:
        problems = []
        pool, old = current.get(banner_id), previous.get(banner_id)
        if pool:
            try:
                kind = classify(pool)
            except KeyError:
                attention.append({"id": banner_id, "problem":
                                  f"new banner type {pool['gachaRuleType']!r} ({pool['gachaPoolName'].strip()}): add it to "
                                  "BANNER_TYPES or IGNORED_TYPES in parse_gold_shop.py"})
                continue
            if kind is None:
                continue
            base = {"id": banner_id, "pool": kind[0], "type": kind[1],
                    "start": utc(pool["openTime"]), "end": utc(pool["endTime"]),
                    **({"estimated_times": True} if pool.get("estimated") else {})}
            meta = pool.get("dynMeta") or {}
        else:
            base = {k: old[k] for k in ("id", "pool", "type", "start", "end", "estimated_times") if k in old}
            meta = {}

        if base["type"] != "normal":
            field, value = (("choices", None), ("guarantee", None))[base["type"] == "recall"]
            if field == "choices" and "rarityPickCharDict" in meta:
                value = {"six": meta["rarityPickCharDict"]["TIER_6"], "five": meta["rarityPickCharDict"]["TIER_5"]}
            elif field == "guarantee" and "attainRare6CharList" in meta:
                value = meta["attainRare6CharList"]
            elif old:
                value = old.get(field)
            if not value:
                problems.append("its operators aren't in the game data")
            banner = {**base, "shop": None, field: value, "source": {"operators": "game" if value else "missing"}}
        else:
            image, override, recorded = None, overrides.get(banner_id), history.get(banner_id)
            if recorded:
                recorded = {**recorded, "five": [recorded[f] for f in ("shop_five", "off_five_1", "off_five_2")]}
            if meta.get("main6RarityCharId"):
                listed = {"shop_six": meta["main6RarityCharId"], "off_six": meta["sub6RarityCharId"],
                          "shop_five": meta["rare5CharList"][0], "five": meta["rare5CharList"]}
                source = shop_five_source = "game"
            elif old and old["source"]["operators"] == "game":
                # No longer in the game data.
                listed = {"shop_six": old["shop"]["six"], "off_six": old["off"]["six"][0],
                          "shop_five": old["shop"]["five"], "five": [old["shop"]["five"], *old["off"]["five"]]}
                source, shop_five_source = "game", old["source"]["shop_five"]
            else:
                image, image_problems = readings.get(banner_id, (None, []))
                if image is None and old and old.get("image"):
                    image, image_problems = old["image"], []
                if image:
                    problems += image_problems
                    listed = {**image, "shop_five": image["five"][1]}
                    source, shop_five_source = "image", "assumed"
                    if recorded:
                        if recorded["shop_five"] in image["five"]:
                            listed["shop_five"], shop_five_source = recorded["shop_five"], "history"
                        differ = ({recorded["shop_six"], recorded["off_six"], *recorded["five"]}
                                  ^ {image["shop_six"], image["off_six"], *image["five"]})
                        if (differ or recorded["shop_six"] != image["shop_six"]) and not override:
                            problems.append("the picture and the history file disagree about "
                                            + ", ".join(sorted(ops.name(c) for c in differ or {recorded["shop_six"]})))
                else:
                    listed, source, shop_five_source = recorded, "history", "history"
                    if not recorded and not (override and all(override[f] for f in CSV_FIELDS[1:6])):
                        if await_pictures and not old and banner_id not in readings:
                            print(f"{banner_id}: left out until its pictures arrive")
                            continue
                        problems += image_problems or ["no picture to read its operators from"]
            banner = normal_banner(base, listed, source, shop_five_source, override, ops, problems)
            if image:
                banner = {**{k: v for k, v in banner.items() if k != "source"}, "image": image, "source": banner["source"]}
        banners[banner_id] = banner
        attention += [{"id": banner_id, "problem": p} for p in problems]

    ordered = sorted(banners.values(), key=lambda b: (b["start"], b["id"]), reverse=True)
    return ordered, sorted(attention, key=lambda a: a["id"])


# --- Output ------------------------------------------------------------------

def encode(value, indent: int = 0) -> str:
    """JSON with short objects and lists on one line, and long lists wrapped."""
    line = json.dumps(value, ensure_ascii=False)
    if not isinstance(value, (dict, list)) or (len(line) + indent <= 110 and not (
            isinstance(value, dict) and "id" in value and "pool" in value)):
        return line
    pad = " " * (indent + 2)
    if isinstance(value, dict):
        body = ",\n".join(f"{pad}{json.dumps(k)}: {encode(v, indent + 2)}" for k, v in value.items())
        return "{\n" + body + "\n" + " " * indent + "}"
    if all(isinstance(v, str) for v in value):
        lines, current = [], ""
        for v in value:
            item = json.dumps(v, ensure_ascii=False) + ", "
            if current and len(current) + len(item) + indent > 110:
                lines.append(current.rstrip())
                current = ""
            current += item
        lines.append(current.removesuffix(", "))
        body = "\n".join(pad + text for text in lines)
    else:
        body = ",\n".join(pad + encode(v, indent + 2) for v in value)
    return "[\n" + body + "\n" + " " * indent + "]"


def describe(banner: dict, ops: Operators) -> str:
    if banner["type"] == "locating" and banner["choices"]:
        return f"choice of {len(banner['choices']['six'])} 6* and {len(banner['choices']['five'])} 5*"
    if banner["type"] == "recall" and banner["guarantee"]:
        return f"Recall, {len(banner['guarantee'])} 6*"
    if not banner["shop"] or not banner["shop"]["six"]:
        return "operators unknown"
    assumed = " (assumed: check the shop)" if banner["source"]["shop_five"] == "assumed" else ""
    return f"{ops.name(banner['shop']['six'])}, {ops.name(banner['shop']['five'])}{assumed}"


def summarize(old: dict, new: list, old_attention: list, attention: list, ops: Operators) -> str:
    added = [b for b in new if b["id"] not in old]
    changed = [b for b in new if b["id"] in old and b != old[b["id"]]]
    # Banners that only went from estimated to EN's own times.
    timeless = lambda b: {k: v for k, v in b.items() if k not in ("start", "end", "estimated_times")}
    confirmed = [b for b in changed if "estimated_times" in old[b["id"]] and "estimated_times" not in b
                 and timeless(b) == timeless(old[b["id"]])]
    changed = [b for b in changed if b not in confirmed]
    fresh = [a for a in attention if a not in old_attention]
    title = "Update gold_shop.json"
    counts = [f"{len(items)} {word}" for items, word in (
        (added, "new"), (changed, "changed"), (confirmed, "with EN times confirmed")) if items]
    if counts:
        title += ": " + ", ".join(counts)
    if attention:
        title += f" ({len(attention)} need attention)"
    lines = [title]
    for heading, items in (
        ("New banners", [f"{b['id']}: {describe(b, ops)}" for b in added]),
        ("Changed", [f"{b['id']}: {describe(b, ops)}" for b in changed]),
        ("EN times confirmed", [f"{b['id']}: {b['start']} to {b['end']}"
                                + ("" if b["start"] == old[b["id"]]["start"] and b["end"] == old[b["id"]]["end"]
                                   else f" (estimate was {old[b['id']]['start']} to {old[b['id']]['end']})")
                                for b in confirmed]),
        ("New in the attention list", [f"{a['id']}: {a['problem']}" for a in fresh]),
    ):
        if items:
            lines += ["", heading + ":", *(f"- {i}" for i in items[:40])]
            if len(items) > 40:
                lines.append(f"- ... and {len(items) - 40} more")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--images", nargs="*", type=Path, default=[])
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--await-pictures", action="store_true")
    args = parser.parse_args()

    ops = Operators(*(json.loads(p.read_text(encoding="utf-8")) for p in (CHARACTERS_PATH, JP_CHARACTERS_PATH)))
    pools = with_jp(*(json.loads(p.read_text(encoding="utf-8"))["gachaPoolClient"]
                      for p in (GACHA_PATH, JP_GACHA_PATH)))
    stored = json.loads(OUTPUT_PATH.read_text(encoding="utf-8")) if OUTPUT_PATH.exists() else {}
    previous = {b["id"]: b for b in stored.get("banners", [])}

    types = {i: b["type"] for i, b in previous.items()}
    for pool in pools:
        try:
            kind = classify(pool)
        except KeyError:
            continue
        if kind:
            types[pool["gachaPoolId"]] = kind[1]
    try:
        overrides = load_csv(OVERRIDES_PATH, ops, types)
        history = load_csv(HISTORY_PATH, ops, types)
    except CsvError as e:
        print(f"Nothing written. Fix this first:\n{e}", file=sys.stderr)
        return 1

    # The repo's own sprites are read last, so they win over --images.
    folders = {}
    for images_dir in [*args.images, IMAGES_DIR]:
        if images_dir.is_dir():
            folders.update({en_id(f.name): f for f in sorted(images_dir.iterdir()) if f.name.startswith("double_jp_")})
    folders = {i: f for i, f in folders.items() if i in types}
    readings = {}
    if folders:
        engine = load_ocr()
        if engine is None:
            print("rapidocr isn't installed: not reading pictures, keeping stored readings", file=sys.stderr)
        else:
            readings = {i: read_banner(engine, f, ops) for i, f in folders.items()}

    banners, attention = build(pools, previous, overrides, history, readings, ops, args.await_pictures)
    output = {"schema": 1, "server": "en", "banners": banners, "attention": attention}
    for a in attention:
        print(f"ATTENTION {a['id']}: {a['problem']}")
    if output == stored:
        print("No changes")
        return 0

    summary = summarize(previous, banners, stored.get("attention", []), attention, ops)
    print(summary, end="")
    OUTPUT_PATH.write_text(encode(output) + "\n", encoding="utf-8")
    if args.summary:
        args.summary.write_text(summary, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
