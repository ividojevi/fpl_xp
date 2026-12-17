#!/usr/bin/env python3
"""
FPL kalkulator očekivanih bodova (xP)
=====================================

Što radi:
  1. Povuče podatke sa službenog FPL API-ja (igrači, raspored, povijest).
  2. Izračuna jačinu napada i obrane svakog tima iz xG-a.
  3. Za svakog igrača procijeni koliko će igrati i koliko bodova očekuje
     u sljedećih nekoliko kola.
  4. Spremi rezultat u  docs/index.html  (web tablica) i  docs/xp.csv  (za Excel).

Pokretanje:  python fpl_xp.py
Ne treba instalirati nikakve dodatne pakete, samo Python 3.9+.

Sve brojke koje bi možda htio mijenjati nalaze se odmah ispod, u POSTAVKAMA.
"""

import csv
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
PRIOR_MINUTE = 180       # "lažne" minute prosječnog igrača te pozicije koje dodajemo
                         # da igrač s 1 sretnom utakmicom ne ispadne Haaland
UDIO_XG_ZA_TIMOVE = 0.7  # jačina tima: 70 % xG, 30 % stvarni golovi

IZLAZNA_MAPA = "docs"    # GitHub Pages objavljuje baš ovu mapu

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

    def povijest(e):
        return e["id"], dohvati(f"element-summary/{e['id']}/").get("history", [])

    with ThreadPoolExecutor(max_workers=8) as bazen:
        povijesti = dict(bazen.map(povijest, s_minutama))

    return osnovno, utakmice, povijesti


# =====================================================================
# 2. MALA MATEMATIKA (Poissonova razdioba)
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


# =====================================================================
# 3. JAČINA TIMOVA
# =====================================================================

def jacina_timova(utakmice, povijesti, id_timova):
    """
    Vraća:
      napad[tim], obrana[tim]  -> 1.0 je prosjek lige; napad 1.3 = 30 % jači napad,
                                  obrana 1.3 = prima 30 % više od prosjeka
      mu_doma, mu_gosti        -> prosječni golovi domaćina / gosta u ligi
    """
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

    sada = datetime.now(timezone.utc)
    odigrane = []  # (tezina, domacin, gost, golovi_domacina, golovi_gosta)
    for u in utakmice:
        if not u.get("finished") or u.get("team_h_score") is None:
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
    """Prosjek svake statistike po 90 minuta za svaku poziciju (služi kao 'prior')."""
    zbroj = defaultdict(lambda: defaultdict(float))
    minute = defaultdict(float)
    for pid, redovi in povijesti.items():
        poz = pozicija_igraca.get(pid)
        for r in redovi:
            m = broj(r, "minutes")
            minute[poz] += m
            for kratko, dugo in STATS.items():
                zbroj[poz][kratko] += broj(r, dugo)
    return {
        poz: {k: (zbroj[poz][k] / minute[poz] * 90 if minute[poz] else 0) for k in STATS}
        for poz in POZICIJE
    }


def statistika_igraca(redovi, prior90):
    redovi = sorted(redovi, key=lambda r: (r.get("kickoff_time") or "", r.get("round") or 0))
    n = len(redovi)
    if n == 0:
        return None

    # --- minute (kratko pamćenje, uloga se brzo mijenja) ---
    w = [0.5 ** ((n - 1 - i) / POLUZIVOT_MINUTE) for i in range(n)]
    sw = sum(w)
    mins = [broj(r, "minutes") for r in redovi]
    p_igra = sum(wi for wi, m in zip(w, mins) if m > 0) / sw
    p60 = sum(wi for wi, m in zip(w, mins) if m >= 60) / sw
    w_igrao = sum(wi for wi, m in zip(w, mins) if m > 0)
    min_kad_igra = (sum(wi * m for wi, m in zip(w, mins) if m > 0) / w_igrao) if w_igrao else 0

    # --- učinak po 90 minuta (dulje pamćenje + prior) ---
    # Novije utakmice vrijede više, ali koliko vjerujemo igraču (naspram prosjeka
    # pozicije) ovisi o STVARNO odigranim minutama, da zvijezde ne budu podcijenjene.
    w2 = [0.5 ** ((n - 1 - i) / POLUZIVOT_STATISTIKE) for i in range(n)]
    ukupno_min = sum(wi * m for wi, m in zip(w2, mins))
    stvarne_min = sum(mins)
    po90 = {}
    for kratko, dugo in STATS.items():
        ukupno = sum(wi * broj(r, dugo) for wi, r in zip(w2, redovi))
        igracev = ukupno / ukupno_min * 90 if ukupno_min else prior90[kratko]
        po90[kratko] = ((igracev * stvarne_min + prior90[kratko] * PRIOR_MINUTE)
                        / (stvarne_min + PRIOR_MINUTE))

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
# 6. GLAVNI IZRAČUN
# =====================================================================

