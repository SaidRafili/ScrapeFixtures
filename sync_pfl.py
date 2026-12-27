#!/usr/bin/env python3
"""
sync_pfl.py - load Azerbaijan Premier League results from PFL match protocols (PDF) into the Futlog database.

Put protocol PDFs in ./protocols/ (any file name), or add their links to pfl_protocols.txt (one per line). Then:

    python sync_pfl.py --dry-run                    # print what was read, touch no database
    DATABASE_URL=postgres://... python sync_pfl.py  # load everything

Writes `fixtures` (league_id 301), `fixture_events` (goals, cards), and adds missing rows to `teams`, `venues`, `leagues`.
Safe to re-run: a match is replaced, never duplicated. A protocol that cannot be read with certainty is NOT loaded and the run
ends with an error naming it.

The protocol lists the HOME team in the left column. It has no lineup/referee table in the database, so those are not stored.
"""
import argparse, glob, io, os, re, sys, urllib.request, zlib
from datetime import datetime, timedelta, timezone

import pdfplumber

from sync_espn import COLUMNS, DDL, EVENTS_DDL, LEAGUES_DDL, VENUES_DDL, synthetic_venue_id

HERE = os.path.dirname(os.path.abspath(__file__))
LEAGUE = 301
BAKU = timezone(timedelta(hours=4))
MONTHS = {"yanvar": 1, "fevral": 2, "mart": 3, "aprel": 4, "may": 5, "iyun": 6, "iyul": 7, "avqust": 8,
          "sentyabr": 9, "oktyabr": 10, "noyabr": 11, "dekabr": 12}

# (teamId, display name, abbreviation, other spellings). Ids below 9100000 already exist in teams.csv; 91000xx are ours.
CLUBS = [
    (10414, "Qarabağ", "QAR", ["Qarabag", "FK Qarabag"]),
    (18754, "Zirə", "ZIR", ["Zira", "Zira FK"]),
    (21922, "Sabah", "SAB", ["Sabah FK"]),
    (20715, "Sumqayıt", "SUM", ["Sumgayit"]),
    (131228, "Araz-Naxçıvan", "ARZ", ["Araz Naxcivan", "Araz"]),
    (9100001, "Turan Tovuz", "TUR", []),
    (9100002, "Qəbələ", "QAB", ["Gabala"]),
    (9100003, "Neftçi", "NEF", ["Neftchi"]),
    (9100004, "Kəpəz", "KAP", ["Kapaz"]),
    (9100005, "Şamaxı", "SHM", ["Shamakhi"]),
    (9100006, "İmişli", "IMI", ["Imishli"]),
    (9100007, "Şəfa", "SHF", ["Shafa"]),
]


def fold(s):
    s = str(s or "").replace("İ", "i").lower().translate(str.maketrans("əıışçğöü", "eiiscgou"))
    return re.sub(r"[^a-z0-9]+", "", s)


CLUB_BY_NAME = {fold(n): c for c in CLUBS for n in [c[1], *c[3]]}


# ------------------------------------------------------------------ PDF -> dict
def read_pdf(data):
    """-> (header text, home column lines, away column lines)"""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        lines = page.extract_text_lines()
        top = next((l for l in lines if l["text"].lstrip().startswith(("“", "\"", "«"))), None)
        if not top:
            raise ValueError("team names not found (a scanned image, or a different layout)")
        quotes = [c for c in top["chars"] if c["text"] in "“\"«„"]
        if len(quotes) < 2:
            raise ValueError("expected two quoted team names side by side")
        split, y = quotes[1]["x0"] - 3, top["top"] - 2
        head = text_of(page.crop((0, 0, page.width, y)))
        left = text_of(page.crop((0, y, split, page.height))).split("\n")
        right = text_of(page.crop((split, y, page.width, page.height))).split("\n")
        if len(pdf.pages) > 1:
            raise ValueError("protocol has more than one page: check it by hand")
    return head, left, right


