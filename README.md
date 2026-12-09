# Euroshop – prototype

Prissammenligning af originale printere, blækpatroner og papir på tværs af EU.
Leverandørtilbud matches **kun** ved 100 % match på EAN eller fuldt producentnummer mod et manuelt
vedligeholdt masterkatalog. Brand bruges aldrig til match.

Prototypen kræver kun Python 3.11+ (ingen eksterne pakker). Data ligger i SQLite. Skemaet og
modulerne flyttes senere til Django + PostgreSQL.

## Status

- [x] Masterkatalog: database, ensretning af EAN/producentnumre, CSV-import med prøvekørsel og fejlrapport
- [x] Admin-upload (login), CSV-skabelon, produktliste og produktside
- [x] Feed-import: Google Merchant RSS/Atom/CSV/TSV, læses løbende (503 MB feed: 4 sek., 28 MB RAM)
- [x] 100 % match på EAN eller fuldt producentnummer (aldrig brand), kun nye varer
- [x] Sikring: >30 % fald i match eller ødelagt feed → intet ændres, gamle priser bevares
- [x] Prismotor: pris ekskl. moms → moms og valuta for kundens land; OSS / ikke-OSS; landespecifikke feeds
- [x] Produktside med landevalg, leverandører sorteret efter pris, lagerstatus, enhedspris
- [x] Admin: leverandører, leveringslande, feeds (upload eller URL), kørselsrapporter
- [ ] Daglig hentning af ECB-valutakurser
- [ ] Stripe-abonnement og leverandørportal
- [ ] Flytning til Django + PostgreSQL på server

## Kom i gang

```bash
python3 -m euroshop import-master sample_data/master_catalog.csv --dry-run   # tjek filen
python3 -m euroshop import-master sample_data/master_catalog.csv             # gem
EUROSHOP_ADMIN_PASSWORD=vælg-et-kodeord python3 -m euroshop serve            # http://127.0.0.1:8000
python3 -m unittest discover -s tests -t .                                   # tests
```

### Leverandører og feeds

```bash
python3 -m euroshop add-shop "Grafisk Handel" --country DK --delivery "DK,SE,DE"   # --no-oss hvis egen moms
python3 -m euroshop add-feed 1 --country DK --url "https://…/feed.xml"
python3 -m euroshop import-feed 1 --fetch            # eller --file feed.xml
python3 -m euroshop fetch-all                        # alle feeds – køres af cronjob
python3 -m euroshop prices 3 --country IT
```

Cronjob på serveren (hver 4. time): `0 */4 * * * cd /srv/euroshop && python3 -m euroshop fetch-all`

Et feed hører til ét land: priserne i feedet er forbrugerpriser inkl. det lands moms og i landets valuta.
Har en leverandør et feed for kundens land, vises den pris uændret. Ellers beregnes prisen fra
hjemlandsfeedet: OSS-shops får kundelandets moms, ikke-OSS-shops beholder deres egen.

Admin-login: brugernavn `admin`, kodeord fra `EUROSHOP_ADMIN_PASSWORD`.
Databasefilen styres med `EUROSHOP_DB` (standard: `./euroshop.db`).

## CSV-format for masterkataloget

| Kolonne | Påkrævet | Eksempel | Note |
|---|---|---|---|
| `brand` | nej | `Epson` | kun visning/SEO; mangler det, tages det fra titlens første ord (kendte brands) |
| `mpns` | * | `C13T44J340\|C13T44J34N` | fulde producentnumre, maks 5 |
| `eans` | * | `8715946727745` | maks 3, kontrolciffer tjekkes |
| `title` | ja | `Epson T44J3 Vivid Magenta 700 ml` | |
| `category` | nej | `Blæk` | |
| `unit_type` | nej | `ml` / `sheets` / `m2` / `none` | bruges til enhedspris |
| `unit_quantity` | hvis enhed | `700` | |
| `description` | nej | SEO-tekst | |
| `image_urls` | nej | `https://…jpg\|https://…jpg` | |

- \* Mindst én EAN eller ét producentnummer pr. række.
- ERP-eksporter (`PRODUCTS` + `PROD_NUM;LANGUAGE_ID;PROD_NAME;VENDOR_NUM;PROD_BARCODE_NUMBER`) læses direkte.
- Står samme EAN eller producentnummer på flere rækker, afvises alle de rækker (tvetydigt).
- Separator `;`, `,` eller tabulator findes automatisk. UTF-8 og Windows-1252 (Excel) understøttes.
- Danske kolonnenavne virker også (`mærke`, `varenummer`, `titel`, `enhed`, `mængde` …).
- **Opdatering:** Findes et af rækkens producentnumre eller EAN allerede, opdateres det
  masterprodukt, og CSV-rækken er facit (EAN, numre og billeder erstattes).
- **Afvisning:** ugyldig EAN, manglende felter, mere end 3 EAN, dubletter i filen, eller
  identifikatorer der peger på to forskellige masterprodukter. Øvrige rækker importeres.
- Et producentnummer og en EAN kan kun høre til ét masterprodukt – på tværs af alle brands.
- Kun format ensrettes (store/små bogstaver, mellemrum, bindestreger, foranstillede nuller).
  `C13T44J340` og `C13T44J34N` er forskellige numre, så begge skal stå i masteren.

## Testdata

EAN med præfiks `200` i `sample_data/` er fiktive (GS1-præfiks til internt brug) og må ikke
bruges i produktion. Producentnumre er kun eksempler og er ikke verificeret mod Epson.

## Drift på server (Hetzner)

1. Log ind på serveren: `ssh root@SERVER-IP`
2. Lav en læse-nøgle til GitHub og tilføj den under repo → Settings → Deploy keys:
   ```bash
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/euroshop_deploy -C euroshop-server && cat ~/.ssh/euroshop_deploy.pub
   ```
3. Hent koden og installér:
   ```bash
   GIT_SSH_COMMAND="ssh -i ~/.ssh/euroshop_deploy -o StrictHostKeyChecking=accept-new" \
     git clone git@github.com:CT508/euroshop.git /opt/euroshop && bash /opt/euroshop/deploy/install.sh
   ```
   Med eget domæne: `DOMAIN=priser.firma.dk EMAIL=dig@firma.dk bash /opt/euroshop/deploy/install.sh`

Scriptet installerer nginx med HTTPS (Let's Encrypt; uden domæne via `<ip>.sslip.io`), firewall,
webserveren som systemd-service, natkørsel kl. 02:30 og daglig backup kl. 04:00 (14 dage).
Opdatering: `bash /opt/euroshop/deploy/update.sh`
