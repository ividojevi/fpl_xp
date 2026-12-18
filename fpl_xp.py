#!/usr/bin/env python3
"""
FPL kalkulator očekivanih bodova (xP)
=====================================

Što radi:
  1. Povuče podatke sa službenog FPL API-ja (igrači, raspored, povijest).
  2. Izračuna jačinu napada i obrane svakog tima iz xG-a.
  3. Za svakog igrača procijeni koliko će igrati i koliko bodova očekuje
     u sljedećih nekoliko kola (polazište mu je njegova prošla sezona).
  4. Backtest: "vrati se u prošlost" i provjeri kako bi model prošao u već
     odigranim kolima, u usporedbi s jednostavnim metodama.
  5. Spremi rezultat u  docs/index.html  (web tablica) i  docs/xp.csv  (za Excel).

Pokretanje:  python fpl_xp.py
Ne treba instalirati nikakve dodatne pakete, samo Python 3.9+.

Sve brojke koje bi možda htio mijenjati nalaze se odmah ispod, u POSTAVKAMA.
"""

import csv
import glob
import html
import json
import math
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.request import Request, urlopen

# =====================================================================
# POSTAVKE  (slobodno mijenjaj)
# =====================================================================

BROJ_KOLA = 5            # koliko kola unaprijed računamo
POLUZIVOT_MINUTE = 3     # koliko brzo "zaboravljamo" stare minute (u utakmicama)
POLUZIVOT_STATISTIKE = 8 # isto, za xG, xA, obrane... (u utakmicama)
POLUZIVOT_TIMOVA_DANA = 75  # jačina timova: utakmica stara 75 dana vrijedi pola
PRIOR_MINUTE = 180       # "lažne" minute prosječnog igrača te pozicije
UDIO_PROSLE_SEZONE = 0.25  # prošla sezona vrijedi kao 25 % svojih minuta
                           # (cijela sezona ≈ 850 minuta "polazišta")
OZLJEDA_NIZ = 3          # 3+ utakmice zaredom s 0 minuta, pa opet igra = bio je ozlijeđen
UDIO_XG_ZA_TIMOVE = 0.7  # jačina tima: 70 % xG, 30 % stvarni golovi
BACKTEST_OD_KOLA = 4     # backtest počinje od ovog kola (prije toga premalo podataka)

IZLAZNA_MAPA = "docs"    # GitHub Pages objavljuje baš ovu mapu

# --- Moja momčad ---
MOJ_FPL_ID = 2814714     # tvoj FPL ID
BESPLATNI_TRANSFERI = None  # None = program sam procijeni; ili upiši broj ako griješi
TEZINE_KOLA = [1.0, 0.85, 0.7, 0.6, 0.5]  # koliko vrijedi svako sljedeće kolo pri transferima
CIJENA_HITA = 4          # -4 boda za svaki transfer preko besplatnih

# FPL pravila bodovanja (provjeri na početku sezone jesu li se promijenila!)
POZICIJE = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
BODOVI_GOL = {1: 10, 2: 6, 3: 5, 4: 4}
BODOVI_ASIST = 3
BODOVI_CS = {1: 4, 2: 4, 3: 1, 4: 0}
DEFCON_PRAG = {1: None, 2: 10, 3: 12, 4: 12}   # obrambene akcije za 2 boda
DEFCON_BODOVI = 2

API = "https://fantasy.premierleague.com/api/"


# =====================================================================
# 1. DOHVAT PODATAKA
# =====================================================================

def dohvati(put, pokusaja=4):
    """Skine jedan JSON s FPL API-ja. Ako ne uspije, pokuša ponovno."""
    for i in range(pokusaja):
        try:
            zahtjev = Request(API + put, headers={"User-Agent": "Mozilla/5.0 (fpl-xp)"})
            with urlopen(zahtjev, timeout=30) as odgovor:
                return json.loads(odgovor.read().decode("utf-8"))
        except Exception as greska:
            if i == pokusaja - 1:
                raise RuntimeError(f"Ne mogu dohvatiti {put}: {greska}")
            time.sleep(2 * (i + 1))


def ucitaj_sve():
    print("Dohvaćam osnovne podatke...")
    osnovno = dohvati("bootstrap-static/")
    utakmice = dohvati("fixtures/")

    igraci = [e for e in osnovno["elements"] if e["element_type"] in POZICIJE]
    s_minutama = [e for e in igraci if e.get("minutes", 0) > 0]
    print(f"Dohvaćam povijest za {len(s_minutama)} igrača (traje minutu-dvije)...")

    def sazetak(e):
        d = dohvati(f"element-summary/{e['id']}/")
        return e["id"], d.get("history", []), d.get("history_past", [])

    povijesti, prosle = {}, {}
    with ThreadPoolExecutor(max_workers=8) as bazen:
        for pid, ova, stare in bazen.map(sazetak, s_minutama):
            povijesti[pid] = ova
            prosle[pid] = stare
    return osnovno, utakmice, povijesti, prosle


# =====================================================================
# 2. MALA MATEMATIKA
# =====================================================================

def poisson_niz(lam, do_k):
    """Vjerojatnosti P(X=0), P(X=1), ... P(X=do_k) za Poisson(lam)."""
    p = [math.exp(-lam)]
    for k in range(1, do_k + 1):
        p.append(p[-1] * lam / k)
    return p


def p_barem(prag, lam):
    """Vjerojatnost da Poisson(lam) bude >= prag."""
    if lam <= 0:
        return 0.0
    return max(0.0, 1.0 - sum(poisson_niz(lam, prag - 1)))


