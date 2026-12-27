#!/usr/bin/env python3
"""
sync_pfl.py - load the Azerbaijan Premier League from pfl.az into the Futlog database.

    python sync_pfl.py --dry-run                      # read everything, touch no database
    DATABASE_URL=postgres://... python sync_pfl.py    # load the current season
    python sync_pfl.py --season 2025-2026             # an older season

Fixtures (teams, score, date, stadium, upcoming games) come from the data API behind https://pfl.az/t%C9%99qvim.
Goals, cards and attendance come from each finished match's protocol PDF. If a protocol cannot be read with certainty, the match is
still loaded with its score, and the reason is written to pfl_debug/errors.txt with a copy of the PDF.

Writes `fixtures` (league_id 301), `fixture_events`, and adds missing rows to `teams`, `venues`, `leagues`. Safe to re-run.
"""
import argparse, io, json, os, re, shutil, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

import pdfplumber

from sync_espn import COLUMNS, DDL, EVENTS_DDL, LEAGUES_DDL, VENUES_DDL, synthetic_venue_id

HERE = os.path.dirname(os.path.abspath(__file__))
LEAGUE = 301
BAKU = timezone(timedelta(hours=4))
API = os.environ.get("PFL_API", "https://pfl.az/api/v1")
DEBUG = os.path.join(HERE, "pfl_debug")
RECENT = timedelta(days=4)           # protocols this recent are re-read every run (late corrections)
# (teamId, display name, abbreviation, other spellings). Ids below 9100000 already exist in teams.csv; 91000xx are ours.
# A club not listed here (older seasons) gets id 9200000 + its PFL club id.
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


def parse(data, home_name, away_name):
    """-> (attendance or None, [(side, minute, type, player)])"""
    head, left, right = read_pdf(data)
    (left_name, hp), (right_name, ap) = squad(left), squad(right)
    if len(hp) < 11 or len(ap) < 11:
        raise ValueError(f"only {len(hp)} / {len(ap)} players read: unexpected layout")
    names = (club_key(left_name), club_key(right_name))
    if names == (club_key(away_name), club_key(home_name)):
        hp, ap = ap, hp
    elif names != (club_key(home_name), club_key(away_name)):
        raise ValueError(f"protocol is for {left_name} - {right_name}, not {home_name} - {away_name}")
    crowd = re.search(r"([\d ]*\d)\s*tamaşaçı", head)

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

    return (re.sub(r"\D", "", crowd.group(1)) if crowd else None), events


# ------------------------------------------------------------------ pfl.az
def fetch(url):
    url = urllib.parse.quote(url, safe=":/?&=%#+,;@-._~")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (fixtures-sync)", "Accept": "application/json, application/pdf"})
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                raise
            if attempt == 3:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
        time.sleep(3 * attempt)


def season_id(wanted):
    """'2026-2027' -> the Premier League's league id of that season (cup and lower divisions are other projects / leagues)."""
    seasons = json.loads(fetch(f"{API}/seasons?project_id=1"))["data"]
    for s in seasons:
        if s["title"].replace(" ", "") == wanted:
            for lg in s["leagues"]:
                if "premyerliqa" in fold(lg["title"]):
                    return lg["id"]
    sys.exit(f"season {wanted} not found on pfl.az; it has: " + ", ".join(s["title"] for s in seasons))


def games(league_id):
    """Every match of the league, all pages of tours."""
    out, page = {}, 1
    while page <= 60:
        j = json.loads(fetch(f"{API}/tours/get-games?league_id={league_id}&withGames=true&page={page}"))
        before = len(out)
        for tour in j.get("data") or []:
            for g in tour.get("games") or []:
                out[g["id"]] = g
        last = j.get("last_page") or (j.get("meta") or {}).get("last_page")
        if len(out) == before or (last and page >= last):
            break
        page += 1
    return sorted(out.values(), key=lambda g: (kickoff(g), g["id"]))


def kickoff(g):
    return datetime.strptime(g["start_date"], "%d/%m/%Y %H:%M").replace(tzinfo=BAKU).astimezone(timezone.utc)