def text_of(area):
    return area.extract_text() or ""


def is_protocol(data):
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "Baş hakim" in (pdf.pages[0].extract_text() or "")


def squad(lines):
    """Column lines -> (team name, {folded player name: name})."""
    team = lines[0].strip(" “”\"«»„")
    players = {}
    for l in lines[1:]:
        m = re.match(r"\(?\s*\d{1,3}\.\s*(.+?)(?:\s*\(k\))*(?:\s*,\s*\d+(?:\+\d+)?)?\s*\)?$", l.strip())
        if m:
            name = re.sub(r"\s*\((?:k|q)\)", "", m.group(1)).strip()
            players[fold(name)] = name
    return team, players


def section(head, *labels):
    """Text after any of `labels:` up to the next 'Label:' line."""
    out = []
    for label in labels:
        m = re.search(rf"^{label}\s*:\s*(.*?)(?=^[^\n:;,()]{{2,40}}:|\Z)", head, re.M | re.S)
        if m:
            out.append(re.sub(r"-\n", "-", m.group(1)).replace("\n", " ").strip())
    return "; ".join(out)


def entries(text):
    """'A, 13 (why); B, 35, 67 (penalti)' -> [(name, minute, note)]"""
    out, name, used = [], None, True
    for part in re.split(r"[;,](?![^()]*\))", text):
        part = part.strip(" .")
        if not part:
            continue
        m = re.fullmatch(r"(\d+(?:\+\d+)?)\s*[’']?\s*(?:\((.*)\))?", part)
        if m and name:
            out.append((name, m.group(1), m.group(2) or ""))
            used = True
        elif not m and used and not re.search(r"\d", part):
            name, used = part, False
        else:
            raise ValueError(f"could not read '{part}' in: {text}")
    if not used:
        raise ValueError(f"no minute for '{name}' in: {text}")
    return out


def parse(data):
    head, left, right = read_pdf(data)
    (home, hp), (away, ap) = squad(left), squad(right)
    if len(hp) < 11 or len(ap) < 11:
        raise ValueError(f"only {len(hp)} / {len(ap)} players read: unexpected layout")
    m = re.search(r"(\d{1,2})\s+(\w+)\s+(\d{4})\.?\s*Saat\s*(\d{1,2})[:.](\d{2})\.?\s*(.+?),\s*([\d\s]+?)?\s*(?:tamaşaçı|$)",
                  head.split("\n")[0])
    if not m or m.group(2).lower() not in MONTHS:
        raise ValueError("first line is not 'date. Saat time. stadium, N tamaşaçı': " + head.split("\n")[0])
    day, month, year, hh, mm, venue, crowd = m.groups()
    kickoff = datetime(int(year), MONTHS[month.lower()], int(day), int(hh), int(mm), tzinfo=BAKU).astimezone(timezone.utc)

    def side_of(player):
        k = fold(player)
        if (k in hp) != (k in ap):
            return "home" if k in hp else "away"
        return None

    events, score = [], {"home": 0, "away": 0}
    for name, minute, note in entries(section(head, "Qol", "Qollar")):
        side, note_f = side_of(name), fold(note)
        if not side:
            raise ValueError(f"goal scorer '{name}' is not in exactly one lineup")
        if "penalti" in note_f:
            kind = "penalty_goal"
        elif "ozqapisi" in note_f or "avtoqol" in note_f:
            kind, side = "own_goal", "away" if side == "home" else "home"   # counts for the other team
        elif not note_f:
            kind = "goal"
        else:
            raise ValueError(f"unknown note on a goal: ({note})")
        score[side] += 1
        events.append((side, minute, kind, name))

    booked = set()
    for labels, red in ((("Sarı vərəqələr", "Sarı vərəqə"), False), (("Qırmızı vərəqələr", "Qırmızı vərəqə"), True)):
        for name, minute, note in entries(section(head, *labels)):
            side = side_of(name)
            if not side:                                     # usually a coach or official
                print(f"    note: card for '{name}' skipped (not a listed player)")
                continue
            kind = "yellow_card"
            if red:
                kind = "second_yellow" if fold(name) in booked and "ikinci" in fold(note) else "red_card"
            else:
                booked.add(fold(name))
            events.append((side, minute, kind, name))

    # a goal or card label this script does not know must not be silently ignored
    for line in head.split("\n"):
        label = line.split(":")[0]
        if ":" in line and re.search(r"qol|vereq|penalti", fold(label)) and label.strip() not in (
                "Qol", "Qollar", "Sarı vərəqə", "Sarı vərəqələr", "Qırmızı vərəqə", "Qırmızı vərəqələr"):
            raise ValueError(f"unknown section '{label}': check this protocol by hand")

    return {"home": home, "away": away, "kickoff": kickoff, "venue": " ".join(venue.split())[:150],
            "attendance": re.sub(r"\D", "", crowd or "") or None, "hs": score["home"], "as": score["away"], "events": events}