def izracunaj(osnovno, utakmice, povijesti):
    timovi = {t["id"]: t for t in osnovno["teams"]}
    igraci = [e for e in osnovno["elements"] if e["element_type"] in POZICIJE]
    pozicija = {e["id"]: e["element_type"] for e in igraci}

    sljedece = next((e for e in osnovno["events"] if e.get("is_next")), None)
    if not sljedece:
        sys.exit("Nema sljedećeg kola (sezona je gotova?).")
    prvo_kolo = sljedece["id"]
    zadnje_kolo = max(e["id"] for e in osnovno["events"])
    kola = [k for k in range(prvo_kolo, prvo_kolo + BROJ_KOLA) if k <= zadnje_kolo]

    napad, obrana, mu_doma, mu_gosti = jacina_timova(utakmice, povijesti, list(timovi))
    mu_prosjek = (mu_doma + mu_gosti) / 2
    prior = prosjek_pozicija(povijesti, pozicija)

    # Raspored: za svaki tim i kolo popis (protivnik, doma?)
    raspored = defaultdict(list)
    for u in utakmice:
        if u.get("event") in kola:
            raspored[(u["team_h"], u["event"])].append((u["team_a"], True))
            raspored[(u["team_a"], u["event"])].append((u["team_h"], False))

    rezultati = []
    for e in igraci:
        s = statistika_igraca(povijesti.get(e["id"], []), prior[e["element_type"]])
        if not s:
            continue  # igrač još nije odigrao nijednu minutu
        poz, tim = e["element_type"], e["team"]
        po_kolu, protivnici, razrada = [], [], defaultdict(float)
        for i, kolo in enumerate(kola):
            dost = dostupnost(e, i)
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

        rezultati.append({
            "id": e["id"],
            "ime": e["web_name"],
            "tim": timovi[tim]["short_name"],
            "poz": POZICIJE[poz],
            "cijena": e["now_cost"] / 10,
            "vlasnistvo": float(e.get("selected_by_percent") or 0),
            "p_igra": round(s["p_igra"] * dostupnost(e, 0), 2),
            "vijesti": e.get("news") or "",
            "kola": po_kolu,
            "protivnici": protivnici,
            "ukupno": round(sum(po_kolu), 2),
            "razrada": {k: round(v, 2) for k, v in razrada.items()},
        })

    rezultati.sort(key=lambda r: r["ukupno"], reverse=True)
    jacina = sorted(
        [{"tim": timovi[t]["short_name"], "napad": round(napad[t], 2), "obrana": round(obrana[t], 2)}
         for t in timovi],
        key=lambda r: r["napad"] / r["obrana"], reverse=True)
    return rezultati, kola, jacina


# =====================================================================
# 7. SPREMANJE (CSV + HTML)
# =====================================================================

def spremi_csv(rezultati, kola, putanja):
    with open(putanja, "w", newline="", encoding="utf-8-sig") as f:
        p = csv.writer(f, delimiter=";")   # ';' da Excel s hrvatskim postavkama lijepo otvori
        razrada_kljucevi = ["nastup", "golovi", "asist", "cs", "primljeni", "obrane",
                            "defcon", "bonus", "kartoni"]
        p.writerow(["Igrač", "Tim", "Poz", "Cijena", "Vlasništvo %", "Šansa da igra"]
                   + [f"GW{k}" for k in kola] + ["Ukupno"]
                   + [f"GW{kola[0]} {k}" for k in razrada_kljucevi])
        for r in rezultati:
            p.writerow([r["ime"], r["tim"], r["poz"], r["cijena"], r["vlasnistvo"], r["p_igra"]]
                       + r["kola"] + [r["ukupno"]]
                       + [r["razrada"].get(k, 0) for k in razrada_kljucevi])


