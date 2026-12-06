"""Haalt de Hevy-historie op en rekent de programmastand uit.

Draait in GitHub Actions, waar wel internettoegang naar Hevy is. Schrijft twee
bestanden weg die de Claude-routines lezen nadat ze de repo hebben gecloond:

    data/hevy-raw.json          alle sessies, onbewerkt
    data/programma-status.json  berekende stand: e1RM per lift, week, voorschrift

De rekenkunde staat bewust hier en niet in de routineprompt. Een model dat
percentages uit het hoofd vermenigvuldigt maakt fouten; Python niet.

Omgevingsvariabele: HEVY_API_KEY
"""

import copy
import datetime as dt
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

import herstel
import notities
import regelaar
import rpe_voorschrift

BASE = "https://api.hevyapp.com"
START = dt.date(2026, 9, 7)          # week 1, dag 1
LICHAAMSGEWICHT_TERUGVAL = 77.0
UITGANG = {"dip": 52.5, "pullup": 60.0, "squat": 100.0, "muscleup": None, "chinup": None}

LIFTS = {
    "dip": ("Chest Dip (Weighted)",),
    "pullup": ("Pull Up (Weighted)",),
    "squat": ("Squat (Barbell)",),
    # Hevy schrijft "Muscle Up", Kajs oefening heet "Band Assisted Muscle-Up".
    # Door dat streepje matchte de oude lijst de bandvariant niet, en meldde
    # het weekrapport dat de laatste muscle-up van 4 september was terwijl
    # Dylan er op 12 september nog mee trainde.
    "muscleup": ("Muscle Up", "Muscle-Up", "Muscle Up (Weighted)", "Bar Muscle Up",
                 "Band Assisted Muscle-Up"),
    # Tot 19 november 2026 telde de chin-up mee als pull-up. Hij is zwaarder te
    # trekken dan de wedstrijdpull-up, dus het weekrapport schreef 45 kg x 4
    # op 17 november toe aan de pull-up terwijl Dylan die dag alleen chin-ups
    # deed. Nu een eigen lift: wel gevolgd, niet in het totaal en geen doel.
    "chinup": ("Chin Up (Weighted)",),
}
KERNLIFTS = ("dip", "pullup", "squat", "muscleup")   # samen het wedstrijdtotaal
LICHAAMSGEBONDEN = {"dip", "pullup", "muscleup", "chinup"}   # percentage over systeembelasting

# reps -> {rpe: percentage van 1RM}
RPE_TABEL = {
    1: {6: .86, 7: .89, 8: .92, 9: .96, 10: 1.00},
    2: {6: .84, 7: .86, 8: .89, 9: .92, 10: .96},
    3: {6: .81, 7: .84, 8: .86, 9: .89, 10: .92},
    4: {6: .79, 7: .81, 8: .84, 9: .86, 10: .89},
    5: {6: .76, 7: .79, 8: .81, 9: .84, 10: .86},
    6: {6: .74, 7: .76, 8: .79, 9: .81, 10: .84},
    7: {6: .72, 7: .735, 8: .765, 9: .785, 10: .815},
    8: {6: .70, 7: .71, 8: .74, 9: .76, 10: .79},
}

# blok -> cyclusweek -> (sets, reps, percentage)
#
# De percentages zijn VERMOEIDHEIDSGECORRIGEERD. Een RPE-tabel geeft de waarde
# voor EEN set; bij meerdere sets op hetzelfde gewicht loopt de RPE per set op,
# ongeveer 2 procentpunt per extra set. De eerste versie van dit schema paste de
# eenzetswaarde toe op vier sets, waardoor set 4 op RPE 9 a 10 uitkwam. Deze
# tabellen liggen daarom 4 tot 6 punten lager, zodat de LAATSTE set op het
# RPE-plafond uitkomt en niet de eerste.
SCHEMA = {
    1: {  # dip en pull-up; squat heeft een eigen tabel
        1: (4, 5, .74), 2: (4, 5, .76), 3: (4, 5, .78),
        4: (5, 4, .81), 5: (4, 4, .84), 6: (2, 5, .62),
    },
    2: {1: (5, 3, .78), 2: (5, 3, .80), 3: (4, 3, .83),
        4: (4, 2, .86), 5: (3, 2, .89), 6: (2, 3, .66)},
    3: {1: (4, 2, .83), 2: (4, 2, .86), 3: (3, 2, .88),
        4: (4, 1, .92), 5: (2, 1, .95), 6: (2, 3, .66)},
    4: {1: (3, 2, .86), 2: (3, 1, .90), 3: (3, 1, .92),
        4: (2, 1, .95), 5: (1, 1, 1.00), 6: (2, 3, .62)},
}
SCHEMA_SQUAT_BLOK1 = {
    1: (5, 5, .72), 2: (5, 5, .74), 3: (5, 5, .76),
    4: (5, 5, .78), 5: (5, 5, .80), 6: (2, 5, .58),
}
RPE_PLAFOND = {1: 7, 2: 7.5, 3: 8, 4: 8, 5: 8.5, 6: 5}