# ------------------------------------------------------------------ database
def club(name):
    c = CLUB_BY_NAME.get(fold(name))
    if not c:
        raise ValueError(f"unknown club '{name}': add it to CLUBS in sync_pfl.py")
    return c


def team_row(conn, name, venue_id):
    """-> (teamId, abbreviation, display name), adding the club to `teams` if it is not there."""
    tid, display, abbr, others = club(name)
    wanted = {fold(n) for n in [display, *others]}
    rows = conn.execute("SELECT teamid, abbreviation, displayname, name, slug FROM teams").fetchall()
    by_id = next((r for r in rows if r[0] == tid and {fold(r[2]), fold(r[3])} & wanted), None)
    # otherwise the same club under another id (name match; skip other countries' namesakes)
    hit = by_id or next((r for r in rows if {fold(r[2]), fold(r[3])} & wanted and not re.match(r"(?!uefa\.|aze\.)[a-z]{3}\.", r[4] or "")), None)
    if hit:
        return hit[0], hit[1] or abbr, hit[2] or hit[3]
    if any(r[0] == tid for r in rows):
        raise ValueError(f"teams already has id {tid} under another name; change the id of '{display}' in CLUBS")
    conn.execute("""INSERT INTO teams (teamid, location, name, abbreviation, displayname, shortdisplayname, color,
                    alternatecolor, logourl, venueid, slug) VALUES (%s,'',%s,%s,%s,%s,'333333','ffffff','',%s,%s)""",
                 (tid, display, abbr, display, display, venue_id, f"aze.{fold(display)}"))
    print(f"    added club: {display} ({tid})")
    return tid, abbr, display


def load(conn, g):
    """One match, inside the caller's transaction."""
    vid = synthetic_venue_id(g["venue"])
    home = team_row(conn, g["home"], vid)
    away = team_row(conn, g["away"], 0)
    conn.execute('INSERT INTO "venues" ("venueid", "fullname") VALUES (%s, %s) ON CONFLICT ("venueid") DO NOTHING', (vid, g["venue"]))
    k = g["kickoff"]
    local = k.astimezone(BAKU)
    season_year = local.year if local.month >= 7 else local.year - 1
    # our own event id: stable per date + pairing, fits an INT, far above ESPN's ids
    eid = str(1_500_000_000 + zlib.crc32(f"{local:%Y-%m-%d}|{home[0]}|{away[0]}".encode()) % 500_000_000)
    old = conn.execute('SELECT "rn" FROM "fixtures" WHERE "event_id" = %s', (eid,)).fetchone()
    top = conn.execute("""SELECT coalesce(max("rn"::bigint), %s) FROM "fixtures" WHERE "league_id" = %s""",
                       (LEAGUE * 10000, str(LEAGUE))).fetchone()[0]
    row = [old[0] if old else top + 1, f"{season_year}/{str(season_year + 1)[2:]}", LEAGUE, eid, k.strftime("%Y-%m-%d %H:%M:%S+00"),
           vid, g["attendance"], home[0], away[0], str(g["hs"] > g["as"]).lower(), str(g["as"] > g["hs"]).lower(), g["hs"], g["as"],
           None, None, 28, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), home[1][:10], home[2][:100], away[1][:10], away[2][:100]]
    conn.execute('DELETE FROM "fixtures" WHERE "event_id" = %s', (eid,))
    conn.execute(f'INSERT INTO "fixtures" ({", ".join(chr(34) + c + chr(34) for c in COLUMNS)}) VALUES ({", ".join(["%s"] * len(COLUMNS))})',
                 [None if v is None else str(v) for v in row])
    conn.execute('DELETE FROM "fixture_events" WHERE "event_id" = %s', (eid,))
    for side, minute, kind, player in g["events"]:
        conn.execute('INSERT INTO "fixture_events" ("event_id","team_side","minute","event_type","player","assist") VALUES (%s,%s,%s,%s,%s,NULL)',
                     (eid, side, minute, kind, player))


