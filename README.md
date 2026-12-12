# Elkollen – Tibber-historik och intjäning

En liten tjänst som läser av elen från Tibber varje kvart. Den sparar historiken i SQLite och visar kostnad och intjäning i en webbapp: just nu, idag, denna vecka och denna månad, med grafer för varje period.

## Vad som samlas in

| Data | Källa | Hur ofta |
|---|---|---|
| Köpt/såld el (kWh) per kvart, effekt (kW) | Realtidsström från **Tibber Pulse** | Kontinuerligt, sparas per kvart |
| Officiella mätvärden per timme (kWh, kostnad, intäkt) | Tibber (från nätbolaget, ofta ett dygn sent) | Hämtas varje kvart, 48 h bakåt |
| Elpris per kvart (totalpris, spot, skatt, prisnivå) | Tibber `priceInfo(resolution: QUARTER_HOURLY)` | Varje kvart, idag och imorgon |
| Solproduktion, husets förbrukning, batterinivå | **SolisCloud** (valfritt) | Var 5:e minut, sparas per kvart |

När det finns officiella mätvärden för en timme går de före Pulse-värdena. Kvartarna skalas då så att de summerar till mätarvärdet, så att graferna och totalerna alltid stämmer med fakturan.

**Utan Pulse** fungerar allt utom realtidsdelen. Då visar appen priser och mätardata timme för timme, och den senaste mättimmen i stället för aktuell effekt.

## Kom igång

1. Hämta en personlig token på https://developer.tibber.com/settings/access-token
2. Kopiera inställningarna och lägg in din token:
   ```bash
   cp .env.example .env
   nano .env        # sätt TIBBER_TOKEN=...
   ```
3. Starta:
   ```bash
   docker compose up -d --build
   ```
4. Öppna `http://<din-server>:8080`

Första starten hämtar 31 dagar mätarhistorik, så månadsvyn fylls direkt. Sedan hämtas hela timhistoriken från Tibber bakåt i bakgrunden, en gång per hem. Den äldre historiken är per timme. Kvartsdata finns bara från när Pulse är ansluten.
Utan token startar appen i **demo-läge** med påhittad data.

Loggar visas med `docker compose logs -f`. Databasen ligger i Docker-volymen `elkollen-data`, i filen `/data/energi.db`.

## Kostnad och intäkt

- **Kostnad** är Tibbers eget belopp (spot + påslag + energiskatt + moms). Det är samma belopp som i Tibber-appen.
- **Intäkt** är Tibbers ersättning för såld el.
- **Nätavgiften** ingår inte hos Tibber. Lägg in den rörliga delen i `GRID_FEE_PER_KWH` (kr/kWh inkl. moms) om du vill räkna med den. Fasta månadsavgifter räknas inte med.
- `EXPORT_EXTRA_PER_KWH` gäller extra ersättning per såld kWh, till exempel nätnytta från elnätsbolaget.
- Om Pulse inte skickar kostnad räknas den ut som kWh × kvartens totalpris. Saknas ersättningen räknas den ut som kWh × spotpris.

## SolisCloud (solceller)

1. Be Solis att slå på API-åtkomst. Det görs via ett serviceärende i SolisCloud eller via service@ginlong.com.
2. När det är klart går du till https://www.soliscloud.com/#/apiManage, aktiverar API-hanteringen och klickar på *View key*.
3. Lägg in `SOLIS_KEY_ID` och `SOLIS_KEY_SECRET` i `.env` och starta om med `docker compose up -d`.

Elkollen hämtar anläggningens data (`/v1/api/stationDetail`) var 5:e minut och summerar per kvart. Det blir:

- **Producerat** (kWh) och aktuell soleffekt
- **Egenanvänd sol** = husets förbrukning − köpt el. Om växelriktaren inte mäter förbrukningen används i stället producerat − sålt.
- **Besparing** = egenanvänd sol × kvartens elpris (+ `GRID_FEE_PER_KWH`). Det är den el du slapp köpa.
- **Solens värde** = besparing + intäkt för såld el

Med batteri räknas el som laddats ur batteriet in i besparingen när den används, eftersom den minskar det du köper. Vid första starten loggas vilka fält din växelriktare skickar (`Solis stationDetail-fält: ...`). Där kan du se om förbrukning och batteri finns med.

## API

| Endpoint | Innehåll |
|---|---|
| `GET /api/now` | Effekt, pris och kr/h just nu |
| `GET /api/summary` | Totaler för idag, veckan och månaden |
| `GET /api/series?period=day\|week\|month&offset=0` | Grafdata per kvart (dag), timme (vecka) eller dag (månad). `offset=1` ger föregående period |
| `GET /api/health` | Status och senaste fel |

## Säkerhet

- Webbappen har **ingen inloggning**. Kör den bara på ditt hemnätverk, eller bakom en reverse proxy med inloggning (Caddy, Traefik eller Cloudflare Access). Öppna inte port 8080 mot internet.
- Din token ligger bara i `.env`. Checka inte in den filen i git.
- Containern körs som en vanlig användare, inte som root.

## Filer

```
app/tibber.py      GraphQL-klient + Pulse-websocket (graphql-transport-ws)
app/collector.py   kvartsloop, summering av realtidsdata, hämtning av mätardata
app/stats.py       sammanställning dag/vecka/månad, avstämning mot mätardata
app/db.py          SQLite-schema
app/main.py        FastAPI-server
app/static/        webbappen (Chart.js ingår, inga externa beroenden)
app/demo.py        demo-data
```
