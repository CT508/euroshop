# Euroshop – prototype

Prissammenligning af originale printere, blækpatroner og papir på tværs af EU.
Leverandørtilbud matches **kun** ved 100 % match på EAN eller brand + fuldt producentnummer
mod et manuelt vedligeholdt masterkatalog.

Prototypen kræver kun Python 3.11+ (ingen eksterne pakker). Data ligger i SQLite. Skemaet og
modulerne flyttes senere til Django + PostgreSQL.

## Status

- [x] Masterkatalog: database, ensretning af EAN/producentnumre, CSV-import med prøvekørsel og fejlrapport
- [x] Admin-upload (login), CSV-skabelon, produktliste og produktside
- [ ] Feed-import (Google Merchant XML/CSV, læst løbende for store feeds)
- [ ] Prismotor (pris ekskl. moms → moms og valuta for kundens land, leveringslande)
- [ ] Leverandører, Stripe-abonnement, leverandørportal

## Kom i gang

```bash
python3 -m euroshop import-master sample_data/master_catalog.csv --dry-run   # tjek filen
python3 -m euroshop import-master sample_data/master_catalog.csv             # gem
EUROSHOP_ADMIN_PASSWORD=vælg-et-kodeord python3 -m euroshop serve            # http://127.0.0.1:8000
python3 -m unittest discover -s tests -t .                                   # tests
```

Admin-login: brugernavn `admin`, kodeord fra `EUROSHOP_ADMIN_PASSWORD`.
Databasefilen styres med `EUROSHOP_DB` (standard: `./euroshop.db`).

## CSV-format for masterkataloget

| Kolonne | Påkrævet | Eksempel | Note |
|---|---|---|---|
| `brand` | ja | `Epson` | |
| `mpns` | ja | `C13T44J340\|C13T44J34N` | fulde producentnumre, maks 5 |
| `eans` | nej | `8715946727745` | maks 3, kontrolciffer tjekkes |
| `title` | ja | `Epson T44J3 Vivid Magenta 700 ml` | |
| `category` | nej | `Blæk` | |
| `unit_type` | nej | `ml` / `sheets` / `m2` / `none` | bruges til enhedspris |
| `unit_quantity` | hvis enhed | `700` | |
| `description` | nej | SEO-tekst | |
| `image_urls` | nej | `https://…jpg\|https://…jpg` | |

- Separator `;`, `,` eller tabulator findes automatisk. UTF-8 og Windows-1252 (Excel) understøttes.
- Danske kolonnenavne virker også (`mærke`, `varenummer`, `titel`, `enhed`, `mængde` …).
- **Opdatering:** Findes et af rækkens producentnumre eller EAN allerede, opdateres det
  masterprodukt, og CSV-rækken er facit (EAN, numre og billeder erstattes).
- **Afvisning:** ugyldig EAN, manglende felter, mere end 3 EAN, dubletter i filen, eller
  identifikatorer der peger på to forskellige masterprodukter. Øvrige rækker importeres.
- Kun format ensrettes (store/små bogstaver, mellemrum, bindestreger, foranstillede nuller).
  `C13T44J340` og `C13T44J34N` er forskellige numre, så begge skal stå i masteren.

## Testdata

EAN med præfiks `200` i `sample_data/` er fiktive (GS1-præfiks til internt brug) og må ikke
bruges i produktion. Producentnumre er kun eksempler og er ikke verificeret mod Epson.