DAGEN = {0: "Dip zwaar", 2: "Pull zwaar", 3: "Squat zwaar", 4: "Volume + muscle-up"}
DAG_KERNLIFT = {0: "dip", 2: "pullup", 3: "squat", 4: None}

# Streefwaarden per week, voor het weekrapport
TARGETS = {
    "dip":      [(12, 65), (24, 80), (36, 92), (48, 102), (52, 105)],
    "squat":    [(12, 120), (24, 135), (36, 148), (48, 157), (52, 160)],
    "pullup":   [(12, 65), (24, 70), (36, 75), (48, 79), (52, 80)],
    "muscleup": [(12, 0), (24, 10), (36, 16), (48, 21), (52, 22)],
}


def _met_herhaling(doe, pogingen=5):
    """Vangt 429 en tijdelijke serverfouten op met oplopende wachttijd.

    De Hevy API knijpt af bij te veel verkeer. Zonder deze lus faalt de hele
    ochtendrun op een enkele piek, en staat er geen routine klaar.
    """
    import time
    for poging in range(pogingen):
        try:
            return doe()
        except urllib.error.HTTPError as fout:
            if fout.code in (429, 500, 502, 503, 504) and poging < pogingen - 1:
                wacht = 2 ** poging * 5          # 5, 10, 20, 40 seconden
                print(f"  HTTP {fout.code}, opnieuw over {wacht}s")
                time.sleep(wacht)
                continue
            raise


