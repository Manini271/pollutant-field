"""Build the two Goa sites of the Stakeholder Map from the Biopods stakeholder register.

usage: python3 scripts/build_goa.py [--refetch]

Reads   data/raw/Biopods_Stakeholder_Register_repaired.xlsx   (gitignored; never commit it)
Writes  data/clean/sites.json                       (merged: other sites are kept as they are)
        data/clean/<slug>_actors.json               (legend + stakeholders)
        data/clean/<slug>_river.geojson             (waterways from OpenStreetMap, approximate)
        data/clean/<slug>_monitors.geojson          (empty: no monitoring stations mapped)
        data/clean/<slug>_monitor_orgs.json         (empty: no monitoring organizations)
Caches  data/raw/goa_osm.json                       (the Overpass response; --refetch asks again)

Publishes only: institution, named contact, stakeholder group, primary role, stakeholder type, priority.
The register's columns G, I and J (status / next action, Biopods lead, approval / consent / input)
are never read.

Group color: the Legend sheet is the source of truth. A row takes the Legend color whose "How to use"
list names it; the OVERRIDES below come first; a row the Legend does not name falls back to its cell
color. A warning is printed for any row whose cell color disagrees with the Legend.
Standard library only.
"""
import colorsys
import json
import re
import sys
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
XLSX = ROOT / "data/raw/Biopods_Stakeholder_Register_repaired.xlsx"
OSM_CACHE = ROOT / "data/raw/goa_osm.json"
CLEAN = ROOT / "data/clean"

REGISTER, LEGEND = "Stakeholder Register", "Legend & Assumptions"
HEADER = "Stakeholder / institution"   # column B of the register's header row
# register columns that may be read; G, I and J are deliberately absent
COLS = {"A": "group", "B": "name", "C": "contact", "D": "role", "E": "site", "F": "type", "H": "priority"}

# Explicit group assignments, by institution, that win over both the Legend and the cell color.
OVERRIDES = {
    "Biopods Core Team": "Blue",
    "Native / wetland plant nursery or supplier": "Grey",
    "Goa Forest Department": "Gold",
}

# Short ring labels where the rules in short_name() don't give a good one; the full name stays in the
# tooltip and drawer.
SHORT_NAMES = {
    "Goa University – GURU": "Goa University",
    "CCP Engineering / Works Department": "CCP Engineering",
    "Khazan tenants' association / mano management group": "Khazan tenants' association",
    "Directorate of Agriculture – Soil Conservation Division": "Agriculture Directorate",
    "Goa Biodiversity Board / local Biodiversity Management Committee": "Biodiversity Board",
    "Goa Forest Department": "Forest Department",
    "Recognised environmental laboratory": "Testing laboratory",
    "St. Bartholomew's School, Chorao": "St. Bartholomew's School",
    "Local fabricators / installation contractors": "Fabricators",
    "Native / wetland plant nursery or supplier": "Plant nursery",
    "Local site maintenance representatives": "Site maintenance",
}

# Legend color name -> palette token (tokens.css) and a short legend label.
# The six tokens were checked together under protanopia and deuteranopia (min OKLab distance 12.9).
GROUPS = {
    "Blue":   ("blue",    "Programme / research"),
    "Teal":   ("teal",    "Municipal"),
    "Green":  ("green",   "Community / landholders"),
    "Purple": ("violet",  "Ecology / education"),
    "Gold":   ("orange",  "Regulatory"),
    "Grey":   ("outline", "Implementation"),
}

SITES = [
    {"key": "inez", "slug": "st-inez-panaji", "name": "St. Inez Creek, Panaji",
     "bbox": (15.44, 73.78, 15.53, 73.86)},            # south, west, north, east
    {"key": "chorao", "slug": "chorao-khazan", "name": "Chorao Khazan, Chorao",
     "bbox": (15.505, 73.845, 15.565, 73.905)},
]

DISCLAIMER = "Working map. Roles are proposed."
USER_AGENT = "pollutant-field-build/1.0"
OVERPASS = "https://overpass-api.de/api/interpreter"

