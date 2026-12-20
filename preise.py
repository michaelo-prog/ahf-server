"""AHf Database, Server-Teil: holt stündlich die AH-Preise bei Blizzard und legt sie für das Windows-Tool ab.

Läuft auf GitHub Actions (siehe .github/workflows/preise.yml). Zugang über die Umgebungsvariablen
BNET_ID und BNET_SECRET. Braucht nur Python, keine weiteren Pakete.

Ablage je Auktionshaus, z. B. site/eu-110/:
  jetzt.gz          neuester Stand mit Varianten: id, bonus, min, markt, median, menge, auktionen
  stunde-<ts>.gz    ein Stundenstand des laufenden Tages: id, min, markt, median, menge, auktionen
  paket-<tag>.gz    alle Stunden eines fertigen Tages, je Item eine Spalte pro Stunde (leer = wie davor, "-" = nicht im AH)
  sechs-<ts>.gz     6 Stunden zusammengefasst (0, 6, 12, 18 Uhr deutscher Zeit), für alles, was älter als 7 Tage ist
  tag-<tag>.gz      Tageswert: günstigster Preis, Rest Durchschnitt
site/index.json     was es gibt. Alle Preise in Kupfer pro Stück, alle Zeiten in Unix-Sekunden (UTC).
"""
import argparse, base64, calendar, gzip, json, os, shutil, sys, time, urllib.error, urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path

# ===== Hier einstellen, welche Server geholt werden =====
# Möglich: "pvp", "normal" (PvE), "rp", "rppvp". Mehrere mit Komma, z. B. SERVER = ["pvp", "rp"]
SERVER = ["pvp", "normal"]
# ========================================================

REGION = "eu"
REGELN = {"pvp": (110, 113, 116), "normal": (111, 114, 117), "rp": (119, 120, 121), "rppvp": (123, 124, 125)}
FRAKTIONEN = ("alliance", "horde", "neutral")
HAEUSER = {nr: (regel, f) for regel, nrn in REGELN.items() if regel in SERVER for nr, f in zip(nrn, FRAKTIONEN)}
VARIANTEN = range(12600, 13300)      # Bonus-IDs von "des Bären", "der Eule" usw.
STUNDE, TAG = 3600, 86400
STUNDEN_TAGE = 7                     # so lange stündlich
TAGE = 29                            # 6-Stunden- und Tageswerte. Blizzard erlaubt höchstens 30 Tage Aufbewahrung.

API = os.environ.get("AHF_API", f"https://{REGION}.api.blizzard.com")
OAUTH = os.environ.get("AHF_OAUTH", "https://oauth.battle.net/token")


def jetzt():
    return int(os.environ.get("AHF_JETZT") or time.time())


# ---------- Blizzard ----------
class Blizzard:
    def __init__(self):
        nr, geheim = os.environ.get("BNET_ID", "").strip(), os.environ.get("BNET_SECRET", "").strip()
        if not nr or not geheim:
            sys.exit("BNET_ID oder BNET_SECRET fehlt. Beides in GitHub unter Settings > Secrets and variables > Actions eintragen.")
        kopf = {"Authorization": "Basic " + base64.b64encode(f"{nr}:{geheim}".encode()).decode()}
        try:
            with urllib.request.urlopen(urllib.request.Request(OAUTH, data=b"grant_type=client_credentials", headers=kopf), timeout=30) as r:
                self.token = json.load(r)["access_token"]
        except urllib.error.HTTPError as e:
            sys.exit(f"Anmeldung bei Blizzard abgelehnt ({e.code}). Bitte BNET_ID und BNET_SECRET prüfen.")

    def holen(self, pfad):
        """(Daten, Zeitpunkt des Stands)"""
        kopf = {"Authorization": "Bearer " + self.token, "Accept-Encoding": "gzip", "Cache-Control": "no-cache", "Pragma": "no-cache"}
        for versuch in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{API}{pfad}?namespace=dynamic-forever-{REGION}", headers=kopf), timeout=120) as r:
                    b, lm = r.read(), r.headers.get("Last-Modified")
                return json.loads(gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b), int(parsedate_to_datetime(lm).timestamp()) if lm else 0
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429 or versuch == 2:
                    raise
            except OSError:
                if versuch == 2:
                    raise
            time.sleep(5 * (versuch + 1))