# ------------------------------------------------------------------ main
def sources(args):
    if args.files:
        return args.files
    out = sorted(glob.glob(os.path.join(HERE, "protocols", "*.pdf")))
    links = os.path.join(HERE, "pfl_protocols.txt")
    if os.path.exists(links):
        out += [l.strip() for l in open(links, encoding="utf-8") if l.strip() and not l.startswith("#")]
    return out


def read(src):
    if re.match(r"https?://", src):
        with urllib.request.urlopen(urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0 (fixtures-sync)"}), timeout=30) as r:
            return r.read()
    with open(src, "rb") as fh:
        return fh.read()


def main():
    ap = argparse.ArgumentParser(description="PFL protocol PDFs -> Futlog database")
    ap.add_argument("files", nargs="*", help="PDF files or links (default: ./protocols and pfl_protocols.txt)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--discover", action="store_true", help="also find protocol PDFs on the PFL calendar by itself")
    args = ap.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url and not args.dry_run:
        sys.exit("Set DATABASE_URL or use --dry-run")
    conn = None
    if not args.dry_run:
        import psycopg
        conn = psycopg.connect(url, autocommit=True)
        for ddl in (DDL, EVENTS_DDL, VENUES_DDL, LEAGUES_DDL):
            conn.execute(ddl)
        conn.execute("""INSERT INTO "leagues" ("leagueid","name","shortname","season","logourl","slug")
                        VALUES (%s,'Azerbaijan Premier League','APL','','','aze.1') ON CONFLICT ("leagueid") DO NOTHING""", (LEAGUE,))
    failed, todo, found = [], sources(args), []
    if args.discover:
        from pfl_discover import discover
        found = [u for u in discover() if u not in todo]
        todo += found
    for src in todo:
        print(f"== {os.path.basename(src)}")
        try:
            data = read(src)
            if src in found and not is_protocol(data):      # regulations etc. also come as PDFs
                print("  not a match protocol, ignored")
                continue
            g = parse(data)
            club(g["home"]), club(g["away"])
            print(f"  {g['kickoff']:%Y-%m-%d %H:%M} UTC  {g['home']} {g['hs']}-{g['as']} {g['away']}  |  {g['venue']}, {g['attendance']}")
            for e in g["events"]:
                print(f"    {e[1]:>5}  {e[0]:<4}  {e[2]:<13} {e[3]}")
            if conn:
                with conn.transaction():
                    load(conn, g)
                print("  loaded")
        except Exception as e:                               # one bad protocol must not stop the others
            print(f"  NOT LOADED: {e}")
            failed.append(os.path.basename(src))
    print(f"\n{len(todo) - len(failed)} of {len(todo)} protocols OK")
    if failed:
        sys.exit("Check by hand: " + ", ".join(failed))
    if args.discover and not found:
        sys.exit("No protocol links found on the calendar: send the pfl-debug download from this run")


if __name__ == "__main__":
    main()
