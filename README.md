# Pinnacle Drop Monitor (Tennis)

Monitora i **cali di quota su Pinnacle** (sharp) per i mercati **Match Winner (H2H)** e
**Total Games** dei match tennis in partenza nei prossimi 60 minuti. Quando una quota cala
di più della soglia configurata (default 5%) tra due scansioni, invia un alert **Telegram**:
è un segnale di *steam* (denaro sharp entrato), e i soft book — specie quelli italiani —
seguono in ritardo, lasciandoti il tempo di agire.

Interroga **solo Pinnacle**, quindi ogni scan costa pochissime chiamate. Il tracciamento si
accende/spegne da un pulsante in dashboard (o via `POST /api/tracking`).

**Provider selezionabile** dalla dashboard (o via `PUT /api/settings {"provider": ...}`):
- **The Odds API** — solo tornei principali (Slam, Masters), dati puliti, quota a crediti.
- **OddsPapi** — calendario completo incl. Challenger/ITF.

Ognuno usa la sua key (`THE_ODDS_API_KEY` / `ODDSPAPI_KEY`); imposta quella dei provider che usi.

**Multi-sport**: oltre al tennis, due toggle in dashboard abilitano rispettivamente:
- **basket** — sempre via **OddsPapi**, limitato a **NBA (incl. Summer League), WNBA ed
  EuroBasket** (whitelist in `BASKETBALL_WHITELIST`, modificabile);
- **calcio** — provider **switchabile indipendentemente dal tennis** (pulsante dedicato in
  dashboard, o via `PUT /api/settings {"football_provider": ...}`), limitato ai **top-5
  campionati europei + Serie B e Serie C italiane + Champions/Europa/Conference League**
  (più Eredivisie, Liga Portugal, Brasile, Argentina, Liga MX, Nations League e Coppa Italia;
  niente amichevoli, coppe AFC/CAF, femminili e giovanili):
  - **OddsPapi** — calendario completo, include anche i **turni preliminari** delle coppe
    UEFA (whitelist `FOOTBALL_WHITELIST_ODDSPAPI` in `monitor.py`: match esatto sul nome
    torneo per i campionati domestici — così non prende la 2. Bundesliga — match per
    prefisso per Serie B e i gironi di Serie C, e a sottostringa per le coppe UEFA, per
    includere anche le varianti "Qualification");
  - **The Odds API** — solo fase a gironi/eliminazione in poi in genere, dati puliti
    (whitelist `FOOTBALL_LEAGUE_KEYS` in `theoddsapi_client.py`).

  Utile passare da OddsPapi (preliminari, luglio-agosto) a The Odds API una volta partita
  la fase a gironi.

I provider funzionano **in parallelo, nella stessa scansione**: tennis, basket e calcio
usano ciascuno il proprio provider selezionato, indipendentemente l'uno dall'altro. Ti
servono entrambe le key (`THE_ODDS_API_KEY` e `ODDSPAPI_KEY`) se vuoi usarli entrambi.

Gli alert indicano sport (🎾/🏀/⚽) e torneo. Ogni sport in più aumenta le chiamate: il basket
di ~`1 + ⌈tornei_in_finestra/5⌉` per scan (OddsPapi); il calcio, se su The Odds API, di
~`2 crediti × leghe attive` per scan (markets=h2h,totals × regions=eu — leghe fuori
stagione non contano), se su OddsPapi segue lo stesso schema del basket.

Questo repository è la versione **standalone**, estratta da Emergent e pronta al deploy
indipendente:

- **Backend** → FastAPI + APScheduler + MongoDB, deploy su **Google Cloud Run**
- **Frontend** → React (Vite) + Tailwind + shadcn/ui, deploy su **Vercel**

```
tennis-monitor/
├── backend/          # FastAPI app (deploy su Cloud Run)
│   ├── server.py             # entrypoint FastAPI (uvicorn server:app)
│   ├── monitor.py            # logica di scan / rilevamento cali di quota / alert
│   ├── theoddsapi_client.py  # client The Odds API (+ modalità mock)
│   ├── telegram_client.py    # invio messaggi Telegram
│   ├── mock_data.py          # dati demo quando non c'è una key valida
│   ├── requirements.txt
│   ├── Procfile
│   └── .env.example
├── frontend/         # React + Vite (deploy su Vercel)
│   ├── src/
│   ├── package.json
│   ├── vite.config.js
│   ├── vercel.json
│   └── .env.example
└── render.yaml       # blueprint Render per il backend
```

---

## 1. Prerequisiti

- Un database **MongoDB**. In locale va bene `mongodb://localhost:27017`; in produzione
  usa **MongoDB Atlas** (free tier M0) e prendi la connection string `mongodb+srv://...`.