def ocekivano_cijelih(lam, djelitelj):
    """Očekivani broj cijelih 'paketa', npr. 1 bod na svake 3 obrane."""
    if lam <= 0:
        return 0.0
    do_k = int(lam * 4 + 40)
    return sum((k // djelitelj) * p for k, p in enumerate(poisson_niz(lam, do_k)))


def broj(red, kljuc):
    """FPL neke brojeve šalje kao tekst ("0.45"), ovo ih pretvara u broj."""
    try:
        return float(red.get(kljuc) or 0)
    except (TypeError, ValueError):
        return 0.0


def u_vrijeme(tekst):
    if not tekst:
        return None
    return datetime.fromisoformat(tekst.replace("Z", "+00:00"))


def rangovi(vrijednosti):
    """Rang svake vrijednosti (izjednačeni dobiju prosječni rang)."""
    poredak = sorted(range(len(vrijednosti)), key=lambda i: vrijednosti[i])
    r = [0.0] * len(vrijednosti)
    i = 0
    while i < len(poredak):
        j = i
        while j + 1 < len(poredak) and vrijednosti[poredak[j + 1]] == vrijednosti[poredak[i]]:
            j += 1
        for k in range(i, j + 1):
            r[poredak[k]] = (i + j) / 2
        i = j + 1
    return r


def korelacija_ranga(a, b):
    """Spearmanova korelacija: 1 = savršeno isti poredak, 0 = nikakva veza."""
    if len(a) < 3:
        return 0.0
    ra, rb = rangovi(a), rangovi(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    kov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va = math.sqrt(sum((x - ma) ** 2 for x in ra))
    vb = math.sqrt(sum((y - mb) ** 2 for y in rb))
    return kov / (va * vb) if va and vb else 0.0


# =====================================================================
# 3. JAČINA TIMOVA
# =====================================================================

def jacina_timova(utakmice, povijesti, id_timova, prije_kola=None, sada=None):
    """
    Vraća:
      napad[tim], obrana[tim]  -> 1.0 je prosjek lige; napad 1.3 = 30 % jači napad,
                                  obrana 1.3 = prima 30 % više od prosjeka
      mu_doma, mu_gosti        -> prosječni golovi domaćina / gosta u ligi
    prije_kola: za backtest, koristi samo utakmice prije tog kola.
    """
    sada = sada or datetime.now(timezone.utc)
    po_id = {u["id"]: u for u in utakmice}

    # Zbroji xG svih igrača po (utakmica, tim)
    xg = defaultdict(float)
    for redovi in povijesti.values():
        for r in redovi:
            u = po_id.get(r.get("fixture"))
            if not u:
                continue
            tim = u["team_h"] if r.get("was_home") else u["team_a"]
            xg[(u["id"], tim)] += broj(r, "expected_goals")

    odigrane = []  # (tezina, domacin, gost, golovi_domacina, golovi_gosta)
    for u in utakmice:
        if not u.get("finished") or u.get("team_h_score") is None:
            continue
        if prije_kola is not None and (u.get("event") or 0) >= prije_kola:
            continue
        vrijeme = u_vrijeme(u.get("kickoff_time")) or sada
        dana = max(0.0, (sada - vrijeme).total_seconds() / 86400)
        tezina = 0.5 ** (dana / POLUZIVOT_TIMOVA_DANA)
        gh, ga = u["team_h_score"], u["team_a_score"]
        xh, xa = xg.get((u["id"], u["team_h"]), 0), xg.get((u["id"], u["team_a"]), 0)
        if xh + xa > 0:
            gh = UDIO_XG_ZA_TIMOVE * xh + (1 - UDIO_XG_ZA_TIMOVE) * gh
            ga = UDIO_XG_ZA_TIMOVE * xa + (1 - UDIO_XG_ZA_TIMOVE) * ga
        odigrane.append((tezina, u["team_h"], u["team_a"], gh, ga))

    napad = {t: 1.0 for t in id_timova}
    obrana = {t: 1.0 for t in id_timova}
    if not odigrane:
        return napad, obrana, 1.5, 1.2

    sw = sum(o[0] for o in odigrane)
    mu_doma = sum(o[0] * o[3] for o in odigrane) / sw
    mu_gosti = sum(o[0] * o[4] for o in odigrane) / sw

    # Nekoliko krugova: jačina se korigira za to protiv koga je tim igrao
    PRIOR = 3.0
    for _ in range(15):
        nap_br, nap_naz = defaultdict(float), defaultdict(float)
        obr_br, obr_naz = defaultdict(float), defaultdict(float)
        for w, h, a, gh, ga in odigrane:
            nap_br[h] += w * gh; nap_naz[h] += w * mu_doma * obrana[a]
            nap_br[a] += w * ga; nap_naz[a] += w * mu_gosti * obrana[h]
            obr_br[h] += w * ga; obr_naz[h] += w * mu_gosti * napad[a]
            obr_br[a] += w * gh; obr_naz[a] += w * mu_doma * napad[h]
        napad = {t: (nap_br[t] + PRIOR) / (nap_naz[t] + PRIOR) for t in id_timova}
        obrana = {t: (obr_br[t] + PRIOR) / (obr_naz[t] + PRIOR) for t in id_timova}
        sn = sum(napad.values()) / len(napad)
        so = sum(obrana.values()) / len(obrana)
        napad = {t: v / sn for t, v in napad.items()}
        obrana = {t: v / so for t, v in obrana.items()}

    return napad, obrana, mu_doma, mu_gosti


# =====================================================================
# 4. STATISTIKA IGRAČA
# =====================================================================

STATS = {
    "xg": "expected_goals",
    "xa": "expected_assists",
    "dc": "defensive_contribution",
    "obrane": "saves",
    "bonus": "bonus",
    "zuti": "yellow_cards",
    "crveni": "red_cards",
}


def prosjek_pozicija(povijesti, pozicija_igraca):
    """Prosjek svake statistike po 90 minuta za svaku poziciju."""
    zbroj = defaultdict(lambda: defaultdict(float))
    minute = defaultdict(float)
    for pid, redovi in povijesti.items():
        poz = pozicija_igraca.get(pid)
        for r in redovi:
            minute[poz] += broj(r, "minutes")
            for kratko, dugo in STATS.items():
                zbroj[poz][kratko] += broj(r, dugo)
    return {
        poz: {k: (zbroj[poz][k] / minute[poz] * 90 if minute[poz] else 0) for k in STATS}
        for poz in POZICIJE
    }


def polaziste_igraca(stare_sezone, prior_poz):
    """
    Polazište za igrača = njegova prošla PL sezona (ako postoji),
    malo povučena prema prosjeku pozicije. Vraća (stopa po 90, težina u minutama).
    """
    if not stare_sezone:
        return prior_poz, PRIOR_MINUTE
    zadnja = sorted(stare_sezone, key=lambda s: s.get("season_name") or "")[-1]
    m = broj(zadnja, "minutes")
    if m < 90:
        return prior_poz, PRIOR_MINUTE
    p = {}
    for kratko, dugo in STATS.items():
        if dugo not in zadnja:     # starije sezone nemaju npr. obrambene akcije
            p[kratko] = prior_poz[kratko]
            continue
        stopa = broj(zadnja, dugo) / m * 90
        p[kratko] = (stopa * m + prior_poz[kratko] * PRIOR_MINUTE) / (m + PRIOR_MINUTE)
    return p, PRIOR_MINUTE + UDIO_PROSLE_SEZONE * min(m, 3420)


def bez_ozljeda(mins):
    """
    Vraća True/False za svaku utakmicu: koristimo li je za procjenu minuta.
    Niz od OZLJEDA_NIZ+ nula nakon kojeg igrač opet igra izbacujemo
    (bio je ozlijeđen, nije sjedio na klupi).
    """
    koristi = [True] * len(mins)
    i = 0
    while i < len(mins):
        if mins[i] == 0:
            j = i
            while j < len(mins) and mins[j] == 0:
                j += 1
            if j - i >= OZLJEDA_NIZ and j < len(mins):
                for k in range(i, j):
                    koristi[k] = False
            i = j
        else:
            i += 1
    return koristi


def statistika_igraca(redovi, prior90, prior_min):
    redovi = sorted(redovi, key=lambda r: (r.get("kickoff_time") or "", r.get("round") or 0))
    if not redovi:
        return None
    mins = [broj(r, "minutes") for r in redovi]

    # --- minute (kratko pamćenje, uloga se brzo mijenja; ozljede ne računamo) ---
    m_min = [m for m, k in zip(mins, bez_ozljeda(mins)) if k]
    n = len(m_min)
    w = [0.5 ** ((n - 1 - i) / POLUZIVOT_MINUTE) for i in range(n)]
    sw = sum(w)
    p_igra = sum(wi for wi, m in zip(w, m_min) if m > 0) / sw
    p60 = sum(wi for wi, m in zip(w, m_min) if m >= 60) / sw
    w_igrao = sum(wi for wi, m in zip(w, m_min) if m > 0)
    min_kad_igra = (sum(wi * m for wi, m in zip(w, m_min) if m > 0) / w_igrao) if w_igrao else 0

    # --- učinak po 90 minuta: ova sezona (novije vrijedi više) + polazište ---
    n = len(redovi)
    w2 = [0.5 ** ((n - 1 - i) / POLUZIVOT_STATISTIKE) for i in range(n)]
    ukupno_min = sum(wi * m for wi, m in zip(w2, mins))
    stvarne_min = sum(mins)
    po90 = {}
    for kratko, dugo in STATS.items():
        ukupno = sum(wi * broj(r, dugo) for wi, r in zip(w2, redovi))
        ova = ukupno / ukupno_min * 90 if ukupno_min else prior90[kratko]
        po90[kratko] = (ova * stvarne_min + prior90[kratko] * prior_min) / (stvarne_min + prior_min)

    return {"p_igra": p_igra, "p60": p60, "min_kad_igra": min_kad_igra, **po90}


def dostupnost(igrac, koje_kolo):
    """
    0..1, koliko je igrač dostupan (ozljede, suspenzije).
    koje_kolo = 0 za sljedeće kolo, 1 za ono nakon itd.
    Za kasnija kola pretpostavljamo postupni povratak (gruba procjena).
    """
    status = igrac.get("status")
    sansa = igrac.get("chance_of_playing_next_round")
    if status == "u":          # otišao iz lige / nedostupan
        return 0.0
    if sansa is None:
        baza = 1.0 if status == "a" else 0.0
    else:
        baza = sansa / 100
    return min(1.0, baza + 0.25 * koje_kolo)


# =====================================================================
# 5. OČEKIVANI BODOVI ZA JEDNU UTAKMICU
# =====================================================================

def xp_utakmica(s, poz, lam_za, lam_protiv, f_napad, f_obrane, dost):
    p_igra = s["p_igra"] * dost
    p60 = s["p60"] * dost
    m = s["min_kad_igra"]
    t = p_igra * m / 90            # očekivani udio utakmice na terenu

    b = {}
    b["nastup"] = p_igra * 1 + p60 * 1
    b["golovi"] = s["xg"] * t * f_napad * BODOVI_GOL[poz]
    b["asist"] = s["xa"] * t * f_napad * BODOVI_ASIST
    b["cs"] = p60 * math.exp(-lam_protiv) * BODOVI_CS[poz]
    b["primljeni"] = -p60 * ocekivano_cijelih(lam_protiv, 2) if poz in (1, 2) else 0.0
    b["obrane"] = p_igra * ocekivano_cijelih(s["obrane"] * m / 90 * f_obrane, 3) if poz == 1 else 0.0
    prag = DEFCON_PRAG[poz]
    b["defcon"] = p_igra * DEFCON_BODOVI * p_barem(prag, s["dc"] * m / 90) if prag else 0.0
    b["bonus"] = s["bonus"] * t
    b["kartoni"] = -(s["zuti"] * 1 + s["crveni"] * 3) * t
    return b


# =====================================================================
# 6. PREDVIĐANJE (koristi se i uživo i u backtestu)
# =====================================================================

def predvidi(osnovno, utakmice, povijesti, prosle, kola, sada=None, uzivo=True):
    """
    Za zadana kola vrati {id_igraca: {...}} s xP po kolu.
    uzivo=False (backtest): ne znamo tadašnje ozljede pa ih ne koristimo,
    a jačina timova računa se samo iz utakmica prije prvog zadanog kola.
    """
    timovi = {t["id"]: t for t in osnovno["teams"]}
    igraci = [e for e in osnovno["elements"] if e["element_type"] in POZICIJE]
    pozicija = {e["id"]: e["element_type"] for e in igraci}

    napad, obrana, mu_doma, mu_gosti = jacina_timova(
        utakmice, povijesti, list(timovi),
        prije_kola=None if uzivo else kola[0], sada=sada)
    mu_prosjek = (mu_doma + mu_gosti) / 2
    prior_poz = prosjek_pozicija(povijesti, pozicija)

    raspored = defaultdict(list)
    for u in utakmice:
        if u.get("event") in kola:
            raspored[(u["team_h"], u["event"])].append((u["team_a"], True))
            raspored[(u["team_a"], u["event"])].append((u["team_h"], False))

    izlaz = {}
    for e in igraci:
        poz, tim = e["element_type"], e["team"]
        prior90, prior_min = polaziste_igraca(prosle.get(e["id"]), prior_poz[poz])
        s = statistika_igraca(povijesti.get(e["id"], []), prior90, prior_min)
        if not s:
            continue
        po_kolu, protivnici, razrada = [], [], defaultdict(float)
        for i, kolo in enumerate(kola):
            dost = dostupnost(e, i) if uzivo else 1.0
            ukupno, opis = 0.0, []
            for protivnik, doma in raspored.get((tim, kolo), []):
                mu_za, mu_pr = (mu_doma, mu_gosti) if doma else (mu_gosti, mu_doma)
                lam_za = mu_za * napad[tim] * obrana[protivnik]
                lam_protiv = mu_pr * napad[protivnik] * obrana[tim]
                f_napad = lam_za / (mu_prosjek * napad[tim])
                f_obrane = lam_protiv / (mu_prosjek * obrana[tim])
                b = xp_utakmica(s, poz, lam_za, lam_protiv, f_napad, f_obrane, dost)
                ukupno += sum(b.values())
                if i == 0:
                    for k, v in b.items():
                        razrada[k] += v
                opis.append(timovi[protivnik]["short_name"] + (" (d)" if doma else " (g)"))
            po_kolu.append(round(ukupno, 2))
            protivnici.append(", ".join(opis) if opis else "—")
        izlaz[e["id"]] = {
            "kola": po_kolu,
            "protivnici": protivnici,
            "razrada": {k: round(v, 2) for k, v in razrada.items()},
            "p_igra": round(s["p_igra"] * (dostupnost(e, 0) if uzivo else 1.0), 2),
        }

    jacina = sorted(
        [{"tim": timovi[t]["short_name"], "napad": round(napad[t], 2), "obrana": round(obrana[t], 2)}
         for t in timovi],
        key=lambda r: r["napad"] / r["obrana"], reverse=True)
    return izlaz, jacina


def izracunaj(osnovno, utakmice, povijesti, prosle):
    sljedece = next((e for e in osnovno["events"] if e.get("is_next")), None)
    if not sljedece:
        sys.exit("Nema sljedećeg kola (sezona je gotova?).")
    zadnje_kolo = max(e["id"] for e in osnovno["events"])
    kola = [k for k in range(sljedece["id"], sljedece["id"] + BROJ_KOLA) if k <= zadnje_kolo]

    pred, jacina = predvidi(osnovno, utakmice, povijesti, prosle, kola)
    timovi = {t["id"]: t for t in osnovno["teams"]}

    rezultati = []
    for e in osnovno["elements"]:
        p = pred.get(e["id"])
        if not p:
            continue
        rezultati.append({
            "id": e["id"],
            "ime": e["web_name"],
            "tim": timovi[e["team"]]["short_name"],
            "poz": POZICIJE[e["element_type"]],
            "cijena": e["now_cost"] / 10,
            "vlasnistvo": float(e.get("selected_by_percent") or 0),
            "fpl_ep": broj(e, "ep_next"),
            "vijesti": e.get("news") or "",
            "ukupno": round(sum(p["kola"]), 2),
            **p,
        })
    rezultati.sort(key=lambda r: r["ukupno"], reverse=True)
    return rezultati, kola, jacina


# =====================================================================
# 7. BACKTEST I PRAĆENJE UŽIVO
# =====================================================================

def ocjena(predvidjeno, stvarno):
    """Tri mjere uspješnosti za jedan skup predviđanja."""
    n = len(stvarno)
    gres = sum(abs(p - s) for p, s in zip(predvidjeno, stvarno)) / n
    kor = korelacija_ranga(predvidjeno, stvarno)
    top = sorted(range(n), key=lambda i: predvidjeno[i], reverse=True)[:20]
    top20 = sum(stvarno[i] for i in top) / len(top)
    return {"greska": round(gres, 3), "korelacija": round(kor, 3), "top20": round(top20, 2)}


def backtest(osnovno, utakmice, povijesti, prosle):
    """
    Za svako odigrano kolo: predvidi ga koristeći SAMO podatke prije njega,
    pa usporedi sa stvarnim bodovima. Usporedba s dvije jednostavne metode:
      - prosjek bodova po utakmici u sezoni
      - forma (prosjek zadnje 4 utakmice)
    """
    odigrana = [e["id"] for e in osnovno["events"] if e.get("finished")]
    po_kolu = []
    for g in odigrana:
        if g < BACKTEST_OD_KOLA:
            continue
        do_tada = {pid: [r for r in redovi if (r.get("round") or 0) < g]
                   for pid, redovi in povijesti.items()}
        do_tada = {pid: r for pid, r in do_tada.items() if r}
        pocetak = min((u_vrijeme(u.get("kickoff_time")) for u in utakmice
                       if u.get("event") == g and u.get("kickoff_time")), default=None)
        pred, _ = predvidi(osnovno, utakmice, do_tada, prosle, [g], sada=pocetak, uzivo=False)

        model, prosjek, forma, stvarno = [], [], [], []
        for pid, redovi in do_tada.items():
            ovo_kolo = [r for r in povijesti[pid] if r.get("round") == g]
            if not ovo_kolo or pid not in pred:
                continue  # igrač tada nije bio u igri ili mu je tim imao prazno kolo
            bodovi = [broj(r, "total_points") for r in redovi]
            model.append(pred[pid]["kola"][0])
            prosjek.append(sum(bodovi) / len(bodovi) * len(ovo_kolo))
            forma.append(sum(bodovi[-4:]) / len(bodovi[-4:]) * len(ovo_kolo))
            stvarno.append(sum(broj(r, "total_points") for r in ovo_kolo))
        if len(stvarno) < 30:
            continue
        po_kolu.append({
            "kolo": g, "igraca": len(stvarno),
            "model": ocjena(model, stvarno),
            "prosjek": ocjena(prosjek, stvarno),
            "forma": ocjena(forma, stvarno),
        })
    return po_kolu


def spremi_predvidjanje(rezultati, kola):
    """
    Zapiše naše xP i FPL-ovu procjenu za sljedeće kolo. Svako pokretanje
    prije roka prepiše datoteku, pa ostane zadnja verzija prije deadlinea.
    """
    mapa = os.path.join(IZLAZNA_MAPA, "predvidjanja")
    os.makedirs(mapa, exist_ok=True)
    podaci = {"kolo": kola[0],
              "vrijeme": datetime.now(timezone.utc).isoformat(timespec="minutes"),
              "igraci": {str(r["id"]): [r["kola"][0], r["fpl_ep"]] for r in rezultati}}
    with open(os.path.join(mapa, f"gw{kola[0]}.json"), "w", encoding="utf-8") as f:
        json.dump(podaci, f)


def usporedba_uzivo(osnovno, povijesti):
    """Za kola koja smo predvidjeli unaprijed i koja su odigrana: mi vs FPL."""
    odigrana = {e["id"] for e in osnovno["events"] if e.get("finished")}
    izlaz = []
    for put in sorted(glob.glob(os.path.join(IZLAZNA_MAPA, "predvidjanja", "gw*.json"))):
        with open(put, encoding="utf-8") as f:
            podaci = json.load(f)
        g = podaci["kolo"]
        if g not in odigrana:
            continue
        nas, fpl, stvarno = [], [], []
        for pid, (xp, ep) in podaci["igraci"].items():
            redovi = [r for r in povijesti.get(int(pid), []) if r.get("round") == g]
            if not redovi:
                continue
            nas.append(xp); fpl.append(ep)
            stvarno.append(sum(broj(r, "total_points") for r in redovi))
        if len(stvarno) >= 30:
            izlaz.append({"kolo": g, "igraca": len(stvarno),
                          "model": ocjena(nas, stvarno), "fpl": ocjena(fpl, stvarno)})
    return sorted(izlaz, key=lambda r: r["kolo"])


# =====================================================================
# 8. MOJA MOMČAD (postava, kapetan, transferi)
# =====================================================================

def najbolja_postava(igraci_xp):
    """
    igraci_xp: lista (id, pozicija, xp). Vrati (prvih 11, klupa) po FPL pravilima:
    1 GK, 3-5 DEF, 2-5 MID, 1-3 FWD.
    """
    po_poz = defaultdict(list)
    for x in igraci_xp:
        po_poz[x[1]].append(x)
    for p in po_poz.values():
        p.sort(key=lambda x: x[2], reverse=True)
    najmanje = {1: 1, 2: 3, 3: 2, 4: 1}
    najvise = {1: 1, 2: 5, 3: 5, 4: 3}
    prvih = []
    for poz, n in najmanje.items():
        prvih += po_poz[poz][:n]
    ostali = sorted((x for poz in (2, 3, 4) for x in po_poz[poz][najmanje[poz]:]),
                    key=lambda x: x[2], reverse=True)
    broj_poz = {poz: min(len(po_poz[poz]), najmanje[poz]) for poz in najmanje}
    for x in ostali:
        if len(prvih) == 11:
            break
        if broj_poz[x[1]] < najvise[x[1]]:
            prvih.append(x)
            broj_poz[x[1]] += 1
    u_postavi = {x[0] for x in prvih}
    klupa = [x for x in igraci_xp if x[0] not in u_postavi]
    # klupa: rezervni golman prvi, zatim ostali po xP
    klupa.sort(key=lambda x: (x[1] != 1, -x[2]))
    return prvih, klupa


def vrijednost_momcadi(ids, pozicija, xp, tezine):
    """Ponderirani zbroj bodova najbolje postave + kapetan kroz sljedeća kola."""
    ukupno = 0.0
    for k, w in enumerate(tezine):
        prvih, klupa = najbolja_postava([(i, pozicija[i], xp[i][k]) for i in ids])
        bodovi = sum(x[2] for x in prvih) + max(x[2] for x in prvih)  # kapetan ×2
        bodovi += 0.1 * sum(x[2] for x in klupa if x[1] != 1)        # mala vrijednost klupe
        ukupno += w * bodovi
    return ukupno


def procjena_besplatnih(povijest_mene, pocetno_kolo):
    """
    Gruba procjena besplatnih transfera za sljedeće kolo:
    +1 svako kolo (najviše 5), wildcard i free hit ne troše spremljene transfere.
    """
    cipovi = {c["event"]: c["name"] for c in povijest_mene.get("chips", [])}
    ft = 1
    for red in sorted(povijest_mene.get("current", []), key=lambda r: r["event"]):
        g = red["event"]
        if g <= pocetno_kolo:
            continue
        if cipovi.get(g) not in ("wildcard", "freehit"):
            ft = max(ft - red.get("event_transfers", 0), 0)
            ft = min(ft + 1, 5)
    return ft


def moja_momcad(osnovno, povijesti, rezultati, kola):
    tren = next((e for e in osnovno["events"] if e.get("is_current")), None)
    if not tren:
        return None
    ja = dohvati(f"entry/{MOJ_FPL_ID}/")
    povijest_mene = dohvati(f"entry/{MOJ_FPL_ID}/history/")
    transferi = dohvati(f"entry/{MOJ_FPL_ID}/transfers/")
    cipovi = {c["event"]: c["name"] for c in povijest_mene.get("chips", [])}

    # Ako je u zadnjem kolu bio free hit, prava momčad je ona iz kola prije
    kolo_tima = tren["id"]
    if cipovi.get(kolo_tima) == "freehit" and kolo_tima > 1:
        kolo_tima -= 1
    odabir = dohvati(f"entry/{MOJ_FPL_ID}/event/{tren['id']}/picks/")
    banka = odabir["entry_history"]["bank"] / 10
    if kolo_tima != tren["id"]:
        odabir = dohvati(f"entry/{MOJ_FPL_ID}/event/{kolo_tima}/picks/")
    moji = [p["element"] for p in odabir["picks"]]

    elementi = {e["id"]: e for e in osnovno["elements"]}
    timovi = {t["id"]: t["short_name"] for t in osnovno["teams"]}
    pozicija = {i: e["element_type"] for i, e in elementi.items()}
    K = len(kola)
    tezine = TEZINE_KOLA[:K]
    xp = defaultdict(lambda: [0.0] * K)
    for r in rezultati:
        xp[r["id"]] = r["kola"]

    # --- prodajne cijene: kupovna + pola porasta (zaokruženo dolje) ---
    kupovna = {}
    for t in sorted(transferi, key=lambda t: t.get("time") or ""):
        if cipovi.get(t["event"]) == "freehit":
            continue
        kupovna[t["element_in"]] = t["element_in_cost"]
    pocetak = ja.get("started_event") or 1
    for i in moji:
        if i not in kupovna:
            red = [r for r in povijesti.get(i, []) if r.get("round") == pocetak]
            kupovna[i] = red[0]["value"] if red and red[0].get("value") else elementi[i]["now_cost"]

    def prodajna(i):
        sada, kup = elementi[i]["now_cost"], kupovna.get(i, elementi[i]["now_cost"])
        return (kup + (sada - kup) // 2 if sada > kup else sada) / 10

    ft = BESPLATNI_TRANSFERI if BESPLATNI_TRANSFERI is not None else procjena_besplatnih(povijest_mene, pocetak)

    # --- postava i kapetan za sljedeće kolo ---
    prvih, klupa = najbolja_postava([(i, pozicija[i], xp[i][0]) for i in moji])
    redoslijed = sorted(prvih, key=lambda x: (x[1], -x[2]))
    kap = sorted(prvih, key=lambda x: x[2], reverse=True)

    def opis(i):
        e = elementi[i]
        return {"ime": e["web_name"], "tim": timovi[e["team"]], "poz": POZICIJE[e["element_type"]],
                "cijena": e["now_cost"] / 10, "prodajna": prodajna(i),
                "xp1": round(xp[i][0], 2), "xp5": round(sum(xp[i]), 2),
                "vijesti": e.get("news") or ""}

    # --- pretraga transfera ---
    pocetna = vrijednost_momcadi(moji, pozicija, xp, tezine)
    klub = defaultdict(int)
    for i in moji:
        klub[elementi[i]["team"]] += 1
    tezinski = {i: sum(w * v for w, v in zip(tezine, xp[i])) for i in xp}
    kandidati = {}
    for poz in POZICIJE:
        svi = [i for i in xp if pozicija.get(i) == poz and i not in moji
               and elementi[i].get("status") != "u"]
        kandidati[poz] = sorted(svi, key=lambda i: tezinski[i], reverse=True)[:40]

    def provjeri(van, unutra):
        novac = banka + sum(prodajna(i) for i in van) - sum(elementi[i]["now_cost"] / 10 for i in unutra)
        if novac < -1e-9:
            return None
        k = dict(klub)
        for i in van:
            k[elementi[i]["team"]] -= 1
        for i in unutra:
            k[elementi[i]["team"]] = k.get(elementi[i]["team"], 0) + 1
            if k[elementi[i]["team"]] > 3:
                return None
        nova = [i for i in moji if i not in van] + list(unutra)
        dobitak = vrijednost_momcadi(nova, pozicija, xp, tezine) - pocetna
        hit = max(0, len(van) - ft) * CIJENA_HITA
        return {"van": [elementi[i]["web_name"] for i in van],
                "unutra": [f"{elementi[i]['web_name']} ({timovi[elementi[i]['team']]})" for i in unutra],
                "dobitak": round(dobitak, 2), "hit": hit, "neto": round(dobitak - hit, 2),
                "novac": round(novac, 1)}

    jedan = []
    for o in moji:
        for u in kandidati[pozicija[o]]:
            r = provjeri([o], [u])
            if r:
                jedan.append(r)
    jedan.sort(key=lambda r: r["neto"], reverse=True)

    dva = []
    for a in range(len(moji)):
        for b in range(a + 1, len(moji)):
            o1, o2 = moji[a], moji[b]
            for u1 in kandidati[pozicija[o1]][:20]:
                for u2 in kandidati[pozicija[o2]][:20]:
                    if u1 == u2:
                        continue
                    r = provjeri([o1, o2], [u1, u2])
                    if r:
                        dva.append(r)
    dva.sort(key=lambda r: r["neto"], reverse=True)
    vidjeno, dva_jedinstveni = set(), []
    for r in dva:
        kljuc = (tuple(sorted(r["van"])), tuple(sorted(r["unutra"])))
        if kljuc not in vidjeno:
            vidjeno.add(kljuc)
            dva_jedinstveni.append(r)

    return {
        "ime_tima": ja.get("name", ""),
        "kolo": kola[0],
        "kolo_tima": kolo_tima,
        "banka": banka,
        "ft": ft,
        "ft_rucno": BESPLATNI_TRANSFERI is not None,
        "postava": [opis(x[0]) for x in redoslijed],
        "klupa": [opis(x[0]) for x in klupa],
        "kapetan": elementi[kap[0][0]]["web_name"],
        "vice": elementi[kap[1][0]]["web_name"],
        "xp_postave": round(sum(x[2] for x in prvih) + kap[0][2], 2),
        "jedan": jedan[:6],
        "dva": dva_jedinstveni[:6],
    }


# =====================================================================
# 9. SPREMANJE (CSV + HTML)
# =====================================================================

def spremi_csv(rezultati, kola, putanja):
    with open(putanja, "w", newline="", encoding="utf-8-sig") as f:
        p = csv.writer(f, delimiter=";")   # ';' da Excel s hrvatskim postavkama lijepo otvori
        razrada_kljucevi = ["nastup", "golovi", "asist", "cs", "primljeni", "obrane",
                            "defcon", "bonus", "kartoni"]
        p.writerow(["Igrač", "Tim", "Poz", "Cijena", "Vlasništvo %", "Šansa da igra"]
                   + [f"GW{k}" for k in kola] + ["Ukupno", f"FPL procjena GW{kola[0]}"]
                   + [f"GW{kola[0]} {k}" for k in razrada_kljucevi])
        for r in rezultati:
            p.writerow([r["ime"], r["tim"], r["poz"], r["cijena"], r["vlasnistvo"], r["p_igra"]]
                       + r["kola"] + [r["ukupno"], r["fpl_ep"]]
                       + [r["razrada"].get(k, 0) for k in razrada_kljucevi])


def spremi_html(rezultati, kola, jacina, bt, uzivo, moj, putanja):
    vrijeme = datetime.now(timezone.utc).strftime("%d.%m.%Y. %H:%M UTC")
    podaci = json.dumps({"igraci": rezultati, "kola": kola, "jacina": jacina,
                         "backtest": bt, "uzivo": uzivo, "moj": moj}, ensure_ascii=False)
    sablona = HTML_SABLONA.replace("__PODACI__", podaci.replace("</", "<\\/"))
    sablona = sablona.replace("__VRIJEME__", html.escape(vrijeme))
    with open(putanja, "w", encoding="utf-8") as f:
        f.write(sablona)


HTML_SABLONA = r"""<!DOCTYPE html>
<html lang="hr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FPL xP</title>
<style>
  :root { --bg:#f7f7f5; --card:#fff; --tx:#1c1c1c; --mut:#6b6b6b; --ln:#e4e4e0; --acc:#37003c; --hi:#00a86b; --lo:#e5484d; }
  @media (prefers-color-scheme: dark) { :root { --bg:#141414; --card:#1e1e1e; --tx:#eee; --mut:#999; --ln:#2e2e2e; --acc:#e0b3ff; --hi:#3ddc97; } }
  body { margin:0; font:14px/1.4 system-ui, sans-serif; background:var(--bg); color:var(--tx); }
  .w { max-width:1200px; margin:0 auto; padding:20px; }
  h1 { margin:0 0 4px; font-size:22px; } .mut { color:var(--mut); font-size:12px; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; margin:16px 0; align-items:center; }
  button, input, select { font:inherit; padding:6px 10px; border:1px solid var(--ln); border-radius:6px; background:var(--card); color:var(--tx); }
  button.on { background:var(--acc); color:var(--bg); border-color:var(--acc); }
  .card { background:var(--card); border:1px solid var(--ln); border-radius:10px; overflow:auto; }
  table { border-collapse:collapse; width:100%; }
  th, td { padding:6px 8px; border-bottom:1px solid var(--ln); text-align:right; white-space:nowrap; }
  th { position:sticky; top:0; background:var(--card); cursor:pointer; user-select:none; font-size:12px; }
  td.l, th.l { text-align:left; }
  td small { display:block; color:var(--mut); font-size:10px; }
  .uk { font-weight:700; color:var(--hi); }
  .ozl { color:var(--lo); font-size:11px; }
  .grid { display:grid; grid-template-columns:2fr 1fr; gap:16px; margin-bottom:16px; }
  @media (max-width:800px) { .grid { grid-template-columns:1fr; } }
  .box { padding:12px 14px; } .box h2 { font-size:14px; margin:0 0 8px; }
  .kap { display:flex; justify-content:space-between; padding:3px 0; border-bottom:1px dashed var(--ln); }
  .bt table th { cursor:default; position:static; }
  .naj { color:var(--hi); font-weight:700; }
  details summary { cursor:pointer; color:var(--mut); font-size:12px; margin-top:8px; }
  .obj { font-size:12px; color:var(--mut); margin:8px 0 0; }
  .moj { margin-top:16px; padding:14px 16px; }
  .moj h2 { font-size:16px; margin:0 0 4px; }
  .moj h3 { font-size:13px; margin:14px 0 6px; }
  .info { display:flex; flex-wrap:wrap; gap:16px; margin:8px 0; font-size:13px; }
  .info b { color:var(--hi); }
  .dvoj { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  @media (max-width:800px) { .dvoj { grid-template-columns:1fr; } }
  .moj table th { position:static; cursor:default; }
  .pl { color:var(--hi); font-weight:700; } .mi { color:var(--lo); }
  .oz { display:inline-block; font-size:10px; padding:1px 5px; border-radius:4px; background:var(--acc); color:var(--bg); margin-left:4px; }
</style></head><body><div class="w">
<h1>FPL očekivani bodovi</h1>
<div class="mut">Ažurirano: __VRIJEME__ · model: minute × xG/xA × jačina protivnika + CS + obrambeni doprinosi</div>

<div id="moj"></div>

<div class="grid" style="margin-top:16px">
  <div class="card box"><h2 id="kapNaslov">Kandidati za kapetana</h2><div id="kap"></div></div>
  <div class="card box"><h2>Jačina timova (napad / obrana, 1.00 = prosjek)</h2><div id="jac" style="max-height:220px;overflow:auto"></div></div>
</div>

<div class="bar">
  <span id="poz"></span>
  <input id="trazi" placeholder="Traži igrača ili tim...">
  <label class="mut">Max cijena <input id="cij" type="number" step="0.5" style="width:70px"></label>
  <label class="mut"><input id="dost" type="checkbox"> samo dostupni</label>
</div>
<div class="card"><table><thead><tr id="zag"></tr></thead><tbody id="tij"></tbody></table></div>
<p class="mut">Brojke su procjene, ne jamstvo. (d) = doma, (g) = u gostima. "FPL" = službena FPL procjena za sljedeće kolo.</p>

<div class="card box bt" style="margin-top:20px">
  <h2>Kako je model prošao (backtest)</h2>
  <div id="bt"></div>
  <p class="obj"><b>Top 20</b>: koliko su stvarno prosječno osvojili 20 igrača koje je metoda stavila na vrh (više = bolje, ovo je najvažnije za odluke).
  <b>Poredak</b>: koliko se poredak igrača poklapa sa stvarnim (1 = savršeno, 0 = nasumično).
  <b>Greška</b>: prosječni promašaj u bodovima po igraču (manje = bolje).
  Backtest za svako kolo koristi samo podatke prije tog kola, ali ne zna tadašnje ozljede, pa sve metode jednako griješe kod igrača koji nisu igrali.</p>
</div>

<div class="card box bt" style="margin-top:16px">
  <h2>Uživo: model naspram službene FPL procjene</h2>
  <div id="uz"></div>
</div>
</div>
<script>
const D = __PODACI__;
let poz = "SVI", sortK = "ukupno", sortSm = -1;
const $ = id => document.getElementById(id);

$("poz").innerHTML = ["SVI","GK","DEF","MID","FWD"].map(p => `<button data-p="${p}">${p}</button>`).join(" ");
$("poz").onclick = e => { if (e.target.dataset.p) { poz = e.target.dataset.p; crtaj(); } };
["trazi","cij","dost"].forEach(id => $(id).oninput = crtaj);

const stupci = [["ime","Igrač","l"],["tim","Tim","l"],["poz","Poz","l"],["cijena","£"],["vlasnistvo","Vl. %"],["p_igra","Igra?"],["fpl_ep","FPL"]]
  .concat(D.kola.map((k,i) => ["k"+i, "GW"+k]))
  .concat([["ukupno","Ukupno"]]);
$("zag").innerHTML = stupci.map(([k,n,c]) => `<th class="${c||""}" data-k="${k}">${n}</th>`).join("");
$("zag").onclick = e => { const k = e.target.dataset.k; if (!k) return;
  sortSm = (sortK === k) ? -sortSm : (["ime","tim","poz"].includes(k) ? 1 : -1); sortK = k; crtaj(); };

const vr = (r,k) => k[0]==="k" && !isNaN(k.slice(1)) ? r.kola[+k.slice(1)] : r[k];
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

function crtaj() {
  document.querySelectorAll("#poz button").forEach(b => b.classList.toggle("on", b.dataset.p === poz));
  const q = $("trazi").value.toLowerCase(), mx = parseFloat($("cij").value);
  let r = D.igraci.filter(x => (poz==="SVI" || x.poz===poz)
    && (!q || x.ime.toLowerCase().includes(q) || x.tim.toLowerCase().includes(q))
    && (isNaN(mx) || x.cijena <= mx) && (!$("dost").checked || x.p_igra >= 0.5));
  r.sort((a,b) => { const A=vr(a,sortK), B=vr(b,sortK); return (A>B?1:A<B?-1:0)*sortSm; });
  $("tij").innerHTML = r.slice(0,300).map(x => `<tr>
    <td class="l">${esc(x.ime)}${x.vijesti?`<small class="ozl">${esc(x.vijesti)}</small>`:""}</td>
    <td class="l">${x.tim}</td><td class="l">${x.poz}</td><td>${x.cijena.toFixed(1)}</td>
    <td>${x.vlasnistvo.toFixed(1)}</td><td>${Math.round(x.p_igra*100)}%</td><td class="mut">${x.fpl_ep.toFixed(1)}</td>
    ${x.kola.map((v,i)=>`<td>${v.toFixed(2)}<small>${esc(x.protivnici[i])}</small></td>`).join("")}
    <td class="uk">${x.ukupno.toFixed(2)}</td></tr>`).join("");
}

$("kapNaslov").textContent = "Kandidati za kapetana · GW" + D.kola[0];
$("kap").innerHTML = [...D.igraci].sort((a,b)=>b.kola[0]-a.kola[0]).slice(0,8)
  .map(x => `<div class="kap"><span>${esc(x.ime)} <span class="mut">${x.tim} · ${esc(x.protivnici[0])}</span></span><b>${x.kola[0].toFixed(2)}</b></div>`).join("");
$("jac").innerHTML = D.jacina.map(t => `<div class="kap"><span>${t.tim}</span><span>${t.napad.toFixed(2)} / ${t.obrana.toFixed(2)}</span></div>`).join("");

// ---------- moja momčad ----------
(function () {
  const M = D.moj; if (!M) return;
  if (M.greska) { $("moj").innerHTML = `<div class="card moj"><h2>Moja momčad</h2><p class="ozl">Ne mogu dohvatiti tvoju momčad: ${esc(M.greska)}</p></div>`; return; }
  const red = (x, oznaka) => `<tr><td class="l">${esc(x.ime)}${oznaka||""}${x.vijesti?`<small class="ozl">${esc(x.vijesti)}</small>`:""}</td>
    <td class="l">${x.tim}</td><td class="l">${x.poz}</td><td>${x.prodajna.toFixed(1)}</td><td>${x.xp1.toFixed(2)}</td><td>${x.xp5.toFixed(2)}</td></tr>`;
  const zag = `<tr><th class="l">Igrač</th><th class="l">Tim</th><th class="l">Poz</th><th>Prodajna £</th><th>GW${M.kolo}</th><th>5 kola</th></tr>`;
  const ozn = x => x.ime===M.kapetan ? '<span class="oz">C</span>' : x.ime===M.vice ? '<span class="oz">V</span>' : "";
  const trans = (lista) => lista.length ? `<table><tr><th class="l">Van</th><th class="l">Unutra</th><th>Dobitak</th><th>Hit</th><th>Neto</th><th>Ostaje £</th></tr>` +
    lista.map(t => `<tr><td class="l">${t.van.map(esc).join("<br>")}</td><td class="l">${t.unutra.map(esc).join("<br>")}</td>
      <td>${t.dobitak.toFixed(2)}</td><td class="${t.hit?'mi':''}">${t.hit?'-'+t.hit:'0'}</td>
      <td class="${t.neto>0?'pl':'mi'}">${t.neto>0?'+':''}${t.neto.toFixed(2)}</td><td>${t.novac.toFixed(1)}</td></tr>`).join("") + `</table>`
    : `<p class="mut">Nema mogućih transfera u budžetu.</p>`;
  $("moj").innerHTML = `<div class="card moj">
    <h2>Moja momčad${M.ime_tima ? " · " + esc(M.ime_tima) : ""}</h2>
    <div class="info"><span>Kapetan: <b>${esc(M.kapetan)}</b></span><span>Vice: <b>${esc(M.vice)}</b></span>
      <span>Očekivano GW${M.kolo} (s kapetanom): <b>${M.xp_postave.toFixed(1)}</b></span>
      <span>Banka: <b>£${M.banka.toFixed(1)}</b></span>
      <span>Besplatni transferi: <b>${M.ft}</b>${M.ft_rucno ? "" : ' <span class="mut">(procjena)</span>'}</span></div>
    <div class="dvoj">
      <div><h3>Najbolja postava za GW${M.kolo}</h3><table>${zag}${M.postava.map(x=>red(x, ozn(x))).join("")}</table>
        <h3>Klupa (ovim redom)</h3><table>${zag}${M.klupa.map(x=>red(x)).join("")}</table></div>
      <div><h3>Najbolji 1 transfer</h3>${trans(M.jedan)}<h3>Najbolja 2 transfera</h3>${trans(M.dva)}
        <p class="obj"><b>Dobitak</b> = koliko više bodova očekuješ kroz sljedećih 5 kola (bliža kola vrijede više), uz najbolju postavu i kapetana svako kolo.
        <b>Neto</b> = dobitak minus hit. Ako je najbolji neto manji od otprilike 1,5, često se više isplati sačuvati transfer za sljedeće kolo.
        Momčad je ona iz GW${M.kolo_tima}; transfere koje si već napravio za sljedeće kolo program ne vidi dok ne prođe deadline.</p></div>
    </div></div>`;
})();

// ---------- backtest ----------
function tablicaOcjena(redovi, metode, imena) {
  const pros = (m,k) => redovi.reduce((s,r)=>s+r[m][k],0)/redovi.length;
  const mjere = [["top20","Top 20 (bodova)",1,2],["korelacija","Poredak",1,2],["greska","Greška",-1,2]];
  let h = `<table><tr><th class="l">Metoda</th>${mjere.map(m=>`<th>${m[1]}</th>`).join("")}</tr>`;
  const naj = {}; mjere.forEach(([k,,smjer]) => { naj[k] = metode.reduce((b,m)=> (pros(m,k)*smjer > pros(b,k)*smjer ? m : b)); });
  metode.forEach((m,i) => { h += `<tr><td class="l">${imena[i]}</td>${mjere.map(([k,,,d]) =>
     `<td class="${naj[k]===m?'naj':''}">${pros(m,k).toFixed(d)}</td>`).join("")}</tr>`; });
  h += `</table><details><summary>Po kolima</summary><table><tr><th class="l">Kolo</th>${metode.map((m,i)=>`<th>${imena[i]} top20</th>`).join("")}<th>Igrača</th></tr>`
     + redovi.map(r => `<tr><td class="l">GW${r.kolo}</td>${metode.map(m=>`<td>${r[m].top20.toFixed(2)}</td>`).join("")}<td>${r.igraca}</td></tr>`).join("")
     + `</table></details>`;
  return h;
}
$("bt").innerHTML = D.backtest.length
  ? `<p class="mut">Prosjek kroz ${D.backtest.length} kola (GW${D.backtest[0].kolo}–GW${D.backtest[D.backtest.length-1].kolo}). Najbolje u svakom stupcu je zeleno.</p>`
    + tablicaOcjena(D.backtest, ["model","prosjek","forma"], ["Naš model","Prosjek bodova u sezoni","Forma (zadnje 4)"])
  : `<p class="mut">Još nema dovoljno odigranih kola.</p>`;
$("uz").innerHTML = D.uzivo.length
  ? tablicaOcjena(D.uzivo, ["model","fpl"], ["Naš model","Službena FPL procjena"])
  : `<p class="mut">Program od sada pred svaki deadline sprema svoje predviđanje i FPL-ovo. Usporedba se pojavi kad se prvo takvo kolo odigra (GW${D.kola[0]}).</p>`;
crtaj();
</script></body></html>
"""


# =====================================================================

def main():
    osnovno, utakmice, povijesti, prosle = ucitaj_sve()
    rezultati, kola, jacina = izracunaj(osnovno, utakmice, povijesti, prosle)

    os.makedirs(IZLAZNA_MAPA, exist_ok=True)
    spremi_predvidjanje(rezultati, kola)
    print("Radim backtest...")
    bt = backtest(osnovno, utakmice, povijesti, prosle)
    uzivo = usporedba_uzivo(osnovno, povijesti)

    moj = None
    if MOJ_FPL_ID:
        print("Računam tvoju momčad i transfere...")
        try:
            moj = moja_momcad(osnovno, povijesti, rezultati, kola)
        except Exception as greska:   # da greška kod momčadi ne sruši cijelu stranicu
            print(f"  Ne mogu izračunati momčad: {greska}")
            moj = {"greska": str(greska)}

    spremi_csv(rezultati, kola, os.path.join(IZLAZNA_MAPA, "xp.csv"))
    spremi_html(rezultati, kola, jacina, bt, uzivo, moj, os.path.join(IZLAZNA_MAPA, "index.html"))

    print(f"\nTop 15 za GW{kola[0]}-{kola[-1]}:")
    for r in rezultati[:15]:
        print(f"  {r['ime']:<18}{r['tim']:<5}{r['poz']:<4}{r['cijena']:>5.1f}  "
              + "  ".join(f"{v:5.2f}" for v in r["kola"]) + f"   = {r['ukupno']:.2f}")
    if bt:
        def pr(m, k): return sum(b[m][k] for b in bt) / len(bt)
        print("\nBacktest (prosjek top 20 stvarnih bodova / korelacija poretka):")
        for m, ime in [("model", "Naš model"), ("prosjek", "Prosjek sezone"), ("forma", "Forma")]:
            print(f"  {ime:<16} {pr(m, 'top20'):5.2f}   {pr(m, 'korelacija'):.3f}")
    print(f"\nGotovo! Otvori {IZLAZNA_MAPA}/index.html")


if __name__ == "__main__":
    main()