def finished(g):
    return g.get("status") == 3


# ------------------------------------------------------------------ database
def club_key(name):
    c = CLUB_BY_NAME.get(fold(name))
    return fold(c[1]) if c else fold(name)


def team_row(conn, pfl, venue_id):
    """PFL club -> (teamId, abbreviation, display name), adding it to `teams` if it is not there."""
    name, logo = pfl["title"].strip(), pfl.get("logo") or ""
    tid, display, abbr, others = CLUB_BY_NAME.get(fold(name)) or (9_200_000 + pfl["id"], name, name[:3].upper(), [])
    wanted = {fold(n) for n in [display, *others]}
    rows = conn.execute("SELECT teamid, abbreviation, displayname, name, slug FROM teams").fetchall()
    by_id = next((r for r in rows if r[0] == tid and {fold(r[2]), fold(r[3])} & wanted), None)
    # otherwise the same club under another id (name match; skip other countries' namesakes)
    hit = by_id or next((r for r in rows if {fold(r[2]), fold(r[3])} & wanted and not re.match(r"(?!uefa\.|aze\.)[a-z]{3}\.", r[4] or "")), None)
    if hit:
        conn.execute("UPDATE teams SET logourl = %s WHERE teamid = %s AND coalesce(logourl, '') = ''", (logo, hit[0]))
        return hit[0], hit[1] or abbr, hit[2] or hit[3]
    if any(r[0] == tid for r in rows):
        raise ValueError(f"teams already has id {tid} under another name; change the id of '{display}' in CLUBS")
    conn.execute("""INSERT INTO teams (teamid, location, name, abbreviation, displayname, shortdisplayname, color,
                    alternatecolor, logourl, venueid, slug) VALUES (%s,'',%s,%s,%s,%s,'333333','ffffff',%s,%s,%s)""",
                 (tid, display, abbr, display, display, logo, venue_id, f"aze.{fold(display)}"))
    print(f"    added club: {display} ({tid})")
    return tid, abbr, display


def event_id(g):
    return str(1_600_000_000 + g["id"])          # PFL's match id, moved far above ESPN's: unchanged if a match is postponed


def load(conn, g, season, attendance, events):
    """One match, inside the caller's transaction. events None = leave the stored goals / cards as they are."""
    venue = " ".join(str((g.get("stadion") or {}).get("title") or "").split())[:150]
    vid = synthetic_venue_id(venue) if venue else None
    home = team_row(conn, g["club_1"], vid or 0)
    away = team_row(conn, g["club_2"], 0)
    if vid:
        conn.execute('INSERT INTO "venues" ("venueid", "fullname") VALUES (%s, %s) ON CONFLICT ("venueid") DO NOTHING', (vid, venue))
    eid, done = event_id(g), finished(g)
    old = conn.execute('SELECT "rn", "attendance" FROM "fixtures" WHERE "event_id" = %s', (eid,)).fetchone()
    top = conn.execute("""SELECT coalesce(max("rn"::bigint), %s) FROM "fixtures" WHERE "league_id" = %s""",
                       (LEAGUE * 10000, str(LEAGUE))).fetchone()[0]
    hs, as_ = (g["club_score_1"], g["club_score_2"]) if done else (None, None)
    row = [old[0] if old else top + 1, season, LEAGUE, eid, kickoff(g).strftime("%Y-%m-%d %H:%M:%S+00"), vid,
           attendance or (old[1] if old else None), home[0], away[0],
           str(hs > as_).lower() if done else None, str(as_ > hs).lower() if done else None, hs, as_, None, None,
           28 if done else 1, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
           home[1][:10], home[2][:100], away[1][:10], away[2][:100]]
    conn.execute('DELETE FROM "fixtures" WHERE "event_id" = %s', (eid,))
    conn.execute(f'INSERT INTO "fixtures" ({", ".join(chr(34) + c + chr(34) for c in COLUMNS)}) VALUES ({", ".join(["%s"] * len(COLUMNS))})',
                 [None if v is None else str(v) for v in row])
    if events is not None:
        conn.execute('DELETE FROM "fixture_events" WHERE "event_id" = %s', (eid,))
        for side, minute, kind, player in events:
            conn.execute('INSERT INTO "fixture_events" ("event_id","team_side","minute","event_type","player","assist") VALUES (%s,%s,%s,%s,%s,NULL)',
                         (eid, side, minute, kind, player))