def spremi_html(rezultati, kola, jacina, putanja):
    vrijeme = datetime.now(timezone.utc).strftime("%d.%m.%Y. %H:%M UTC")
    podaci = json.dumps({"igraci": rezultati, "kola": kola, "jacina": jacina}, ensure_ascii=False)
    sablona = HTML_SABLONA.replace("__PODACI__", podaci.replace("</", "<\\/"))
    sablona = sablona.replace("__VRIJEME__", html.escape(vrijeme))
    with open(putanja, "w", encoding="utf-8") as f:
        f.write(sablona)


HTML_SABLONA = r"""<!DOCTYPE html>
<html lang="hr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FPL xP</title>
<style>
  :root { --bg:#f7f7f5; --card:#fff; --tx:#1c1c1c; --mut:#6b6b6b; --ln:#e4e4e0; --acc:#37003c; --hi:#00a86b; }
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
  .ozl { color:#e5484d; font-size:11px; }
  .grid { display:grid; grid-template-columns:2fr 1fr; gap:16px; margin-bottom:16px; }
  @media (max-width:800px) { .grid { grid-template-columns:1fr; } }
  .box { padding:12px 14px; } .box h2 { font-size:14px; margin:0 0 8px; }
  .kap { display:flex; justify-content:space-between; padding:3px 0; border-bottom:1px dashed var(--ln); }
</style></head><body><div class="w">
<h1>FPL očekivani bodovi</h1>
<div class="mut">Ažurirano: __VRIJEME__ · model: minute × xG/xA × jačina protivnika + CS + obrambeni doprinosi</div>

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
<p class="mut">Brojke su procjene, ne jamstvo. (d) = doma, (g) = u gostima.</p>
</div>
<script>
const D = __PODACI__;
let poz = "SVI", sortK = "ukupno", sortSm = -1;
const $ = id => document.getElementById(id);

$("poz").innerHTML = ["SVI","GK","DEF","MID","FWD"].map(p => `<button data-p="${p}">${p}</button>`).join(" ");
$("poz").onclick = e => { if (e.target.dataset.p) { poz = e.target.dataset.p; crtaj(); } };
["trazi","cij","dost"].forEach(id => $(id).oninput = crtaj);

const stupci = [["ime","Igrač","l"],["tim","Tim","l"],["poz","Poz","l"],["cijena","£"],["vlasnistvo","Vl. %"],["p_igra","Igra?"]]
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
    <td>${x.vlasnistvo.toFixed(1)}</td><td>${Math.round(x.p_igra*100)}%</td>
    ${x.kola.map((v,i)=>`<td>${v.toFixed(2)}<small>${esc(x.protivnici[i])}</small></td>`).join("")}
    <td class="uk">${x.ukupno.toFixed(2)}</td></tr>`).join("");
}

$("kapNaslov").textContent = "Kandidati za kapetana · GW" + D.kola[0];
$("kap").innerHTML = [...D.igraci].sort((a,b)=>b.kola[0]-a.kola[0]).slice(0,8)
  .map(x => `<div class="kap"><span>${esc(x.ime)} <span class="mut">${x.tim} · ${esc(x.protivnici[0])}</span></span><b>${x.kola[0].toFixed(2)}</b></div>`).join("");
$("jac").innerHTML = D.jacina.map(t => `<div class="kap"><span>${t.tim}</span><span>${t.napad.toFixed(2)} / ${t.obrana.toFixed(2)}</span></div>`).join("");
crtaj();
</script></body></html>
"""


# =====================================================================

def main():
    osnovno, utakmice, povijesti = ucitaj_sve()
    rezultati, kola, jacina = izracunaj(osnovno, utakmice, povijesti)

    os.makedirs(IZLAZNA_MAPA, exist_ok=True)
    spremi_csv(rezultati, kola, os.path.join(IZLAZNA_MAPA, "xp.csv"))
    spremi_html(rezultati, kola, jacina, os.path.join(IZLAZNA_MAPA, "index.html"))

    print(f"\nTop 15 za GW{kola[0]}-{kola[-1]}:")
    for r in rezultati[:15]:
        print(f"  {r['ime']:<18}{r['tim']:<5}{r['poz']:<4}{r['cijena']:>5.1f}  "
              + "  ".join(f"{v:5.2f}" for v in r["kola"]) + f"   = {r['ukupno']:.2f}")
    print(f"\nGotovo! Otvori {IZLAZNA_MAPA}/index.html")


if __name__ == "__main__":
    main()