- Una **key The Odds API** valida (the-odds-api.com; altrimenti usa la modalità demo/mock).
- Un **bot Telegram** (token da @BotFather) e il tuo **chat id**.

> ⚠️ **Sicurezza**: nel file originale erano presenti la key API e i token Telegram in
> chiaro. Sono stati riportati in `backend/.env` solo per lo sviluppo locale. **Rigenera /
> ruota queste credenziali** prima di andare in produzione e impostale come variabili
> d'ambiente segrete su Cloud Run (o Secret Manager) — non committarle mai su un repo pubblico.

---

## 2. Sviluppo locale

### Backend
```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# assicurati che MongoDB sia in esecuzione, poi:
uvicorn server:app --reload --port 8000
```
API su `http://localhost:8000`, docs su `http://localhost:8000/docs`.

Per provare senza key, imposta `USE_MOCK_DATA="true"` in `backend/.env`
(oppure usa il bottone **Enable demo data** nella UI).

### Frontend
```bash
cd frontend
npm install
# frontend/.env deve contenere: VITE_BACKEND_URL=http://localhost:8000
npm run dev
```
UI su `http://localhost:3000`.

### Test
```bash
python tests/run_all.py
```
Senza rete, MongoDB o Telegram (servono solo i pacchetti di `backend/requirements.txt`).
Coprono la regola steam dei props, la lettura dei props PropLine (payload reali in
`tests/fixtures`), il calcolo degli esiti, la whitelist del calcio e le API degli alert.
Da lanciare prima di ogni push su `main`, che va in produzione.

---

## 3. Deploy del backend su Google Cloud Run

Il backend gira come container: l'immagine è costruita dal `Dockerfile` in root, che ascolta
su `$PORT` (Cloud Run lo inietta a runtime). Puoi deployare direttamente da sorgente con un
solo comando `gcloud`, che builda e pubblica in automatico.

### Deploy

```bash
gcloud run deploy lineabot-backend \
  --source . \
  --region europe-west1 \
  --allow-unauthenticated \
  --min-instances 1 \
  --no-cpu-throttling \
  --set-env-vars "DB_NAME=tennis_monitor,REFRESH_MINUTES=10,USE_MOCK_DATA=false" \
  --set-env-vars "MONGO_URL=...,THE_ODDS_API_KEY=...,ODDSPAPI_KEY=..." \
  --set-env-vars "TELEGRAM_BOT_TOKEN=...,TELEGRAM_CHAT_ID=...,CORS_ORIGINS=https://your-app.vercel.app"
```

> Per i valori sensibili conviene usare **Secret Manager** (`--set-secrets` invece di
> `--set-env-vars`), così le key non restano in chiaro nella config del servizio.