# ------------------------------------------------------------------ main
def current_season():
    today = datetime.now(BAKU)
    y = today.year if today.month >= 7 else today.year - 1
    return f"{y}-{y + 1}"


def main():
    ap = argparse.ArgumentParser(description="pfl.az -> Futlog database")
    ap.add_argument("--season", default=current_season(), help="like 2025-2026 (default: current)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url and not args.dry_run:
        sys.exit("Set DATABASE_URL or use --dry-run")
    season = f"{args.season[:4]}/{args.season[-2:]}"
    conn, stored = None, set()
    if not args.dry_run:
        import psycopg
        conn = psycopg.connect(url, autocommit=True)
        for ddl in (DDL, EVENTS_DDL, VENUES_DDL, LEAGUES_DDL):
            conn.execute(ddl)
        conn.execute("""INSERT INTO "leagues" ("leagueid","name","shortname","season","logourl","slug")
                        VALUES (%s,'Azerbaijan Premier League','APL','','','aze.1') ON CONFLICT ("leagueid") DO NOTHING""", (LEAGUE,))
        stored = {r[0] for r in conn.execute('SELECT "event_id" FROM "fixtures" WHERE "league_id" = %s AND "attendance" IS NOT NULL',
                                             (str(LEAGUE),)).fetchall()}
    shutil.rmtree(DEBUG, ignore_errors=True)
    matches = games(season_id(args.season))
    if not matches:
        sys.exit("pfl.az returned no matches")
    print(f"{len(matches)} matches, {sum(map(finished, matches))} finished")
    report, failed = [], 0
    for g in matches:
        title = f"{g['club_1']['title']} - {g['club_2']['title']}"
        score = f"{g['club_score_1']}-{g['club_score_2']}" if finished(g) else "not played"
        print(f"{kickoff(g):%Y-%m-%d %H:%M} UTC  {title}  {score}")
        attendance, events, data = None, None, None
        fresh = datetime.now(timezone.utc) - kickoff(g) < RECENT
        if finished(g) and (fresh or event_id(g) not in stored):
            try:
                if not g.get("protocol_src"):
                    raise ValueError("no protocol yet")
                data = fetch(g["protocol_src"])
                attendance, found = parse(data, g["club_1"]["title"], g["club_2"]["title"])
                goals = [sum(e[0] == side and "goal" in e[2] for e in found) for side in ("home", "away")]
                if goals != [g["club_score_1"], g["club_score_2"]]:
                    raise ValueError(f"protocol goals {goals[0]}-{goals[1]} do not match the score {score}")
                events = found
            except Exception as e:                           # the match is still loaded with its score
                reason = " ".join(str(e).split())
                print(f"    goals/cards not read: {reason}")
                report.append(f"{g.get('protocol_src')}\t{title}\t{reason}")
                if data:
                    os.makedirs(os.path.join(DEBUG, "failed"), exist_ok=True)
                    with open(os.path.join(DEBUG, "failed", f"{g['id']}.pdf"), "wb") as fh:
                        fh.write(data)
        if conn:
            try:
                with conn.transaction():
                    load(conn, g, season, attendance, events)
            except Exception as e:
                failed += 1
                print(f"    NOT LOADED: {e}")
    if report:
        os.makedirs(DEBUG, exist_ok=True)
        with open(os.path.join(DEBUG, "errors.txt"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(report) + "\n")
    print(f"\n{len(matches) - failed} matches {'read' if args.dry_run else 'loaded'}; {len(report)} protocols to check")
    if failed:
        sys.exit(f"{failed} matches not loaded")


if __name__ == "__main__":
    main()