def auswerten(auktionen, waren):
    """{(id, bonus): [min, markt, median, menge, auktionen]}, bonus 0 = ohne Zusatz"""
    posten = {}
    for a in auktionen:
        if a.get("buyout"):          # reine Gebote nennen keinen Preis
            n = max(1, a.get("quantity", 1))
            bonus = next((b for b in a["item"].get("bonus_lists") or () if b in VARIANTEN), 0)
            posten.setdefault((a["item"]["id"], bonus), []).append((a["buyout"] // n, n))
    for a in waren:
        if a.get("unit_price"):
            posten.setdefault((a["item"]["id"], 0), []).append((a["unit_price"], max(1, a.get("quantity", 1))))
    r = {}
    for k, l in posten.items():
        l.sort()
        menge = sum(n for _, n in l)
        # Marktwert: Durchschnitt der günstigsten 15 % aller Stücke
        ziel, summe, hat = max(1, round(menge * .15)), 0, 0
        for p, n in l:
            m = min(n, ziel - hat)
            summe += p * m
            hat += m
            if hat >= ziel:
                break
        mitte, gezaehlt = (menge + 1) // 2, 0
        for p, n in l:
            gezaehlt += n
            if gezaehlt >= mitte:
                break
        r[k] = [max(1, l[0][0]), max(1, round(summe / hat)), max(1, p), menge, len(l)]
    return r


def je_item(posten):
    """Varianten zusammenfassen: Preis der günstigsten, Mengen summiert (genauso rechnet das Tool)"""
    r = {}
    for (id, _), v in sorted(posten.items()):
        s = r.get(id)
        if not s:
            r[id] = list(v)
            continue
        if v[0] < s[0]:
            s[:3] = v[:3]
        s[3] += v[3]
        s[4] += v[4]
    return r


# ---------- Dateien ----------
def schreiben(datei, zeilen):
    datei.parent.mkdir(parents=True, exist_ok=True)
    with open(datei, "wb") as f, gzip.GzipFile("", "wb", 9, f, 0) as z:
        z.write("".join("\t".join(map(str, x)) + "\n" for x in zeilen).encode())


def lesen(datei):
    with gzip.open(datei, "rt", encoding="utf-8") as f:
        return {int(t[0]): [int(x) for x in t[1:6]] for t in (z.rstrip("\n").split("\t") for z in f)}


def zeiten(ordner, art):
    return {int(f.name[len(art) + 1:-3]): f for f in sorted(ordner.glob(art + "-*.gz"))}


def paket_stunden(datei):
    with gzip.open(datei, "rt", encoding="utf-8") as f:
        return [int(x) for x in f.readline().split("\t")[1:]]


def paket_lesen(datei):
    """{stunde: {id: [min, markt, median, menge, auktionen]}}"""
    with gzip.open(datei, "rt", encoding="utf-8") as f:
        staende = [(int(x), {}) for x in f.readline().split("\t")[1:]]
        for z in f:
            id, *spalten = z.rstrip("\n").split("\t")
            w = None
            for (_, s), x in zip(staende, spalten):
                if x:
                    w = None if x == "-" else [int(y) for y in x.split(",")]
                if w:
                    s[int(id)] = w
    return dict(staende)


def zusammenfassen(staende):
    """Günstigster Preis, Rest Durchschnitt über die Stunden, in denen es das Item gab"""
    r = []
    for id in sorted(set().union(*staende)):
        v = [s[id] for s in staende if id in s]
        r.append([id, min(x[0] for x in v)] + [(sum(x[i] for x in v) + len(v) // 2) // len(v) for i in range(1, 5)])
    return r


def block(ts):
    """Beginn des 6-Stunden-Blocks nach deutscher Zeit (Sommerzeit: letzter Sonntag im März bis letzter Sonntag im Oktober, 1 Uhr UTC)"""
    def versatz(ts):
        jahr = time.gmtime(ts).tm_year
        von, bis = (calendar.timegm((jahr, m, 31 - (calendar.weekday(jahr, m, 31) + 1) % 7, 1, 0, 0)) for m in (3, 10))
        return 2 * STUNDE if von <= ts < bis else STUNDE
    ort = ts + versatz(ts)
    ort -= ort % (6 * STUNDE)
    return ort - versatz(ort - STUNDE)


def bloecke(ordner, tag):
    """Bevor die Stunden eines Tages verfallen: 6-Stunden-Werte anlegen. Der letzte Block reicht in den nächsten Tag."""
    je_block = {}
    for t in (tag, tag + TAG):
        datei = ordner / f"paket-{t}.gz"
        if datei.exists():
            for ts, s in paket_lesen(datei).items():
                je_block.setdefault(block(ts), []).append(s)
    for b, staende in je_block.items():
        datei = ordner / f"sechs-{b}.gz"
        if b < tag + TAG and not datei.exists():
            schreiben(datei, zusammenfassen(staende))


def packen(ordner, tag, stunden):
    """Fertiger Tag: Stunden in eine Datei, dazu der Tageswert"""
    ts = sorted(stunden)
    staende = [lesen(stunden[t]) for t in ts]
    zeilen = [["zeit"] + ts]
    for id in sorted(set().union(*staende)):
        spalten, vor = [], "-"
        for s in staende:
            w = ",".join(map(str, s[id])) if id in s else "-"
            spalten.append("" if w == vor else w)
            vor = w
        zeilen.append([id] + spalten)
    schreiben(ordner / f"tag-{tag}.gz", zusammenfassen(staende))
    schreiben(ordner / f"paket-{tag}.gz", zeilen)
    for f in stunden.values():
        f.unlink()


def pflegen(ordner, nun):
    heute = nun - nun % TAG
    je_tag = {}
    for ts, f in zeiten(ordner, "stunde").items():
        je_tag.setdefault(ts - ts % TAG, {})[ts] = f
    for tag, stunden in je_tag.items():
        if tag + TAG + 2 * STUNDE <= nun:        # etwas Luft für den letzten Stand des Tages
            packen(ordner, tag, stunden)
    for tag, f in zeiten(ordner, "paket").items():
        if tag + TAG <= nun - STUNDEN_TAGE * TAG:
            bloecke(ordner, tag)
            f.unlink()
    for art in ("tag", "sechs"):
        for ts, f in zeiten(ordner, art).items():
            if ts < heute - TAGE * TAG:
                f.unlink()


def wiederherstellen(site, adresse):
    """Zwischenspeicher verloren: den letzten veröffentlichten Stand von der eigenen Seite holen"""
    def laden(name):
        with urllib.request.urlopen(urllib.request.Request(f"{adresse.rstrip('/')}/{name}?t={int(time.time())}", headers={"User-Agent": "AHf-Server"}), timeout=60) as r:
            return r.read()
    try:
        roh = laden("index.json")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("Noch nichts veröffentlicht, fange neu an.")
            return
        raise                                     # nicht wegen einer Störung alles verwerfen
    for name, h in json.loads(roh)["haeuser"].items():
        for d in ["jetzt.gz"] + [f"{a}-{t}.gz" for a, l in (("stunde", h["stunden"]), ("paket", h["pakete"]), ("tag", h["tage"]), ("sechs", h.get("sechs", []))) for t in l]:
            (site / name).mkdir(parents=True, exist_ok=True)
            (site / name / d).write_bytes(laden(f"{name}/{d}"))
    (site / "index.json").write_bytes(roh)
    print("Stand von der eigenen Seite wiederhergestellt.")


def veroeffentlicht(adresse, idx):
    """Steht dieser Stand schon auf der Seite? Wenn nicht, ist ein früheres Veröffentlichen fehlgeschlagen."""
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{adresse.rstrip('/')}/index.json?t={int(time.time())}", headers={"User-Agent": "AHf-Server"}), timeout=60) as r:
            return json.load(r).get("erstellt") == json.loads(idx.read_text(encoding="utf-8"))["erstellt"]
    except urllib.error.HTTPError as e:
        return e.code != 404
    except (OSError, ValueError):
        return True                               # nicht feststellbar: der nächste Lauf prüft wieder


# ---------- Lauf ----------
def main():
    falsch = [s for s in SERVER if s not in REGELN]
    if falsch or not SERVER:
        sys.exit(f"SERVER oben in preise.py stimmt nicht: {falsch or 'leer'}. Möglich: {', '.join(REGELN)}")
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("site"))
    ap.add_argument("--adresse", default="", help="Adresse der veröffentlichten Seite, falls der Zwischenspeicher fehlt")
    a = ap.parse_args()
    site, idx = a.out, a.out / "index.json"
    if not idx.exists() and a.adresse:
        wiederherstellen(site, a.adresse)
    alt = json.loads(idx.read_text(encoding="utf-8"))["haeuser"] if idx.exists() else {}
    api, neu, fehler, haeuser = Blizzard(), 0, 0, {}
    try:
        for h in api.holen("/data/wow/ruleset/2/auctions/")[0].get("auctions", []):
            n = h.get("name")
            print("Blizzard nennt Haus", h.get("id"), n.get("en_US") if isinstance(n, dict) else n)
    except Exception as e:
        print("Häuserliste nicht geladen:", e)
    for nr, (regel, fraktion) in HAEUSER.items():
        name = f"{REGION}-{nr}"
        ordner, h = site / name, alt.get(name)
        try:
            auktionen, scan = api.holen(f"/data/wow/ruleset/2/auctions/{nr}")
            scan = scan or jetzt()
            if not h or scan > h["scan"]:
                waren = api.holen(f"/data/wow/ruleset/2/auctions/{nr}/commodities")[0]
                posten = auswerten(auktionen.get("auctions") or [], (waren or {}).get("auctions") or [])
                if not posten:
                    raise ValueError("keine Auktionen erhalten")
                stand = scan - scan % STUNDE
                schreiben(ordner / f"stunde-{stand}.gz", ([id] + v for id, v in sorted(je_item(posten).items())))
                schreiben(ordner / "jetzt.gz", ([id, b] + v for (id, b), v in sorted(posten.items())))
                h = {"regel": regel, "fraktion": fraktion, "stand": stand, "scan": scan}
                neu += 1
                print(f"{name} {regel}/{fraktion}: {len(posten)} Einträge, Stand {time.strftime('%d.%m. %H:%M', time.gmtime(scan))} UTC")
        except Exception as e:                    # ein gestörtes Haus hält die anderen nicht auf
            fehler += 1
            print(f"::warning::{name}: {e}")
        if h:
            pflegen(ordner, jetzt())
            h["stunden"] = list(zeiten(ordner, "stunde"))
            h["pakete"] = {str(t): paket_stunden(f) for t, f in zeiten(ordner, "paket").items()}
            h["tage"] = list(zeiten(ordner, "tag"))
            h["sechs"] = list(zeiten(ordner, "sechs"))
            haeuser[name] = h
    for o in site.glob(f"{REGION}-*"):            # abgewählte Server nicht weiter veröffentlichen
        if o.is_dir() and o.name not in {f"{REGION}-{nr}" for nr in HAEUSER}:
            shutil.rmtree(o)
            neu += 1
    if fehler == len(HAEUSER):
        sys.exit("Kein einziges Auktionshaus geladen.")
    if neu:
        idx.write_text(json.dumps({"format": 1, "erstellt": jetzt(), "haeuser": haeuser}, separators=(",", ":")), encoding="utf-8")
        (site / "index.html").write_text("<!doctype html><meta charset=utf-8><title>AHf Database</title>AHf Database: AH-Preise für World of Warcraft Forever. "
                                         "Quelle: Blizzard Battle.net API. Kein Angebot von Blizzard Entertainment.", encoding="utf-8")
    if not neu and a.adresse and idx.exists() and not veroeffentlicht(a.adresse, idx):
        print("Letzter Stand fehlt auf der Seite, veröffentliche ihn noch einmal.")
        neu = 1
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"neu={'ja' if neu else 'nein'}\n")
    print(f"Fertig: {neu} Änderungen, {fehler} Häuser gestört. Server: {', '.join(SERVER)}")


if __name__ == "__main__":
    main()
