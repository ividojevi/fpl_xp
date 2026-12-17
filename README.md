# FPL kalkulator očekivanih bodova

Program koji svaki dan sam izračuna očekivane bodove (xP) za sve FPL igrače u sljedećih 5 kola i objavi ih kao web stranicu.

## Postavljanje (jednom, ~10 minuta, bez programiranja)

1. **Napravi GitHub račun** na github.com (besplatno).
2. **Novi repozitorij:** gore desno `+` → *New repository* → ime npr. `fpl-xp` → označi **Public** → *Create repository*.
3. **Učitaj glavnu datoteku:** na stranici repozitorija klikni *uploading an existing file* (ili *Add file → Upload files*), povuci `fpl_xp.py` i `README.md` → *Commit changes*.
4. **Dodaj automatizaciju:** *Add file → Create new file*. U polje za ime upiši točno
   `.github/workflows/fpl.yml`
   (kosim crtama GitHub sam napravi mape). Zalijepi sadržaj datoteke `fpl.yml` → *Commit changes*.
5. **Prvo pokretanje:** kartica *Actions* → lijevo *FPL xP* → *Run workflow* → *Run workflow*. Pričekaj 2–3 minute dok ne pozeleni.
6. **Uključi web stranicu:** *Settings* → *Pages* → *Source: Deploy from a branch* → Branch: `main`, mapa: `/docs` → *Save*.
   Nakon minutu-dvije tablica je na adresi `https://TVOJE-IME.github.io/fpl-xp/`

Od tada se sve ažurira samo, dvaput dnevno. Na istoj adresi je i `xp.csv` za Excel.

## Pokretanje na svom računalu (nije obavezno)

Instaliraj Python s python.org (na Windowsu označi *Add Python to PATH*), pa u mapi s datotekom:

```
python fpl_xp.py
```

Rezultat se pojavi u mapi `docs` (otvori `index.html` u pregledniku).

## Kako model računa

Za svakog igrača i svaku utakmicu:

| Dio | Kako se procjenjuje |
|---|---|
| Minute | Zadnjih nekoliko utakmica (novije vrijede više) + status ozljede |
| Golovi, asistencije | Igračev xG/xA po 90 min × koliko je protivnička obrana slaba |
| Čisti gol | Poisson: vjerojatnost da protivnik ne zabije |
| Primljeni golovi | −1 na svaka 2 primljena (GK/DEF) |
| Obrane | 1 bod na 3 obrane (GK), više protiv jakih napada |
| Obrambeni doprinosi | Vjerojatnost da dosegne 10 (DEF) / 12 (MID, FWD) akcija → 2 boda |
| Bonus, kartoni | Igračev prosjek |

Jačina timova računa se iz xG-a (70 %) i stvarnih golova (30 %), s korekcijom za težinu dosadašnjeg rasporeda i prednost domaćeg terena.

## Što mijenjati

Sve postavke su na vrhu `fpl_xp.py` u dijelu **POSTAVKE**: broj kola unaprijed, koliko brzo se "zaboravljaju" stare utakmice i bodovna pravila. Ako FPL promijeni pravila bodovanja, promijeni samo tamo.

## Poznata ograničenja (v1)

- Novi igrači bez ijedne odigrane minute nemaju procjenu.
- Za ozlijeđene se pretpostavlja postupni povratak, što je gruba procjena.
- Penali, autogolovi i promašeni penali nisu u modelu.
- Ako GitHub ne uspije dohvatiti FPL podatke (crveni ✗ u *Actions*), pokreni ponovno ili lokalno na računalu.

Ideje za v2: optimizator transfera za tvoju momčad, usporedba predviđanja sa stvarnim bodovima (backtest).