Variabili d'ambiente (le stesse di `backend/.env.example`):
- `MONGO_URL` — connection string MongoDB Atlas (`mongodb+srv://...`)
- `DB_NAME` — es. `tennis_monitor`
- `THE_ODDS_API_KEY` (la legacy `ODDSPAPI_KEY` è accettata come fallback)
- `ODDSPAPI_KEY`
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- `CORS_ORIGINS` — l'URL Vercel del frontend (es. `https://your-app.vercel.app`)
- `REFRESH_MINUTES` — minuti tra gli scan automatici (default 10)
- `F1_REFRESH_SECONDS` — secondi tra i fast-scan dei prediction market F1/MLB (default 60, gratuito)
- `WHALE_REFRESH_SECONDS` — secondi tra i poll del whale monitor Polymarket (default 30, gratuito)
- `FOOTBALL_WINDOW_MINUTES` — da quanti minuti prima del calcio d'inizio il calcio (quote Pinnacle e
  player props) viene tracciato (default 90: le quote si muovono all'uscita delle formazioni ufficiali);
  gli altri sport restano a 60 minuti
- `GAME_LINE_SOURCE` / `PROPLINE_ODDS_API_KEY` — fonte delle quote Pinnacle (1X2 / testa a testa e
  over/under principale) per tutto ciò che altrimenti usa OddsPapi: `propline` (default) o `oddspapi`,
  cambiabile dalla dashboard (Sport & mercati → Quote Pinnacle). PropLine usa una **key separata** da
  quella dei player props (impostabile anche da Settings → PropLine key · quote Pinnacle) e subentra solo
  quando la key è presente: senza key resta OddsPapi. Con PropLine: tennis (tutti i tornei), NBA, WNBA,
  EuroLeague, NHL, **NFL** (solo con PropLine, pulsante dedicato) e i campionati di calcio della whitelist
  (inclusi Coppa Italia, Championship, Coppa di Germania e Süper Lig) tranne la Serie C (PropLine non
  la ha); il volley va in pausa (PropLine non distingue i campionati). Ogni campionato costa una richiesta
  per scan solo quando ha una partita nella finestra; altrimenti viene riletto ogni
  `PROPLINE_ODDS_SCHEDULE_TTL` secondi (default 10800). Il basket (NBA, EuroLeague) con PropLine passa al ciclo veloce
  (ogni minuto) finché alla key restano almeno `PROPLINE_ODDS_FAST_RESERVE` richieste (default 300);
  sotto torna ogni `PROPLINE_ODDS_SLOW_INTERVAL` secondi (default 180). Con OddsPapi resta allo scan
  principale
  **Leghe extra calcio** (solo con PropLine, spente di default, una per una dalla dashboard sotto il
  pulsante Calcio): 2. Bundesliga, Belgio, Scozia, Grecia, Svizzera, Segunda División, Coupe de France.
  Ognuna attiva consuma richieste della key quote quando ha partite nella finestra
  **Est Europa** (pulsante "Est Europa · OddsPapi", acceso di default): massime serie di Polonia,
  Rep. Ceca, Croazia, Serbia, Romania, Ucraina, Israele, Cipro, Bulgaria e Slovacchia, lette **sempre da
  OddsPapi** (PropLine non le ha), anche quando le altre quote arrivano da PropLine. Riconosciute per
  tournamentId OddsPapi o nome esatto, sempre dentro il paese. Esiti non calcolati (n/d, come la Serie C)
- `PROPS_DENSE_SECONDS` / `PROPS_DENSE_FROM` / `PROPS_DENSE_TO` / `PROPS_DENSE_RESERVE` — **scansione fitta pre-palla a due** delle props NBA: tra 35 e 15 minuti dall'inizio (quando escono le formazioni) le props vengono lette ogni 20 s invece che ogni minuto (~40 richieste PropLine in più per orario di inizio); si sospende se alla key props restano meno di 150 richieste. `PROPS_DENSE_SECONDS=0` la spegne.
- `PROPLINE_RACING_KEY` / `RACING_*` — **ippica** (pulsante "🏇 Cavalli", key PropLine separata, anche da Settings): corse GB e IE, Betfair Exchange (con TAB come confronto). Mentre una corsa parte entro `RACING_WINDOW_MIN` (60) minuti il bot legge tutte le corse con una richiesta ogni `RACING_INTERVAL` (60) s; alert quando un cavallo guadagna almeno `RACING_POINTS` (2,5) punti di probabilità implicita e scende di almeno `RACING_DROP` (8%) dalla sua seconda lettura, a quota fino a `RACING_MAX_PRICE` (21), e il resto della corsa non si è mosso con lui (mediana degli altri sotto `RACING_MARKET_GUARD`, 5%). Un ritirato (meno partenti) riancora tutta la corsa. Si ferma sotto `RACING_RESERVE` (20) richieste rimaste. Nessun Pinnacle sull'ippica: il riferimento è Betfair.
- `ODDSPAPI_FLOW_KEY` / `MONEYFLOW_*` — **flussi di denaro Betfair** (pulsante "💰 Betfair"): soldi abbinati
  sull'1X2 del Betfair Exchange internazionale (via OddsPapi, bookmaker `betfair-ex`) per Romania, Serbia e
  Croazia, fotografati a `MONEYFLOW_CHECKPOINTS` minuti dall'inizio (default `90,45,15`; partite con lo
  stesso orario condividono la chiamata). Alert Telegram quando dall'ultima foto sono entrati almeno
  `MONEYFLOW_MIN_MONEY` (300) e un esito ne ha preso almeno `MONEYFLOW_TOP_SHARE` (60%) e almeno
  `MONEYFLOW_RATIO` (1.5×) la sua probabilità implicita. Key OddsPapi **separata** (anche da Settings), con
  tetto `MONEYFLOW_MONTHLY_BUDGET` richieste al mese (default 230, il piano gratuito ne ha 250)
- `PROPLINE_DARTS_INTERVAL` — **freccette** (vincente incontro) dai book USA via PropLine, con la key dei
  player props: PropLine non ha Pinnacle né book italiani sulle freccette, quindi vale la regola multi-book
  (DraftKings da solo o due book insieme). Controllo ogni N secondi (default 300). Esiti n/d: PropLine non
  pubblica i risultati finali delle freccette