# Priority -> ring. Medium shares High's ring, so the map shows four ring levels.
LEVELS = {"essential": "essential", "high": "high", "medium": "high", "conditional": "conditional", "optional": "optional"}


def warn(msg):
    print("WARNING:", msg)


# ------------------------------------------------------------------ xlsx (standard library)
M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def read_sheet(z, shared, fills, xfs, target, cols):
    """Rows of one sheet as {column letter: (text, fill rgb)} for the listed columns only."""
    rows = {}
    for row in ET.fromstring(z.read(target)).iter(M + "row"):
        cells = {}
        for c in row.findall(M + "c"):
            col = re.match(r"[A-Z]+", c.get("r")).group()
            if col not in cols:
                continue                      # other columns are never read
            t, v = c.get("t"), c.find(M + "v")
            if t == "s" and v is not None:
                text = shared[int(v.text)]
            elif t == "inlineStr":
                text = "".join(x.text or "" for x in c.iter(M + "t"))
            else:
                text = v.text if v is not None else ""
            cells[col] = (text.strip(), fills[xfs[int(c.get("s", 0))]])
        rows[int(row.get("r"))] = cells
    return rows


def read_workbook():
    z = zipfile.ZipFile(XLSX)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        shared = ["".join(t.text or "" for t in si.iter(M + "t"))
                  for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(M + "si")]
    styles = ET.fromstring(z.read("xl/styles.xml"))
    fills = []
    for f in styles.find(M + "fills"):
        pf = f.find(M + "patternFill")
        fg = pf.find(M + "fgColor") if pf is not None else None
        fills.append(fg.get("rgb")[-6:].upper() if fg is not None and fg.get("rgb") else None)
    xfs = [int(x.get("fillId", 0)) for x in styles.find(M + "cellXfs")]
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")).findall(PR + "Relationship")}
    targets = {}
    for s in ET.fromstring(z.read("xl/workbook.xml")).find(M + "sheets"):
        t = rels[s.get(R + "id")].lstrip("/")
        targets[s.get("name")] = t if t.startswith("xl/") else "xl/" + t
    register = read_sheet(z, shared, fills, xfs, targets[REGISTER], set(COLS))
    legend = read_sheet(z, shared, fills, xfs, targets[LEGEND], {"A", "B", "C"})
    return register, legend


# ------------------------------------------------------------------ legend and group color
def legend_entries(legend_rows):
    """{term: (meaning, how to use)} from the Legend sheet."""
    out = {}
    for _, cells in sorted(legend_rows.items()):
        term = cells.get("A", ("", None))[0]
        if term:
            out[term] = (cells.get("B", ("", None))[0], cells.get("C", ("", None))[0])
    return out


def legend_terms(how):
    """Split a "How to use" list into match terms: "CCP, Mayor's Office, ... and local volunteers."."""
    parts = re.split(r",|;|\s/\s|\band\b", how.rstrip("."))
    terms = []
    for p in parts:
        p = p.strip().rstrip(".").strip()
        if len(p) < 3 or p.lower() in {"other authorities where applicable"}:
            continue
        terms.append(p)
    return terms


def term_matches(term, text):
    t = term.lower()
    stem = t[:-1] if t.endswith("s") and not t.endswith("ss") else t   # "schools" also names "School"
    return re.search(r"(?<![a-z])" + re.escape(stem), text.lower()) is not None