def api(pad, key):
    def doe():
        req = urllib.request.Request(BASE + pad, headers={"api-key": key, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    return _met_herhaling(doe)


def alle_workouts(key):
    uit, pagina = [], 1
    while True:
        blok = api(f"/v1/workouts?page={pagina}&pageSize=10", key)
        rijen = blok.get("workouts") or []
        uit.extend(rijen)
        if not rijen or pagina >= blok.get("page_count", 1) or pagina > 60:
            return uit
        pagina += 1


def percentage(reps, rpe, falen):
    """Welk aandeel van het 1RM was deze set.

    De RPE telt mee: 80 kg x 5 op RPE 7 is een andere prestatie dan 80 x 5 tot
    falen. Dylan traint zijn kernlifts bewust op RPE 6 tot 8, dus juist die
    reps in reserve moeten in de schatting zitten; anders lijkt hij zwakker
    dan hij is. De tabel loopt van RPE 6 tot 10. Daaronder wordt een stap
    doorgetrokken tot RPE 5. Lager gaan we niet: zo ver van falen schat
    niemand de reserve nog betrouwbaar in, en een te optimistische schatting
    trekt elk voorgeschreven gewicht omhoog.
    """
    reps = max(1, min(int(reps or 1), 8))
    if rpe is None:
        rpe = 10 if falen else None
    if rpe is None:                       # geen RPE: Epley
        return 1.0 / (1.0 + reps / 30.0)
    rpe = max(5.0, min(float(rpe), 10.0))
    rij = RPE_TABEL[reps]
    if rpe < 6:
        stap = rij[7] - rij[6]
        return rij[6] - stap * (6 - rpe)
    onder = int(rpe)
    if onder >= 10:
        return rij[10]
    return rij[onder] + (rij[onder + 1] - rij[onder]) * (rpe - onder)


def e1rm(set_, bw, gebonden, rpe=None):
    """Geschat 1RM uit een set. rpe overschrijft het veld, bijvoorbeeld uit de notitie."""
    gewicht = float(set_.get("weight_kg") or 0)
    reps = set_.get("reps")
    if not reps:
        return None
    pct = percentage(reps, rpe if rpe is not None else set_.get("rpe"),
                     set_.get("type") == "failure")
    schatting = (bw + gewicht) / pct if gebonden else gewicht / pct
    # Extrapolatie vanaf hoge reps overschat structureel: een set van 7 of 8
    # zegt meer over je uithoudingsvermogen dan over je maximum. Afwaarderen.
    if reps >= 7:
        schatting *= 0.96
    elif reps == 6:
        schatting *= 0.98
    if gebonden:
        return round(schatting - bw, 1)
    return round(schatting, 1)


# Vanaf deze datum zet Dylan bij "Band Assisted Muscle-Up" in het gewichtsveld
# hoeveel de band meegeeft. Daarvoor stond daar altijd 0, ook met band: op
# 19 september was 0 kg x 8 @ RPE 8,5 een set met band, geen +21 kg.
BANDHULP_GELOGD_VANAF = "2026-10-15"


def muscleup_telt(titel, set_, datum):
    """Is deze muscle-up-set een echte lift, of oefenen?

    Het eigen template "Band Assisted Muscle-Up" heeft een gewichtsveld waarin
    Dylan noteert hoeveel de band meegeeft (zware band 50, lichte 25). Een set
    op 0 kg is dus een muscle-up zonder band: die telt voor het maximum, net als
    een gewone muscle-up met gelogd (extra) gewicht. Tot 6 december 2026 gold de
    hele bandoefening als oefenen, waardoor 3 muscle-ups zonder band @ RPE 9,5
    op 3 december geen schatting gaven. Een set zonder gewicht blijft een
    poging: op 4 september leverden twee pogingen waarbij Dylan "meteen viel"
    anders +14,6 kg op.
    """
    kg = set_.get("weight_kg")
    if kg is None:
        return False
    if "assisted" in (titel or "").lower():
        return float(kg) == 0 and datum >= BANDHULP_GELOGD_VANAF
    return True


def muscleup_rpe(set_, rpe):
    """De set en RPE waarmee een muscle-up zonder hulp meetelt.

    Kaj schrijft de RPE voor bij de sets met band. Een losse rep zonder band
    erachteraan ("laatste rep was zonder band") is daar geen deel van, dus het
    voorschrift geldt er niet voor: 0 kg x 1 op het voorschrift RPE 5 gaf op
    15 oktober +15 kg. Zonder eigen RPE telt zo'n set als set zonder RPE. De
    set komt terug zonder het ingevulde voorschrift, want e1rm() valt anders
    alsnog terug op het RPE-veld.
    """
    if set_.get("rpe_bron") == "voorschrift" and rpe == set_.get("rpe"):
        return dict(set_, rpe=None, rpe_bron=None), None
    return set_, rpe


def robuuste_e1rm(waarden):
    """Gemiddelde van de twee beste SESSIES, niet van de beste sets.

    waarden: lijst van (datum, e1rm). Per sessie telt alleen de beste set.

    Voorheen was dit de mediaan van de drie hoogste sets. Die kwamen vaak uit
    een en dezelfde sessie, en de beste set viel er dan altijd af. Bij een
    lifter die niet tot falen gaat is de zwaarste set met een eerlijke RPE
    juist de meest informatieve; door twee sessies te middelen telt die mee,
    terwijl een enkele te optimistisch gelogde dag nog maar half weegt.
    """
    if not waarden:
        return None
    per_sessie = {}
    for datum, v in waarden:
        per_sessie[datum] = max(v, per_sessie.get(datum, v))
    top = sorted(per_sessie.values(), reverse=True)[:2]
    return round(sum(top) / len(top), 1)


def afronden(x):
    return round(x * 2) / 2 if x < 5 else round(x / 2.5) * 2.5


def programma_positie(vandaag):
    dagen = (vandaag - START).days
    week = dagen // 7 + 1
    if week < 1:
        return {"week": 0, "cyclusweek": 1, "blok": 1, "voor_start": True,
                "deload": False, "startdatum": START.isoformat()}
    blok = 1 if week <= 12 else 2 if week <= 24 else 3 if week <= 36 else 4 if week <= 48 else 5
    cw = (week - 1) % 6 + 1
    return {"week": week, "cyclusweek": cw, "blok": blok, "voor_start": False,
            "deload": cw == 6, "startdatum": START.isoformat()}


def target_op_week(lift, week):
    if lift not in TARGETS:
        return None
    punten = TARGETS[lift]
    start = UITGANG[lift] or 0
    vorige_wk, vorige_val = 0, start
    for wk, val in punten:
        if week <= wk:
            deel = (week - vorige_wk) / (wk - vorige_wk) if wk > vorige_wk else 1
            return round(vorige_val + (val - vorige_val) * deel, 1)
        vorige_wk, vorige_val = wk, val
    return punten[-1][1]


STATE_PAD = pathlib.Path("data") / "regelaar.json"
REGELAAR_VERSIE = 2      # 2: beoordeling op RPE en e1RM, niet op sets en reps


def lees_state():
    if STATE_PAD.exists():
        try:
            return json.loads(STATE_PAD.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def schrijf_state(state):
    STATE_PAD.parent.mkdir(exist_ok=True)
    STATE_PAD.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")


def _matcht(titel, titels):
    titel = titel or ""
    return titel in titels or any(t.lower() in titel.lower() for t in titels)


def sessie_na(workouts, titels, na_datum):
    """Datum, werksets en notitie van de eerste sessie met deze lift vanaf na_datum."""
    kandidaten = []
    for w in workouts:
        datum = (w.get("start_time") or "")[:10]
        if not datum or datum < na_datum:
            continue
        for oef in w.get("exercises", []):
            if not _matcht(oef.get("title"), titels):
                continue
            werk = [s for s in oef.get("sets", []) if s.get("type") != "warmup"]
            if werk:
                kandidaten.append((datum, werk, oef.get("notes") or ""))
    if not kandidaten:
        return "", [], ""
    kandidaten.sort(key=lambda r: r[0])
    return kandidaten[0]


def laatste_notitie(workouts, titels):
    """De meest recente notitie bij deze oefening, voor het weekrapport."""
    beste = ("", "")
    for w in workouts:
        datum = (w.get("start_time") or "")[:10]
        for oef in w.get("exercises", []):
            if _matcht(oef.get("title"), titels) and (oef.get("notes") or "").strip():
                if datum > beste[0]:
                    beste = (datum, oef["notes"].strip()[:300])
    return {"datum": beste[0], "tekst": beste[1]} if beste[0] else None


def main():
    key = os.environ.get("HEVY_API_KEY", "").strip()
    if not key:
        sys.exit("HEVY_API_KEY ontbreekt in de omgeving.")

    try:
        workouts = alle_workouts(key)
        metingen = (api("/v1/body_measurements?page=1&pageSize=10", key) or {}).get("body_measurements") or []
    except urllib.error.HTTPError as e:
        sys.exit(f"Hevy API gaf HTTP {e.code}: {e.reason}")

    # Een leeg RPE-veld betekent: gedaan op Kajs voorgeschreven RPE (zie
    # rpe_voorschrift.py). hevy-raw.json blijft onbewerkt, dus eerst een kopie.
    ruw = copy.deepcopy(workouts)
    aangevuld = rpe_voorschrift.vul_aan(workouts, rpe_voorschrift.lees_dagen())

    bw = LICHAAMSGEWICHT_TERUGVAL
    gewichten = [(m.get("date"), m.get("weight_kg")) for m in metingen if m.get("weight_kg")]
    gewichten.sort()
    if gewichten:
        bw = float(gewichten[-1][1])
    bw_bron = "hevy" if gewichten else "terugval 77 kg"

    # Google Health wint van Hevy: daar weegt Dylan zich dagelijks, en een
    # weekgemiddelde schommelt tijdens de cut minder dan een losse weging.
    gezondheid = None
    pad_gezondheid = pathlib.Path("data") / "gezondheid.json"
    if pad_gezondheid.exists():
        try:
            gezondheid = json.loads(pad_gezondheid.read_text(encoding="utf-8"))
        except ValueError:
            gezondheid = None
    if gezondheid and gezondheid.get("status") == "ok":
        gem = (gezondheid.get("samenvatting") or {}).get("gewicht_7d_kg")
        if gem:
            bw, bw_bron = float(gem), "google health, gemiddelde 7 dagen"

    vandaag = dt.date.today()
    pos = programma_positie(vandaag)
    grens = vandaag - dt.timedelta(weeks=6)

    stand = {}
    for lift, titels in LIFTS.items():
        gebonden = lift in LICHAAMSGEBONDEN
        sessies, met_rpe, zonder_rpe = [], [], []
        for w in workouts:
            datum = (w.get("start_time") or "")[:10]
            if not datum:
                continue
            d = dt.date.fromisoformat(datum)
            for oef in w.get("exercises", []):
                if oef.get("title") not in titels and not any(
                        t.lower() in (oef.get("title") or "").lower() for t in titels):
                    continue
                met_band = "assisted" in (oef.get("title") or "").lower()
                werk = [s for s in oef.get("sets", [])
                        if s.get("type") != "warmup" and s.get("reps")]
                # Het RPE-veld in Hevy begint bij 6; lager staat in de notitie
                # ("eerste was rpe 4"). Die notitie wint, net als in de Sheet.
                rpes = notities.rpe_toewijzing(oef.get("notes") or "", len(werk),
                                               [s.get("rpe") for s in werk])
                for s, rpe in zip(werk, rpes):
                    # Een muscle-up met band, of zonder gelogd gewicht, is
                    # oefenen en geen lift. De sessie telt wel mee, anders lijkt
                    # het alsof er niet aan gewerkt wordt, maar er komt geen
                    # geschat maximum uit. Zie muscleup_telt().
                    oefenen = lift == "muscleup" and not muscleup_telt(oef.get("title"), s, datum)
                    if lift == "muscleup" and not oefenen:
                        s, rpe = muscleup_rpe(s, rpe)
                    v = None if oefenen else e1rm(s, bw, gebonden, rpe)
                    if v is None and not oefenen:
                        continue
                    sessies.append({"datum": datum, "gewicht": s.get("weight_kg"),
                                    "reps": s.get("reps"), "rpe": rpe,
                                    "type": s.get("type"), "e1rm": v,
                                    "variant": ("met band" if met_band else "poging")
                                    if oefenen else None})
                    if d >= grens and v is not None:
                        # Een set zonder RPE en niet tot falen zegt alleen dat
                        # het minstens zoveel was. Die telt pas als er niets
                        # beters is, anders drukt een lichte set de schatting.
                        heeft_rpe = rpe is not None or s.get("type") == "failure"
                        (met_rpe if heeft_rpe else zonder_rpe).append((datum, v))
        beste_recent = robuuste_e1rm(met_rpe or zonder_rpe)
        if beste_recent is None:
            beste_recent = UITGANG[lift]
        sessies.sort(key=lambda r: r["datum"])
        # Welke sets de schatting dragen, zodat het rapport het kan uitleggen.
        per_sessie = {}
        for r in sessies:
            if r["e1rm"] is None or r["datum"] < grens.isoformat():
                continue
            if r["rpe"] is None and r["type"] != "failure" and met_rpe:
                continue
            if r["e1rm"] > per_sessie.get(r["datum"], {}).get("e1rm", -1):
                per_sessie[r["datum"]] = r
        onderbouwing = sorted(per_sessie.values(), key=lambda r: -r["e1rm"])[:2]
        stand[lift] = {
            "e1rm": beste_recent,
            "e1rm_onderbouwing": [
                {"datum": r["datum"], "set": f"{r['gewicht']:g} kg x {r['reps']}"
                 + (f" @ RPE {r['rpe']:g}" if r["rpe"] is not None else ""),
                 "e1rm": r["e1rm"]} for r in onderbouwing if r["gewicht"] is not None],
            "bron": "hevy" if sessies else "uitgangswaarde",
            "target_nu": target_op_week(lift, max(pos["week"], 1)),
            "aantal_werksets_totaal": len(sessies),
            # Expliciet, zodat het weekrapport dit niet uit de sets hoeft af te
            # leiden en er ook oefensets zonder schatting in meetellen.
            "laatste_sessie": sessies[-1]["datum"] if sessies else None,
            "laatste_sets": sessies[-8:],
            "laatste_notitie": laatste_notitie(workouts, titels),
        }

    # ---- Terugkoppeling: was het vorige voorschrift te zwaar of te licht? ----
    state = lees_state()
    if state.get("versie") != REGELAAR_VERSIE:
        # Tot 4 oktober 2026 vergeleek de regelaar elke sessie met de sets en
        # reps van het eigen schema hierboven (5x4, 5x5), terwijl Dylan Kajs
        # schema traint (3x3, 3x6, 2x7). Elke sessie heette daardoor "0 van 5
        # sets gehaald" en alle drie de factoren zaten op de ondergrens van
        # 0,80, ook bij sets op RPE 6. Die factoren zeggen dus niets; opnieuw
        # beginnen op 1,0 met de beoordeling op RPE.
        for lift in ("dip", "pullup", "squat"):
            oud = state.setdefault(lift, {})
            if oud.get("factor", 1.0) != 1.0:
                oud.setdefault("log", []).append({
                    "datum": vandaag.isoformat(), "oordeel": "reset",
                    "reden": "oude beoordeling vergeleek met het verkeerde schema "
                             "(sets en reps i.p.v. RPE); factor terug naar 1,0",
                    "nieuwe_factor": 1.0, "kg": None, "kg_volgens_plan": None})
            oud["factor"] = 1.0
        state["versie"] = REGELAAR_VERSIE
    terugkoppeling = {}
    for lift in ("dip", "pullup", "squat"):
        titels = LIFTS[lift]
        eerder = state.get(lift, {})
        factor = float(eerder.get("factor", 1.0))
        vorig = eerder.get("laatste_voorschrift")
        al_beoordeeld = eerder.get("laatste_beoordeelde_sessie", "")
        oordeel = reden = None
        gemist = False
        if vorig:
            datum_na, sets_na, notitie_tekst = sessie_na(workouts, titels, vorig["datum"])
            # Elke sessie telt maar een keer mee. Zonder deze grendel zou een
            # tweede run op dezelfde dag de correctie dubbel toepassen.
            if sets_na and datum_na > al_beoordeeld:
                notitie = regelaar.lees_notitie(notitie_tekst)
                gebonden = lift in LICHAAMSGEBONDEN
                rpes = notities.rpe_toewijzing(notitie_tekst, len(sets_na),
                                               [s.get("rpe") for s in sets_na])
                schattingen = [e1rm(s, bw, gebonden, r)
                               if (r is not None or s.get("type") == "failure") else None
                               for s, r in zip(sets_na, rpes)]
                oordeel, reden = regelaar.beoordeel(
                    vorig, [dict(s, rpe=r) for s, r in zip(sets_na, rpes)], notitie,
                    schattingen, stand[lift]["e1rm"])
                if oordeel:
                    factor = regelaar.nieuwe_factor(factor, oordeel)
                    state.setdefault(lift, {})["laatste_beoordeelde_sessie"] = datum_na
            elif not sets_na:
                # Voorschrift stond klaar maar er is niet mee getraind. De
                # kalender loopt door, jouw lichaam niet: zonder deze controle
                # zou het gewicht blijven klimmen op een lift die stilstaat.
                dagen_stil = (vandaag - dt.date.fromisoformat(vorig["datum"])).days
                if dagen_stil >= 7:
                    gemist = True
                    reden = f"vorige sessie niet gedaan, {dagen_stil} dagen stil"
        terugkoppeling[lift] = {
            "factor": factor,
            "oordeel_vorige_sessie": oordeel,
            "reden": reden,
            "vorig_voorschrift": vorig,
            "gemist": gemist,
        }

    # ---- Voorschrift per kernlift voor deze cyclusweek ----
    cw, blok = pos["cyclusweek"], min(pos["blok"], 4)
    voorschrift = {}
    for lift in ("dip", "pullup", "squat"):
        tabel = SCHEMA_SQUAT_BLOK1 if (lift == "squat" and blok == 1) else SCHEMA[blok]
        sets, reps, pct = tabel[cw]
        basis = stand[lift]["e1rm"] or UITGANG[lift]
        factor = terugkoppeling[lift]["factor"]
        rauw = ((bw + basis) * pct - bw) if lift in LICHAAMSGEBONDEN else basis * pct
        volgens_plan = afronden(rauw)          # wat de bloktabel zonder correctie zegt
        kg = afronden(rauw * factor)

        # Sessie overgeslagen: niet verder klimmen dan wat er vorige keer stond.
        vorig = terugkoppeling[lift]["vorig_voorschrift"]
        vastgehouden = False
        if terugkoppeling[lift]["gemist"] and vorig and kg > vorig["kg"]:
            kg = vorig["kg"]
            vastgehouden = True

        redenen = []
        if terugkoppeling[lift]["oordeel_vorige_sessie"]:
            redenen.append(terugkoppeling[lift]["reden"])
        if vastgehouden:
            redenen.append(f"vastgehouden op {kg:g} kg omdat de vorige sessie niet gedaan is")

        voorschrift[lift] = {
            "sets": sets, "reps": reps, "percentage": round(pct * 100, 1),
            "kg": kg, "rpe_plafond": RPE_PLAFOND[cw],
            "correctiefactor": factor,
            "kg_volgens_plan": volgens_plan,
            "afwijking_kg": round(kg - volgens_plan, 1),
            "bijgesteld_omdat": " en ".join(redenen) if redenen else None,
            "sessie_gemist": terugkoppeling[lift]["gemist"],
        }
        state.setdefault(lift, {})["factor"] = factor
        state[lift]["laatste_voorschrift"] = {
            "datum": vandaag.isoformat(), "sets": sets, "reps": reps, "kg": kg,
        }
        log = state[lift].setdefault("log", [])
        oordeel = terugkoppeling[lift]["oordeel_vorige_sessie"]
        if oordeel or vastgehouden:
            log.append({"datum": vandaag.isoformat(),
                        "oordeel": oordeel or "gemist",
                        "reden": voorschrift[lift]["bijgesteld_omdat"],
                        "nieuwe_factor": factor,
                        "kg": kg,
                        "kg_volgens_plan": volgens_plan})
            del log[:-20]
    schrijf_state(state)

    # Nalevingscijfers over de verslagweek: maandag tot en met de laatste zondag.
    # Het weekrapport draait op maandagochtend; dan gaat het over gisteren en
    # de zes dagen daarvoor, niet over een venster dat over twee weken valt.
    verslag_zondag = vandaag - dt.timedelta(days=(vandaag.weekday() + 1) % 7)
    week_grens = verslag_zondag - dt.timedelta(days=6)
    dipsets = pullsets = kern_totaal = kern_met_rpe = kern_falen = kern_aangenomen = 0
    sessiedagen, sessies_week = set(), []
    for w in workouts:
        datum = (w.get("start_time") or "")[:10]
        if not datum or not (week_grens <= dt.date.fromisoformat(datum) <= verslag_zondag):
            continue
        sessiedagen.add(datum)
        sessies_week.append({"datum": datum, "titel": w.get("title")})
        for oef in w.get("exercises", []):
            titel = oef.get("title") or ""
            werk = [s for s in oef.get("sets", []) if s.get("type") != "warmup"]
            if titel in LIFTS["dip"] or titel == "Chest Dip":
                dipsets += len(werk)
            # Chin-ups zijn trekwerk en tellen hier wel mee, net als voorheen.
            if titel in LIFTS["pullup"] + LIFTS["chinup"] or titel == "Pull Up":
                pullsets += len(werk)
            if any(titel in t for t in LIFTS.values()):
                kern_totaal += len(werk)
                kern_met_rpe += sum(1 for s in werk if s.get("rpe") is not None)
                kern_aangenomen += sum(1 for s in werk if s.get("rpe_bron") == "voorschrift")
                kern_falen += sum(1 for s in werk if s.get("type") == "failure")

    # ---- Herstel: slaap, stappen en vermoeidheid uit je Hevy-notities ----
    herstel_dagen = []
    for w in sorted(workouts, key=lambda x: x.get("start_time") or "", reverse=True)[:14]:
        gevonden = herstel.uit_workout(w)
        if gevonden:
            gevonden["datum"] = (w.get("start_time") or "")[:10]
            herstel_dagen.append(gevonden)
    herstel_oordeel = herstel.beoordeel(herstel_dagen[0] if herstel_dagen else {})

    status = {
        "gegenereerd_op": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "vandaag": vandaag.isoformat(),
        "weekdag": vandaag.weekday(),
        "dagthema": DAGEN.get(vandaag.weekday()),
        "kernlift_vandaag": DAG_KERNLIFT.get(vandaag.weekday()),
        "positie": pos,
        "lichaamsgewicht": bw,
        "lichaamsgewicht_bron": bw_bron,
        "gezondheid": {
            "status": (gezondheid or {}).get("status", "niet_gekoppeld"),
            "opgehaald": (gezondheid or {}).get("opgehaald"),
            "fout": (gezondheid or {}).get("fout"),
            "streefgewicht_kg": 73,
            **((gezondheid or {}).get("samenvatting") or {}),
        },
        "stand": stand,
        "voorschrift_deze_week": voorschrift,
        "terugkoppeling": terugkoppeling,
        "herstel": {"recent": herstel_dagen[:7], "oordeel": herstel_oordeel},
        "verslagweek": {
            **programma_positie(verslag_zondag),
            "van": week_grens.isoformat(), "tot_en_met": verslag_zondag.isoformat(),
            # Op welke dag een sessie viel zegt weinig: Dylan schuift. De titel
            # van de routine (SL 1 = maandag van Kaj, enzovoort) zegt welke het was.
            "sessies": sorted(sessies_week, key=lambda s: s["datum"]),
        },
        # Hiermee ziet het rapport of de data compleet is en of het al verstuurd is.
        "laatste_training": max(((w.get("start_time") or "") for w in workouts), default=None),
        "e1rm_methode": ("Per set: RPE-tabel (RTS), RPE uit de notitie, anders uit het veld, "
                         "anders de RPE die Kaj voorschreef (een leeg veld betekent: zoals "
                         "voorgeschreven; bij een bereik telt de bovenkant), "
                         "geldig van RPE 5 tot 10; bij dip, pull-up, chin-up en muscle-up over "
                         "lichaamsgewicht plus extra gewicht. Per lift: gemiddelde van de "
                         "beste set uit de twee beste sessies van de laatste 6 weken. "
                         "Sets zonder RPE tellen alleen als er geen sets met RPE zijn. "
                         "De chin-up is een eigen lift (stand.chinup): niet in het totaal, "
                         "geen target; tot 19 november 2026 telde hij als pull-up. "
                         "Muscle-up: alleen sets zonder hulp tellen, dus een gewone "
                         "muscle-up met gelogd gewicht of een set van 'Band Assisted "
                         "Muscle-Up' op 0 kg (geen band; het gewichtsveld is daar de "
                         "hulp van de band, pas gelogd vanaf 15 oktober 2026). Sets met band "
                         "zijn oefenen, zonder schatting. Kajs voorgeschreven RPE geldt niet "
                         "voor een losse muscle-up zonder band na de bandsets."),
        "afgelopen_7_dagen": {
            "sessies": len(sessiedagen),
            "dipwerksets": dipsets, "dipdoel": 10,
            "pullupwerksets": pullsets, "pullupdoel": 7,
            "kernsets": kern_totaal,
            "kernsets_met_rpe": kern_met_rpe,
            "kernsets_rpe_volgens_voorschrift": kern_aangenomen,
            "kernsets_tot_falen": kern_falen,
        },
        "totaal_nu": round(sum(
            (stand[l]["e1rm"] or 0) for l in KERNLIFTS), 1),
        "totaal_doel": 367,
    }

    uit = pathlib.Path("data")
    uit.mkdir(exist_ok=True)
    (uit / "hevy-raw.json").write_text(
        json.dumps({"lichaamsmetingen": metingen, "workouts": ruw}, indent=1, ensure_ascii=False),
        encoding="utf-8")
    (uit / "programma-status.json").write_text(
        json.dumps(status, indent=1, ensure_ascii=False), encoding="utf-8")

    print(f"{len(workouts)} sessies opgehaald, lichaamsgewicht {bw} kg")
    print(f"{aangevuld} sets zonder RPE aangevuld met Kajs voorschrift")
    print(f"week {pos['week']}, cyclusweek {pos['cyclusweek']}, blok {pos['blok']}")
    for lift in ("dip", "pullup", "squat"):
        v = voorschrift[lift]
        print(f"  {lift:8s} e1RM {stand[lift]['e1rm']:>6} -> {v['sets']}x{v['reps']} @ {v['kg']} kg")


if __name__ == "__main__":
    main()