- `PROPLINE_API_KEY` — key PropLine (prop-line.com, free 1.000 richieste/giorno) per i player props NBA
  dei bookmaker; impostabile anche dalla dashboard (Settings → PropLine key). `PROPLINE_SOURCE_BOOK`
  sceglie il book tracciato (default `fanduel`); gli altri book compaiono nell'alert per confronto.
  Mercati NBA: punti, rimbalzi, assist, triple, P+R+A e **doppia doppia** (Sì/No: FanDuel e DraftKings
  quotano solo il Sì, quindi la linea entra se la quotano almeno 2 book; esito calcolato dal box score)
  Con la stessa key: **player props Serie A e Premier League** (tiri in porta, tiri; book USA; solo Over, niente mercati marcatore; poll ogni
  `PROPLINE_SOCCER_INTERVAL` secondi, default 60) con la stessa regola multi-book. Anche
  **Champions League** (tutte le partite) ed **Europa League** (i book USA quotano solo i big
  match), **Conference League** (FanDuel solo su ~4 partite per giornata, il resto ha un solo book)
  e **Nations League** (le nazionali principali).
  La stessa key fornisce anche il **miglior prezzo ITA** negli alert di calcio e tennis (Snai, Eurobet,
  AdmiralBet), unito ai book .it di The Odds API
- `PROPS_STEAM_MIN_BOOKS` / `PROPS_STEAM_BOOK_MOVE` / `PROPS_LEADER_BOOKS` — regola dei props PropLine:
  l'alert parte appena almeno N book **leader** (default 2 tra `pinnacle,novig,fanduel,draftkings,bovada`,
  i più allineati al mercato nel report di accuratezza PropLine) hanno accorciato la linea della soglia,
  senza aspettare la mediana di tutti i book; l'alert elenca i book ancora fermi e il consenso.
  **Primo leader** (`PROPS_FIRST_MOVER_GAP`, default 0.5; `PROPS_FIRST_MOVER_MIN_OTHERS`, default 2):
  basta anche un solo leader (`PROPS_FIRST_MOVER_BOOKS`, default `pinnacle,fanduel,draftkings`:
  Bovada e Novig da soli non bastano, spesso ricorreggono una quota fuori mercato; insieme ad altri
  book contano come leader) se prima del calo era in linea con la
  mediana degli altri book e dopo il calo è sotto di almeno metà soglia (è davanti al mercato, non
  sta solo rientrando in linea): si evita di aspettare il secondo leader. La doppia doppia ne è
  esclusa e richiede sempre 2 leader (`PROPS_TWO_LEADER_MARKETS`).
  Anti-spam: una linea già segnalata riparte solo su un nuovo minimo di almeno un'altra soglia; più
  linee dello stesso giocatore nello stesso scan arrivano in un solo messaggio; dopo un alert, le altre
  linee del giocatore restano in pausa `PROPS_PLAYER_COOLDOWN` secondi (default 1800). La soglia si
  regola dalla dashboard (Settings → Drop threshold props); `PROPS_STEAM_BOOK_MOVE` è solo il valore
  iniziale (default 0.08 = 8%)
- `SETTLE_MINUTES` — ogni quanti minuti il bot calcola l'**esito degli alert** inviati (default 30;
  0 = disattivato): vinta/persa/rimborso dai risultati finali e dai box score di PropLine (`/scores`,
  `/stats`, gratuiti) e dalla risoluzione dei mercati Polymarket (F1, outright). In dashboard: badge
  sull'alert e riquadro "Esiti alert" (% vincenti, profitto e ROI a puntata fissa 1u alla quota
  dell'alert). `POST /api/settle` lo esegue subito, `GET /api/results/summary?days=30` dà i totali
- `PROPLINE_SOCCER_RESERVE` — sotto queste richieste PropLine rimaste nel giorno (default 150) i props
  di calcio (Serie A, Premier) si mettono in pausa fino al reset, per tenere NBA e miglior prezzo ITA
- `NBA_PROPS_MIN_LIQUIDITY` / `NBA_PROPS_MAX_SPREAD` — filtro dei player props NBA su Polymarket:
  liquidità minima del book (default 2000 $) e spread bid/ask massimo (default 0.08)
- `FIXTURES_CACHE_TTL` — secondi di cache del calendario OddsPapi (default 1800); le quote
  vengono comunque rilette a ogni scan, così la quota va sui prezzi e non sul calendario

### ⚠️ CPU sempre allocata e min-instances (fondamentale su Cloud Run)
Lo scheduler (APScheduler) gira **dentro il processo web**, non come job separato. Cloud Run
di default **alloca la CPU solo durante le richieste** e scala a **zero** quando non ne
arrivano: in quel caso lo scheduler interno viene congelato e **gli scan si fermano** senza
alcun errore. Perché il monitoraggio giri 24/7 servono entrambe le opzioni:

- **`--min-instances 1`** — tiene almeno un'istanza sempre viva (niente scale-to-zero);
- **`--no-cpu-throttling`** (CPU always allocated) — la CPU resta assegnata anche fuori
  dalle richieste, così i timer di APScheduler scattano davvero.

> Il ping periodico su `GET /` (stile cron-job.org) **non basta** su Cloud Run: sveglia
> l'istanza a ogni ping, ma tra un ping e l'altro la CPU resta strozzata e lo scheduler non
> avanza. Usalo al più come rete di sicurezza, non al posto di `--no-cpu-throttling`.

### Scheduler, toggle di tracciamento e consumo call
Ogni scansione è gated dal **toggle di tracciamento**:

- **Tracking ON** → scansiona Pinnacle e rileva i cali di quota.
- **Tracking OFF** → lo scan viene saltato, **zero crediti API** (utile es. di notte).

Puoi accendere/spegnere dal pulsante in dashboard o con `POST /api/tracking {"enabled": true|false}`.
`REFRESH_MINUTES = 0` disattiva lo scheduler dello scan principale (resta on-demand via
`/api/refresh`); il fast-loop dei prediction market (F1 e MLB, keyless e gratuito) continua
comunque a girare ogni `F1_REFRESH_SECONDS`.

Il tracciamento richiede osservazioni ravvicinate (confronta la quota con quella dello scan
precedente), quindi conviene tenerlo attivo di continuo.

Dopo il deploy, copia l'URL pubblico del servizio (es.
`https://lineabot-backend-xxxxxxxx-ew.a.run.app`): ti serve per il frontend.

### Alternativa: Render
Il repo include anche `render.yaml` (blueprint Render) e un `Procfile`: se preferisci Render,
**New → Blueprint** sul repo e imposta gli stessi secret. Nota che sul piano Free il servizio
dorme dopo ~15 min, quindi lì il ping esterno su `GET /` serve davvero a tenerlo sveglio.

---

## 4. Deploy del frontend su Vercel

1. Su Vercel: **Add New → Project**, importa lo stesso repo GitHub.
2. **Root Directory**: `frontend`
3. Framework Preset: **Vite** (auto-rilevato). Build `npm run build`, output `dist`.
4. **Environment Variables** → aggiungi:
   - `VITE_BACKEND_URL` = l'URL del backend Cloud Run (senza slash finale)
5. Deploy.

Dopo il deploy, torna su Cloud Run e imposta `CORS_ORIGINS` con l'URL definitivo di Vercel
(es. `https://tennis-monitor.vercel.app`), così il browser non blocca le chiamate.
Se hai anche un dominio custom, puoi mettere più origin separati da virgola.

---

## 5. Endpoint API principali

| Metodo | Path                 | Descrizione                                   |
|--------|----------------------|-----------------------------------------------|
| GET    | `/`                  | Health check (usato da Cloud Run)             |
| GET    | `/api/status`        | Stato scan, prossimo scan, soglia, tracking on/off |
| GET    | `/api/snapshot`      | Ultimo snapshot: match e quote tracciate      |
| GET    | `/api/alerts`        | Storico alert (cali di quota)                 |
| POST   | `/api/refresh`       | Forza uno scan immediato (anche se tracking off) |
| POST   | `/api/tracking`      | Attiva/disattiva il tracciamento `{"enabled": bool}` |
| GET/PUT| `/api/settings`      | Legge/aggiorna soglia drop, tracking, Telegram |
| POST   | `/api/telegram/test` | Invia un messaggio Telegram di test           |
| POST   | `/api/mock/{bool}`   | Attiva/disattiva la modalità demo             |

---

## 6. Checklist finale

- [ ] MongoDB Atlas creato e connection string in `MONGO_URL` su Cloud Run
- [ ] Credenziali The Odds API e Telegram **rigenerate** e messe come secret su Cloud Run (Secret Manager)
- [ ] Backend Cloud Run risponde su `/` e `/api/status`
- [ ] `VITE_BACKEND_URL` impostato su Vercel = URL del backend
- [ ] `CORS_ORIGINS` su Cloud Run = URL del frontend Vercel
- [ ] Servizio Cloud Run con `--min-instances 1` **e** `--no-cpu-throttling`, così lo
      scheduler interno gira 24/7 (senza, gli scan si fermano quando l'istanza è idle)
- [ ] `REFRESH_MINUTES` impostato (es. 3-5)
- [ ] Tracciamento acceso/spento dal pulsante in dashboard (spegnilo per non consumare call)