def cell_color(rgb):
    """Classify a cell fill into one of the Legend's color names by hue."""
    if not rgb:
        return None
    r, g, b = (int(rgb[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    h *= 360
    if s < 0.2 or l > 0.92:
        return "Grey" if l <= 0.92 else None
    if 20 <= h < 65:
        return "Gold"
    if 65 <= h < 165:
        return "Green"
    if 165 <= h < 195:
        return "Teal"
    if 195 <= h < 245:
        return "Blue"
    if 245 <= h < 320:
        return "Purple"
    return None


def assign_group(row, lex):
    """The row's Legend color, with a warning where the cell color disagrees."""
    name = row["name"]
    cell = cell_color(row["fill"])
    if name in OVERRIDES:
        g = OVERRIDES[name]
        if cell != g:
            print(f"  override  {name}: {g} (cell color reads {cell or 'none'})")
        return g
    text = " | ".join((row["name"], row["group"], row["type"]))
    named = [g for g, terms in lex.items() if any(term_matches(t, text) for t in terms)]
    if len(named) > 1:
        named = [cell] if cell in named else named[:1]
        if len(named) and cell not in named:
            warn(f"row {row['row']} ({name}): the Legend names it under several colors; using {named[0]}")
    if named:
        g = named[0]
        if cell != g:
            warn(f"row {row['row']} ({name}): cell color reads {cell or 'none'} but the Legend puts it under {g}; using {g}")
        return g
    if cell is None:
        warn(f"row {row['row']} ({name}): not named in the Legend and the cell color is unreadable; using Grey")
        return "Grey"
    return cell   # not named in the Legend's lists; the cell color is the only evidence


# ------------------------------------------------------------------ sites and priority
def sites_of(text):
    t = text.lower()
    if "both" in t:
        return {s["key"] for s in SITES}
    found = {s["key"] for s in SITES if s["key"] in t}
    return found


def level_at(priority, site_key):
    """Ring level for a verbatim priority at one site."""
    p = priority.strip().lower()
    if not p:
        return None
    m = re.match(r"(\w+)\s+at\s+(.+)$", p)          # "High at Chorao": that level there, conditional elsewhere
    if m:
        here = any(s["key"] == site_key and s["key"] in m.group(2) for s in SITES)
        return LEVELS.get(m.group(1)) if here else "conditional"
    if re.match(r"\w+\s+if\b", p):                   # "Essential if mano affected": conditional on a trigger
        return "conditional"
    first = re.match(r"\w+", p).group()
    if first not in LEVELS:
        warn(f"unrecognised priority {priority!r}; no ring")
    return LEVELS.get(first)


def short_name(name):
    """Ring label: an acronym in parentheses ("... (GSPCB)", "... (WRI India)"), else SHORT_NAMES,
    else the core name before " / ", " – " or a comma."""
    m = re.search(r"\(([A-Z][A-Z0-9-]+(?: [A-Z][a-z]+)?)\)\s*$", name)
    if m:
        return m.group(1)
    if name in SHORT_NAMES:
        return SHORT_NAMES[name]
    return re.split(r" / | – |, ", name)[0].strip()


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


# ------------------------------------------------------------------ waterways (OpenStreetMap)
def overpass_query():
    (s1, w1, n1, e1), (s2, w2, n2, e2) = SITES[0]["bbox"], SITES[1]["bbox"]
    return f"""[out:json][timeout:90];
(
  way["waterway"]["name"~"Inez",i]({s1},{w1},{n1},{e1});
  way["waterway"~"^(river|stream|tidal_channel|drain|ditch|canal)$"]({s2},{w2},{n2},{e2});
  node["place"="village"]["name"="Chorao"]({s2},{w2},{n2},{e2});
);
out geom;"""


def fetch_osm(refetch):
    if OSM_CACHE.exists() and not refetch:
        print(f"OpenStreetMap: using cached {OSM_CACHE.relative_to(ROOT)} (--refetch to ask Overpass again)")
        return json.loads(OSM_CACHE.read_text())
    print("OpenStreetMap: asking Overpass…")
    body = urllib.parse.urlencode({"data": overpass_query()}).encode()
    req = urllib.request.Request(OVERPASS, data=body, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read())
    OSM_CACHE.write_text(json.dumps(data))
    return data


def clip(line, bbox):
    """Clip a [lon, lat] polyline to a (south, west, north, east) box; returns a list of pieces."""
    s, w, n, e = bbox
    inside = lambda p: w <= p[0] <= e and s <= p[1] <= n
    pieces, cur = [], []

    def cut(a, b):   # Liang-Barsky on one segment; returns the visible part or None
        t0, t1 = 0.0, 1.0
        dx, dy = b[0] - a[0], b[1] - a[1]
        for p, q in ((-dx, a[0] - w), (dx, e - a[0]), (-dy, a[1] - s), (dy, n - a[1])):
            if p == 0:
                if q < 0:
                    return None
                continue
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return None
        return [a[0] + t0 * dx, a[1] + t0 * dy], [a[0] + t1 * dx, a[1] + t1 * dy]

    for a, b in zip(line, line[1:]):
        seg = cut(a, b)
        if seg is None:
            if len(cur) > 1:
                pieces.append(cur)
            cur = []
            continue
        p, q = seg
        if not cur:
            cur = [p]
        cur.append(q)
        if not inside(b):
            pieces.append(cur)
            cur = []
    if len(cur) > 1:
        pieces.append(cur)
    return [[[round(x, 6), round(y, 6)] for x, y in piece] for piece in pieces]


def waterways(osm, site):
    feats = []
    for el in osm.get("elements", []):
        if el["type"] != "way" or "geometry" not in el:
            continue
        tags = el.get("tags", {})
        if site["key"] == "inez" and "inez" not in tags.get("name", "").lower():
            continue
        line = [[g["lon"], g["lat"]] for g in el["geometry"]]
        for piece in clip(line, site["bbox"]):
            feats.append({"type": "Feature",
                          "properties": {"osm_id": f"way/{el['id']}", "waterway": tags.get("waterway"), "name": tags.get("name")},
                          "geometry": {"type": "LineString", "coordinates": piece}})
    return feats


def focus_of(osm, site, feats):
    if site["key"] == "chorao":
        for el in osm.get("elements", []):
            if el["type"] == "node" and el.get("tags", {}).get("name") == "Chorao":
                return [round(el["lon"], 5), round(el["lat"], 5)]
    named = [f for f in feats if "santa inez" in (f["properties"]["name"] or "").lower()] or feats
    xs = [c[0] for f in named for c in f["geometry"]["coordinates"]]
    ys = [c[1] for f in named for c in f["geometry"]["coordinates"]]
    if not xs:
        s, w, n, e = site["bbox"]
        return [round((w + e) / 2, 5), round((s + n) / 2, 5)]
    return [round((min(xs) + max(xs)) / 2, 5), round((min(ys) + max(ys)) / 2, 5)]


# ------------------------------------------------------------------ build
def main():
    refetch = "--refetch" in sys.argv[1:]
    register_rows, legend_rows = read_workbook()
    entries = legend_entries(legend_rows)
    missing = [g for g in GROUPS if g not in entries]
    if missing:
        sys.exit(f"Legend sheet is missing color rows: {missing}")
    lex = {g: legend_terms(entries[g][1]) for g in GROUPS}

    header = next((r for r, cells in sorted(register_rows.items()) if cells.get("B", ("",))[0] == HEADER), None)
    if header is None:
        sys.exit(f"No header row with {HEADER!r} in column B of {REGISTER!r}")
    rows = []
    for r, cells in sorted(register_rows.items()):
        if r <= header:
            continue
        row = {field: cells.get(col, ("", None))[0] for col, field in COLS.items()}
        if not row["name"]:
            continue
        row["row"], row["fill"] = r, cells.get("A", ("", None))[1]
        rows.append(row)
    print(f"Register: {len(rows)} stakeholders")

    print("Group colors (Legend sheet is the source of truth):")
    for row in rows:
        row["color"] = assign_group(row, lex)
        row["sites"] = sites_of(row["site"])
        if not row["sites"]:
            warn(f"row {row['row']} ({row['name']}): site {row['site']!r} names neither site; left off the map")

    fill_items = [{"value": g, "label": GROUPS[g][1], "color": GROUPS[g][0], "title": entries[g][0]} for g in GROUPS]
    ring = {"essential": "thick", "high": "solid", "conditional": "dashed", "optional": "dotted"}
    outline_items = [
        {"value": "essential", "label": "Essential", "ring": "thick", "title": entries.get("Essential", ("",))[0]},
        {"value": "high", "label": "High or medium", "ring": "solid", "title": "High: " + entries.get("High", ("",))[0] + ". Medium shares this ring."},
        {"value": "conditional", "label": "Conditional", "ring": "dashed", "title": entries.get("Conditional", ("",))[0]},
        {"value": "optional", "label": "Optional", "ring": "dotted", "title": entries.get("Optional", ("",))[0]},
        {"value": None, "label": "No priority given", "ring": "none"},
    ]
    assert set(ring.values()) == {i["ring"] for i in outline_items if i["value"]}
    legend = {
        "fill": {"label": "Group", "key": "group", "items": fill_items},
        "outline": {"label": "Priority", "key": "priority_level", "textKey": "priority", "items": outline_items},
        "fields": [
            {"label": "Contact", "key": "contact", "tip": True},
            {"label": "Group", "key": "sector"},
            {"label": "Role", "key": "role"},
            {"label": "Type", "key": "stakeholder_type"},
        ],
    }

    osm = fetch_osm(refetch)
    sites_path = CLEAN / "sites.json"
    sites_doc = json.loads(sites_path.read_text()) if sites_path.exists() else {"sites": []}
    for site in SITES:
        actors, seen = [], set()
        for row in rows:
            if site["key"] not in row["sites"]:
                continue
            aid = slugify(row["name"])
            while aid in seen:
                aid += "-2"
            seen.add(aid)
            actors.append({
                "id": aid, "name": row["name"], "short_name": short_name(row["name"]), "contact": row["contact"] or None,
                "group": row["color"], "sector": row["group"] or None, "role": row["role"] or None,
                "stakeholder_type": row["type"] or None,
                "priority": row["priority"] or None, "priority_level": level_at(row["priority"], site["key"]),
            })
        feats = waterways(osm, site)
        focus = focus_of(osm, site, feats)
        actors_doc = {
            "waterbody": site["name"],
            "noun": "stakeholders",
            "note": "Built by scripts/build_goa.py from the Biopods stakeholder register. Locations are approximate; "
                    "stakeholders sit on the ring, which is not geographic.",
            "disclaimer": DISCLAIMER,
            "legend": legend,
            "actors": actors,
        }
        river = {"type": "FeatureCollection", "name": site["name"], "source": "OpenStreetMap via Overpass",
                 "approximate": True, "attribution": "© OpenStreetMap contributors", "features": feats}
        (CLEAN / f"{site['slug']}_actors.json").write_text(json.dumps(actors_doc, indent=2, ensure_ascii=False) + "\n")
        (CLEAN / f"{site['slug']}_river.geojson").write_text(json.dumps(river) + "\n")
        # no monitoring organizations yet; written so the map finds the file it looks for
        (CLEAN / f"{site['slug']}_monitor_orgs.json").write_text(json.dumps({"waterbody": site["name"], "orgs": []}, indent=2) + "\n")
        (CLEAN / f"{site['slug']}_monitors.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": []}) + "\n")
        entry = {"slug": site["slug"], "name": site["name"], "focus": focus, "approximate": True}
        sites_doc["sites"] = [s for s in sites_doc["sites"] if s["slug"] != site["slug"]] + [entry]
        counts = {}
        for a in actors:
            counts[a["group"]] = counts.get(a["group"], 0) + 1
        levels = {}
        for a in actors:
            levels[a["priority_level"]] = levels.get(a["priority_level"], 0) + 1
        print(f"{site['name']}: {len(actors)} stakeholders {counts}; rings {levels}; "
              f"{len(feats)} waterway pieces; focus {focus}")
    sites_path.write_text(json.dumps(sites_doc, indent=2) + "\n")
    print(f"Wrote {sites_path.relative_to(ROOT)} ({len(sites_doc['sites'])} sites)")


if __name__ == "__main__":
    main()
