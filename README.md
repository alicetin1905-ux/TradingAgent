# TradingAgent – BTC futures multi-agent systeem

Drie samenwerkende agents die de BTC perpetual futures markt analyseren, traden en van hun fouten leren.

```
                ┌────────────────────────┐
  1m 5m 15m 30m │  1. CHART AGENT        │  signaal: richting, entry, SL, TP,
  1h 4h 1D 1W ─▶│  multi-timeframe       │──────────────────────────────┐
                │  analyse + beslissing  │                              ▼
                └──────────▲─────────────┘               ┌────────────────────────┐
                           │ stuurt parameters bij       │  2. EXECUTION AGENT    │
                           │ (begrensd, gelogd)          │  eigen risicoregels,   │──▶ exchange
                ┌──────────┴─────────────┐   gesloten    │  positiegrootte, SL/TP │    (paper/testnet/live)
                │  3. REVIEW AGENT       │◀──────trades──│  kill switch           │
                │  trade vs live grafiek │               └────────────────────────┘
                │  diagnose bij verlies  │
                └────────────────────────┘
```

## Strategie: confluence (standaard) of trend

Standaard volgt de Chart Agent het oorspronkelijke **confluence**-systeem (zie hieronder). Daarnaast kun je de
**trendstrategie** aanzetten met `strategy: name: trend` in `config.yaml`: twee setups die naast elkaar lopen
(`tradingagent/strategies/trend.py`).

| Setup | Timeframe | Instap | Uitstap |
|---|---|---|---|
| **Donchian-55** | 1H | Slot breekt boven het hoogste punt van de vorige 55 uur. Long-filters: slot boven de EMA 200 (dag), Bollinger-breedte (4H) ≤ 0.109 en RSI (4H) ≥ 52. Short: slot breekt onder het laagste punt, onder de EMA 200 (dag). | Stop 1× ATR, doel 10× ATR, maximaal 240 uur |
| **Supertrend + EMA 200** | 4H | Supertrend(10,3) groen en slot boven de EMA 200 → long. Rood en onder de EMA 200 → short. Instap zodra die staat net ontstaat. | De stop volgt de Supertrend-lijn (+1 ATR). Uit zodra de staat niet meer klopt. |

- **Posities:** maximaal één trade per setup en nooit tegelijk long en short. Op papier kunnen dus twee trades
  in dezelfde richting lopen. Live voorlopig één positie tegelijk; meerdere posities via de exchange zijn nog niet
  gebouwd.
- **Orders:** market-orders, zodat een uitbraak niet gemist wordt. Geen gedeeltelijke winstname en geen dagminimum.
- **Risico:** vast **0.5% per trade** (`strategy.risk_pct`), zonder verkleining na verliezen.
  - Deze strategie wint maar 15 à 20% van de trades. Verliesreeksen van 20 à 30 trades zijn normaal; de winst komt
    van een paar grote trends.
  - De kill switch staat daarom op 30% (`strategy.max_drawdown_pct`).
- **Review Agent:** bekijkt en rapporteert elke trade, maar past de trendregels niet aan.

**Backtest** (Binance BTCUSDT-perp, 2020 – nov 2026, met fees, slippage en funding):

| | Trades | Profit factor | Totaal | Jaren positief |
|---|---|---|---|---|
| Donchian-55 alleen | 585 | 1.36 | +221R | 6 van 7 (2025: −21R) |
| Supertrend + EMA 200 alleen | 368 | 1.48 | +45R | 6 van 7 |
| **Samen** (één per setup, geen tegengestelde posities) | 901 | **1.42** | **+269R** | 6 van 7 (2025: −14R) |

Met 0.5% risico per trade groeide $2,000 in die periode naar ~$6,900, met een grootste daling van ~20%.
Een backtest is geen garantie voor de toekomst.

Ter vergelijking: het **confluence**-systeem (8 timeframes, dagminimum) was in de backtest over 2 jaar
in elk kwartaal verliesgevend (−0.16R per trade).

| Agent | Bestand | Taak |
|---|---|---|
| Chart Agent | `tradingagent/agents/chart_agent.py` | Leest elke minuut de 8 timeframes, scoort per timeframe trend / momentum / mean-reversion, combineert dat met leerbare gewichten tot één *confluence*-score, weegt het futures-sentiment mee (funding rate, open interest, long/short-verhouding) en beslist zelf of er een trade is. Plaatst de SL achter de swing (ATR-gebaseerd) en de TP op een vaste R:R. Voert zelf niets uit. |
| Execution Agent | `tradingagent/agents/execution_agent.py` + `brokers.py` | Start met **$2.000** (`capital_usd`) en handelt alleen met dat bedrag plus zijn eigen winst of verlies, ook als er meer op je rekening staat. Hij bepaalt zelf hoeveel hij per trade riskeert (zie onder). Hij heeft het laatste woord, met zijn **eigen** parameters (`risk:` in de config): max leverage, dagverlieslimiet, max drawdown (kill switch), minimale R:R na fees, en grenzen voor de afstand van de SL. Berekent de positiegrootte uit de SL-afstand, opent de positie met SL- en TP-orders, zet de stop op break-even en sluit na de maximale houdtijd. |
| Review Agent | `tradingagent/agents/review_agent.py` | Wacht na elke exit 4 uur en legt de trade dan naast de echte grafiek: MFE/MAE, wat de prijs na de exit deed en welke timeframes gelijk hadden. Bij verlies stelt hij een diagnose en stuurt hij de Chart Agent bij (zie onder). Optioneel schrijft Claude een tekstuele verliesanalyse. |

## Installatie

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

## Gebruik

```bash
python -m tradingagent analyze                 # eenmalige analyse van alle 8 timeframes
python -m tradingagent backtest --days 30      # historische test met exact dezelfde agents
python -m tradingagent run --logfile bot.log   # continu draaien (standaard: paper trading)
python -m tradingagent report                  # resultaten, reviews en parameterwijzigingen
python -m tradingagent reset-killswitch        # na max drawdown handmatig weer vrijgeven
python -m tradingagent dashboard               # live dashboard op http://localhost:8050
```

Voorbeeld van `analyze`:

```
  TF   score  trend    mom   mrev    RSI    ADX   ATR%
  1m  +0.001  +0.33  -0.42  +0.00   48.3   15.0  0.031
  ...
  1d  -0.576  -1.00  -0.48  +0.23   26.6   50.0  5.052
  1w  -0.456  -0.33  -0.73  +0.00   35.4   24.5 11.489
Confluence -0.347  agreement 0.75  -> NONE
Redenen: confluence -0.347 onder drempel 0.35
```

### Live dashboard

```bash
python -m tradingagent run --dashboard         # bot + dashboard in één keer
python -m tradingagent dashboard               # alleen het dashboard (bot draait al apart)
python -m tradingagent backtest --days 30 --save data/backtest.db
python -m tradingagent dashboard --db data/backtest.db   # een backtest bekijken
```

Open daarna **http://localhost:8050**. Je ziet drie verbonden tegels die elke 4 seconden verversen:

- **Chart Agent**:
  - een meter met de confluence-score (−1 short … +1 long) en de instapdrempel;
  - per timeframe een score-balk, het gewicht en de RSI (beweeg je muis erover voor details);
  - de huidige beslissing met de reden.
- **Execution Agent**:
  - de equity met een curve, het risico van de volgende trade, het dagverlies tegenover de limiet van $150, en de drawdown tegenover de kill switch;
  - het aantal trades vandaag (1–5);
  - de open positie met live PnL en een balk van SL naar TP.
- **Review Agent**:
  - winrate, PnL, profit factor en gemiddelde R;
  - een balk per trade;
  - de reviews met hun diagnose (klik voor details);
  - de lijst met bijsturingen van de Chart Agent.

De lijnen tussen de tegels lichten op als er echt iets gebeurt:
- een nieuw signaal of een nieuwe trade (Chart → Execution);
- een gesloten trade (Execution → Review);
- een parameteraanpassing (Review → Chart).

**Aantekeningen op de chart:** terwijl hij de markt leest, schrijft de Chart Agent korte aantekeningen op de chart
(onderaan het dashboard en op de detailpagina van de Chart Agent):
- regimewissel;
- momentum dat draait;
- een gebroken niveau;
- een RSI-extreem op 1u;
- een groot liquidatiecluster vlakbij;
- een macro-event;
- een entry-signaal.

Alleen de laatste 5 blijven staan: nummer 1 is de nieuwste, en bij een nieuwe aantekening valt de oudste weg.

**Live chart (TradingView-stijl):** staat onderaan het dashboard. De knop **BTC Chart** rechtsboven springt ernaartoe; voor volledig scherm open je `/chart.html`.
- Live candles van OKX via websocket. Lukt dat niet, dan haalt de pagina ze elke 3 seconden op.
- Timeframes 1m, 5m, 15m, 1u, 4u, 1D en 1W.
- Zoomen met scroll of knijpen, en naar links slepen voor meer historie.
- Een crosshair met OHLC, plus EMA 20/50 en volume.
- De aantekeningen van de Chart Agent als genummerde pijlen.
- Lijnen voor dag high/low, weekopening, liquidatieclusters en entry/SL/TP.
- Klik op een aantekening en de grafiek springt ernaartoe.

Gebouwd met TradingView Lightweight Charts™ (Apache 2.0, meegeleverd in `static/vendor`).

**Als app opslaan:** het dashboard heeft een eigen icoon en manifest.
- In Safari op de Mac: **Archief → Voeg toe aan Dock**. Het opent dan als losse app, zonder adresbalk.
- In Chrome: het installeer-icoon in de adresbalk.
- Op de iPhone, via je wifi (zie hieronder): Deel-knop → **Zet op beginscherm**.

Het dashboard leest alleen; het kan niets aan de bot veranderen. Het luistert standaard alleen op je eigen computer. Met `--host 0.0.0.0` open je het ook op je telefoon via je wifi (`http://<ip-van-je-pc>:8050`). Doe dat alleen op je eigen netwerk.

### Weekrapport

Op de detailpagina van de Review Agent (klik op de tegel) staat onderaan het weekrapport, met
tabbladen *Deze week* (lopend) en *Vorige week*. Op maandag staat vorige week standaard open. Het toont:
- de PnL per dag en het aantal trades;
- winrate, gemiddelde R en fees;
- de beste en de slechtste trade;
- elke bijsturing van de Review Agent, met het effect: de gemiddelde R van de 10 trades vóór de
  wijziging tegenover die erna. Het oordeel is *beter*, *slechter*, *gelijk* of *te weinig data*.

### Dagelijkse back-up

De bot kopieert elke dag `trading.db` en `strategy_params.json` naar **iCloud Drive → TradingAgent-backup**.
Zonder iCloud komt de kopie in `data/backups`. De laatste 14 dagen blijven bewaard; dat stel je in onder
`backup:` in `config.yaml`.

Nu meteen een back-up maken: `.venv/bin/python -m tradingagent backup`.

Terugzetten: stop de bot (`./scripts/install_macos.sh --stop`), kopieer het gewenste bestand naar
`data/trading.db` en start de bot opnieuw met `./scripts/install_macos.sh`.

### Dashboard live volgen op GitHub Pages

Dan zie je het dashboard overal: `https://alicetin1905-ux.github.io/TradingAgent/`.
**Let op: de repo is publiek, dus iedereen met de link ziet je saldo, trades en posities.**

Hoe het werkt: de pagina staat op GitHub Pages. De bot op je Mac pusht elke 2 minuten de status
(`state.json`) naar de branch `dashboard-data`. Die branch heeft altijd maar 1 commit, dus je repo
loopt niet vol. De pagina haalt de data elke 90 seconden op, dus je kijkt hooguit een paar minuten
achter. De bot zelf draait niet op GitHub.

Eenmalig instellen:
1. **Pages aanzetten:** op GitHub ga je naar je repo → **Settings → Pages**. Kies bij *Source*
   **GitHub Actions**. Daarna: **Actions → Dashboard op GitHub Pages → Run workflow**.
2. **Token voor de Mac:** ga naar GitHub → Settings → Developer settings → **Fine-grained tokens** →
   *Generate new token*.
   - Repository access: *Only select repositories* → TradingAgent.
   - Permissions → Repository → **Contents: Read and write**.
   - Kopieer de token. Zet hem nergens in een bestand of chat.
3. **In config.yaml op de Mac:**
   ```yaml
   pages:
     enabled: true
   ```
4. **Eerste keer publiceren in de terminal** (git vraagt dan om je inlog):
   ```bash
   cd ~/TradingAgent && .venv/bin/python -m tradingagent pages-publish
   ```
   Username = je GitHub-naam. Password = de token. macOS bewaart hem in de sleutelhanger.
5. **Bot herstarten:** `./scripts/install_macos.sh`. Vanaf nu publiceert hij vanzelf.

Op de iPhone open je de link in Safari en kies je Deel → **Zet op beginscherm**.

### ETH- en SOL-bot: dezelfde drie agents voor ETH en SOL futures

Naast de BTC-bot kunnen twee volledig losstaande sets agents draaien: één voor de **ETH perpetual**
(`ETH/USDT:USDT`) en één voor de **SOL perpetual** (`SOL/USDT:USDT`). De code is dezelfde; alleen de
instellingen verschillen.

| | BTC-bot | ETH-bot | SOL-bot |
|---|---|---|---|
| Config | `config.yaml` | `config-eth.yaml` | `config-sol.yaml` |
| Database, logboek, geleerde parameters | `data/` | `data-eth/` | `data-sol/` |
| Dashboard | localhost:8050 | localhost:8051 | localhost:8052 |
| Dienst (launchd) | `com.tradingagent.bot` | `com.tradingagent.eth` | `com.tradingagent.sol` |
| GitHub Pages | `…/TradingAgent/` | `…/?asset=eth` | `…/?asset=sol` |
| Back-up (iCloud Drive) | TradingAgent-backup | TradingAgent-backup/ETH | TradingAgent-backup/SOL |

- **Kapitaal en risico:** standaard ook $2,000 en $50 risico per trade. Elke bot heeft zijn eigen saldo en eigen
  dag- en weeklimieten.
- **Lange-termijnvisie** (in het achterhoofd van de Review Agent, zoals bij BTC):

  | | 01-01-2028 | Halving 2028 (april) | Q3 2029 |
  |---|---|---|---|
  | ETH | $3,300 | ATH $4,958 | $7,300 |
  | SOL | $170 | ATH $296 | $570 |
- **Ronde getallen** schalen mee met de prijs: per $1,000 bij BTC, per $100 bij ETH, per $10 bij SOL.
- **Nieuws:** koppen over Ethereum of Solana tellen voor die bot volledig mee.
- **Dashboard:** met de knoppen **BTC | ETH | SOL** linksboven wissel je tussen de bots.

Installeren of bijwerken op de Mac:
```bash
cd ~/TradingAgent && git pull && ./scripts/install_macos.sh --eth && ./scripts/install_macos.sh --sol
```
Stoppen: `./scripts/install_macos.sh --eth --stop` of `--sol --stop`. De andere bots blijven gewoon doordraaien.

Ook het ETH- of SOL-dashboard op GitHub Pages zetten? Zet in `config-eth.yaml` of `config-sol.yaml` onder `pages:`
de waarde `enabled: true`.

### 24/7 op een Mac (bijv. Mac mini)

```bash
cd ~
git clone https://github.com/alicetin1905-ux/TradingAgent.git
cd TradingAgent
./scripts/install_macos.sh              # of: ./scripts/install_macos.sh ~/Downloads  (handelsgeschiedenis overnemen)
```

Het script doet het volgende:
- het controleert of je Python 3.10 of nieuwer hebt (anders: `brew install python@3.12`);
- het maakt een virtuele omgeving, installeert de pakketten, kopieert `config.example.yaml` naar `config.yaml` en draait de tests;
- het installeert de bot als **launchd-dienst**. Die start bij het inloggen, herstart zichzelf na een crash en houdt de Mac wakker zolang de bot draait (`caffeinate -s`).

Daarna:
- **Dashboard:** http://localhost:8050
- **Logboek:** `tail -f data/bot.log`
- **Stoppen:** `./scripts/install_macos.sh --stop`
- **Verwijderen:** `./scripts/install_macos.sh --uninstall`
- **Bijwerken:** `git pull`, en daarna het script opnieuw draaien.

Zet in Systeeminstellingen → Energie "Start automatisch na stroomstoring" aan, en zet automatisch inloggen aan, zodat de bot na een stroomstoring vanzelf terugkomt.

### Van paper naar echt geld: stap voor stap

1. **`mode: paper`**: gesimuleerde orders op live koersen. Geen API-sleutels nodig. Laat dit minstens een paar weken draaien.
2. **`mode: testnet`**: echte orders op de demo-omgeving van de exchange. Maak daar API-sleutels aan en zet ze als omgevingsvariabelen:
   ```bash
   export EXCHANGE_API_KEY=...
   export EXCHANGE_API_SECRET=...
   export EXCHANGE_API_PASSWORD=...   # alleen OKX/Bitget (passphrase)
   ```
   Zet het account in **one-way (net) positiemodus**. Geef de sleutel alleen trade-rechten, **nooit opnamerechten**.
3. **`mode: live`**: echt geld. De bot start pas met `run --i-understand-live-risk`.

Elke exchange die ccxt ondersteunt en BTC perpetuals heeft, werkt (`okx`, `binanceusdm`, `bybit`, `bitget`, …). Controleer wel of je exchange futures aanbiedt in jouw land. De standaard is OKX.

## Kapitaal en risico van de Execution Agent

- **Startkapitaal $2.000.** Zijn equity is $2.000 plus de som van zijn eigen gesloten trades. Bij testnet/live gebruikt hij nooit meer dan de echte balans op de exchange. Zet dus minstens $2.000 (USDT) op je futures-rekening.
- **Risico bepaalt hij zelf** (`adaptive_risk: true`):
  - bij de start riskeert hij **50 USDT per trade** (`risk_per_trade_usd`, 2,5% van $2.000). Dat bedrag groeit en krimpt mee met zijn equity: bij $2.400 is het $60, bij $1.800 $45;
  - per verlies op rij gaat het risico 20% omlaag;
  - in drawdown gaat het verder omlaag;
  - in het slechtste geval zakt het tot een kwart van het basisrisico (≈ $12,50 bij de start);
  - na een winnende trade gaat hij terug naar vol risico.
- Verplichte dagminimum-trades gebruiken de helft van dat risico.
- Hij groeit mee: maakt hij winst, dan worden zijn posities groter; verliest hij, dan kleiner.
- Harde grenzen die hij niet zelf kan veranderen:
  - max 5× leverage (max ≈ $10.000 positie bij $2.000);
  - na **$150 verlies op één dag** (`max_daily_loss_usd`) stopt hij voor die dag. Een nieuwe trade riskeert nooit meer dan wat er die dag nog over is tot die $150;
  - bij 15% drawdown gaat de kill switch aan.

## Chart Agent: regime, terugval, niveaus en macro

- **Marktregime.** Uit ADX(1h/4h) en de volatiliteit t.o.v. de laatste 200 uur bepaalt de agent elke minuut het regime:
  - **trend** (ADX ≥ 22): met de trend mee;
  - **zijwaarts** (ADX < 18): terug naar het midden. Short aan de bovenkant van de Bollinger-band (%B ≥ 0,9 en RSI > 60), long aan de onderkant. Het doel is de middenband, de stop ligt net voorbij de swing;
  - **chaos** (volatiliteit in de hoogste 5%): geen trade;
  - **neutraal:** zoals trend, met alle gewone filters.
- **Instappen op een terugval** (trend). In plaats van op de huidige prijs zet de agent een limit-order bij de EMA20 op 15m. Ligt de prijs al verder weg, dan wacht hij op een terugval van 0,3 ATR. Zo'n order mag 30 minuten wachten (`pullback_timeout_minutes`). Bij een last-call-trade stapt hij direct in.
- **Prijsniveaus.** Gebruikt worden de high en low van gisteren, de weekopening en ronde getallen (per $1.000).
  - Ligt de high/low van gisteren of de weekopening binnen 0,5R vóór de entry, dan geen trade (weerstand vlak voor je neus).
  - Ligt zo'n niveau verder weg maar vóór het doel, dan komt het doel net vóór dat niveau.
  - Ligt een niveau (ook een rond getal) vlak voorbij de stop, dan schuift de stop er net voorbij.
  - Ronde getallen blokkeren geen trades: om de $1.000 ligt er bijna altijd een binnen 1R.
- **Macro-blackout.** De gratis Forex Factory-weekkalender levert de belangrijke USD-events: FOMC, CPI, banencijfers. Van 60 minuten vóór tot 60 minuten na zo'n event opent de bot geen nieuwe trades. Dat geldt alleen live; voor backtests is geen historische kalender beschikbaar.

## Liquidatieclusters

Grote groepen liquidatieniveaus trekken de koers vaak aan. Raakt de koers zo'n cluster, dan volgt vaak een snelle uitschieter (een "sweep"), en die stopt posities met een krappe stop uit. Echte liquidatie-heatmaps zijn betaald, dus de bot **schat** ze zelf op dezelfde manier (`tradingagent/liquidity.py`):

1. Elk uur waarin het open interest stijgt, telt als nieuwe posities rond de prijs van dat uur. Stijgt de koers in dat uur, dan vooral longs, anders vooral shorts.
2. Die posities worden verdeeld over 10×, 25×, 50× en 100× leverage, met elk hun eigen liquidatieprijs.
3. Daalt het open interest, dan zijn er posities gesloten en worden alle niveaus naar verhouding kleiner.
4. Is de koers al door een niveau heen gegaan, dan zijn die posities geliquideerd en tellen ze niet meer mee.

Een cluster met minstens 15% van alle geschatte liquidaties binnen ±8% van de koers telt als **groot**. Bij het plaatsen van een order gebruikt de Chart Agent zulke clusters zo:

| Waar ligt het cluster | Wat de bot doet |
|---|---|
| tegen de richting in, binnen 1,5 ATR van de entry | limit-order net voorbij het cluster: instappen óp de sweep (`entry_mode: sweep`) |
| tussen entry en stop, of vlak voorbij de stop | stop voorbij het cluster, zodat een sweep je niet uitstopt (maximaal 1,6× het oorspronkelijke risico) |
| in de richting van de trade, tussen 1R en 1,5× het normale doel | doel net vóór het cluster: winst nemen terwijl de cascade plaatsvindt |

- **Dashboard:** in de Chart-tegel staat een mini-heatmap, met short-liquidaties boven en long-liquidaties onder de koers.
- **Live en backtest:** werkt allebei, met de open-interest-historie van OKX.
- **Schatting:** het blijft een schatting, want exchanges publiceren de echte posities niet.
- **Uitzetten:** `exchange.use_liquidity: false`.

## Lange-termijnvisie (in het achterhoofd van de Review Agent)

In `outlook.targets` staan jouw koersdoelen. Standaard zijn dat:

| Moment | Koers |
|---|---|
| 18-02-2027 | $75.000 |
| april 2028 | $125.000 |
| Q3 2029 | $180.000 |

- **Visie-score.** Uit het verwachte rendement tot het eerstvolgende doel, omgerekend naar 90 dagen, volgt een score van sterk bearish tot sterk bullish. Bij ~$58.800 eind november 2026 is dat **sterk bullish**: +28% in 90 dagen naar $75.000.
- **Reviews.** De Review Agent noteert bij elke trade of hij **mee** of **tegen** je visie in ging. Bij een verliezende trade tegen de visie in stelt hij de diagnose `tegen_visie`. Staat Claude aan, dan krijgt die de visie ook mee, met de opdracht de trade toch op zijn eigen korte-termijnmerites te beoordelen.
- **Segmenten.** Hij houdt `visie:mee` en `visie:tegen` bij, ook per regime. Een combinatie zoals "tegen de visie in tijdens een trend" blokkeert hij alleen als die over minstens 15 trades gemiddeld −0,25R of slechter scoort.
- **Positiegrootte.** Een trade tegen je visie in krijgt 75% van het normale risico (`risk.outlook_against_factor`). Trades mee met je visie krijgen het volle risico.
- **Geen dwang.** De visie dwingt geen trades af en weegt niet mee in de confluence. De bot handelt op minuten tot uren, je visie gaat over jaren.
- **Dashboard:** de visie staat in de Review-tegel.

## Orders en exits

- **Entry met een limit-order (post-only, maker-fee 0,02%)** in plaats van een market-order (taker-fee 0,05%).
  - De order staat op de beste bied- of laatprijs.
  - Is hij na 5 minuten niet gevuld (`entry_timeout_minutes`), dan wordt hij geannuleerd. Een geannuleerde order telt niet mee voor het dagquotum.
  - De backtest vult een limit-order alleen als de prijs er echt doorheen gaat, niet bij alleen aanraken.
- **Eerste winstname bij +1R** (`breakeven_at_r`, leerbaar):
  - de helft (`partial_tp_fraction: 0.5`) gaat eruit met een limit-order;
  - de stop gaat naar break-even;
  - daarna loopt de rest met een **meeschuivende stop** op 1R afstand van de beste prijs (`trail_r`), tot de take-profit of de trailing stop geraakt wordt.
- **Houdtijd:**
  - 24 uur zolang de eerste winstname niet gehaald is;
  - daarna maximaal 72 uur voor het restant.
- **Stop-loss blijft een market-order**, zodat hij altijd uitgevoerd wordt.
- **Herprijzen.** Wordt een directe limit-order niet gevuld en ligt de prijs nog binnen 0,5R, dan plaatst de bot hem één keer opnieuw op de actuele prijs, met dezelfde afstand tot stop en doel. Terugval-orders verlopen gewoon.
- **Funding-kosten** (elke 8 uur, OKX: 00:00, 08:00, 16:00 UTC) tellen mee in het resultaat. Paper en backtest gebruiken de echte funding rate; live haalt de bot de echte betalingen op.
  - Is de funding duur tegen je richting (> 0,03%), dan opent de bot in het kwartier ervoor geen trade.
  - Een positie die nog niet in de plus staat (< 0,3R), sluit hij vlak voor zo'n betaling.
- **Signaalkwaliteit.** Een sterk signaal krijgt het volle risico, een randgeval 60%.
- **Weeklimiet:** $300 verlies per week (vanaf maandag 00:00 in jouw tijdzone), naast de daglimiet van $150. Een nieuwe trade riskeert nooit meer dan wat er die dag of week nog over is.
- **Veilige herstart (live).** Bij het starten vergelijkt de Execution Agent de database met de exchange.
  - Ontbreekt de stop-loss van een open positie, dan plaatst hij die opnieuw.
  - Staat er een onbekende positie open, dan neemt hij die over met een noodstop op 3%.
  - Een positie die tijdens de stilstand gesloten is, rekent hij af met de echte fills.

## Futures-sentiment

Naast de grafieken kijkt de Chart Agent naar drie futures-signalen. OKX levert die gratis, ook historisch voor de backtest:

| Signaal | Betekenis | Effect |
|---|---|---|
| Funding rate | wat longs aan shorts betalen (per 8 uur) | hoog = markt overvol long → licht bearish (en omgekeerd) |
| Open interest (4 uur) | aantal openstaande contracten | stijgend mét de prijsbeweging = bevestiging; dalend = posities worden gesloten, de beweging verzwakt |
| Long/short-verhouding | z-score t.o.v. de laatste ~4 dagen | uitzonderlijk veel longs → contrair bearish |

- Het gemiddelde telt mee voor `w_futures` van de confluence. Dat begint op 5%: een nieuw signaal begint klein en moet zich eerst bewijzen.
- De Review Agent verhoogt dat gewicht als het futures-sentiment de goede kant op wees, en verlaagt het als het ernaast zat.
- Uitzetten kan met `exchange.use_futures_data: false`.

## Nieuws-sentiment

- **Bronnen:** elke 10 minuten haalt de bot crypto-koppen op uit gratis RSS-feeds: CoinDesk, Cointelegraph, Decrypt, The Block en Bitcoin Magazine. Je kunt ze aanpassen onder `news.feeds`.
- **Labelen:** elke kop krijgt het label **bullish**, **bearish** of **neutraal**.
  - Met `llm.enabled: true` en een `ANTHROPIC_API_KEY` doet Claude dat. Die begrijpt ook context, bijvoorbeeld "ETF goedgekeurd" of "rate cuts".
  - Anders gebruikt de bot een woordenlijst, inclusief combinaties zoals "record low" en "rate hike".
  - Koppen die niet over bitcoin of de markt gaan, tellen minder zwaar.
- **Chart Agent:** weegt het nieuws van de laatste 6 uur mee (`w_news`, start 5%, leerbaar). Recentere koppen tellen zwaarder (halveringstijd 2 uur).
- **Review Agent:** kijkt na elke trade naar het nieuws in de 6 uur vóór de entry en tijdens de trade.
  - Was het nieuws bearish bij een verloren long (of bullish bij een short), dan stelt hij de diagnose `nieuws_tegen_trade` en verhoogt hij `w_news`.
  - Wees het nieuws de verkeerde kant op, dan krijgt het minder gewicht.
  - Staat Claude aan, dan krijgt die de koppen ook mee in zijn verliesanalyse.
- **Dashboard:** de laatste koppen staan in de Review-tegel, met ▲ / ▼.
- **Backtest:** historisch nieuws is via RSS niet beschikbaar, dus in backtests telt nieuws niet mee.
- Koppen zijn externe tekst. De bot gebruikt ze alleen als data, nooit als instructie.

## Het dagquotum (minimaal 1, maximaal 5 trades)

Alle tijden hieronder zijn in `schedule.timezone`, standaard `Europe/Brussels`: UTC+1 in de winter, UTC+2 in de zomer. Ook de daglimiet, de weeklimiet en het dashboard gebruiken deze tijdzone. Een vaste afwijking kan ook, zoals `"+01:00"`. Funding-momenten en de handelssessies (Azië, Europa, VS) blijven in UTC; het dashboard toont ze in jouw tijd.


- Maximaal 5 entries per dag (middernacht tot middernacht in `schedule.timezone`, standaard Europe/Brussels), minimaal 60 minuten tussen entries en nooit twee posities tegelijk.
- Tot 18:00 handelt de Chart Agent alleen bij een sterk signaal (`entry_threshold`).
- Is er om **18:00** nog geen trade, dan zakt de drempel naar `fallback_threshold` en vervallen het agreement- en ADX-filter. De positie is dan **half zo groot**.
- Vanaf **21:00** ("last call") is de richting van de confluence genoeg. De bot handelt dan nog steeds **nooit tegen de 4h/1D-trend in** en stapt niet in bij extreme volatiliteit.
- De Execution Agent kan ook een verplichte trade weigeren, bijvoorbeeld als de dagverlieslimiet bereikt is. Het minimum is dus een doel en geen harde garantie. Dat is bewust zo: de bot neemt geen onverantwoorde trade alleen om een quotum te halen.

## Hoe de Review Agent bijstuurt

Na een verlies (≤ −0,3R) zoekt de Review Agent naar deze patronen. Hij **leert in batches**: een diagnose leidt pas tot bijsturing als hij **3 keer voorkomt in de laatste 10 trades** (sinds de vorige bijsturing voor die diagnose). Eén losse verliestrade is meestal ruis. In het dashboard zie je de teller per diagnose, bijvoorbeeld "stop te krap 2/3".

| Diagnose | Wat zag hij op de grafiek | Bijsturing van de Chart Agent |
|---|---|---|
| `stop_te_krap` | SL geraakt, daarna haalde de prijs alsnog het TP-niveau | `sl_atr_mult` +0,15 |
| `verkeerde_richting` | prijs bleef na de stop sterk tegen de trade in lopen | `min_agreement` +0,01 |
| `lage_overtuiging` | entry net boven de drempel, of een dagminimum-trade | `entry_threshold` / `fallback_threshold` omhoog |
| `tegen_htf_trend` | trade tegen de 4h/1D-trend | HTF-filter aan, `w_trend` omhoog |
| `te_volatiel` | instap bij hoge ATR(5m) | `max_entry_atr_pct_5m` omlaag |
| `te_laat_ingestapt` | RSI(15m/1h) al ver in de trade-richting | `overextended_rsi` omlaag, `w_meanrev` omhoog |
| `slechte_timing` | binnen 15 min bijna −1R | `w_momentum` omhoog |
| `zijwaartse_markt` | zwakke trend (lage ADX) | `min_adx_1h` omhoog |
| `winst_weggegeven` | stond ≥0,8R in de plus en eindigde toch in verlies | eerste winstname eerder (`breakeven_at_r` omlaag) |
| `nieuws_tegen_trade` | het nieuws vóór de entry wees de andere kant op | `w_news` omhoog |
| `nieuws_tijdens_trade` | tijdens de trade kwam nieuws tegen de richting uit | alleen genoteerd |

Bij winst of break-even past hij ook dingen aan: `tp_te_dichtbij`, `breakeven_te_vroeg`, en de drempel zakt weer terug.
**Elke aanpassing wordt eerst doorgerekend.** Voordat een parameter verandert, laat de Review Agent de Chart Agent de laatste 20 trades opnieuw beslissen met de nieuwe waarde. Die beslissingen speelt hij af op de echte 1m-candles, met dezelfde ordersimulatie (limit-fill, eerste winstname, trailing stop, fees). Alleen als de nieuwe waarde minstens 0,25R beter had gewerkt, wordt hij doorgevoerd. Anders staat er "verworpen na test" bij de review.

**Exits leren.** Het niveau van de eerste winstname (`breakeven_at_r`), het deel dat er dan uitgaat (`partial_fraction`, start 50%) en de afstand van de meeschuivende stop (`trail_r`, start 1R) zijn leerbaar.
- Elke 10 gesloten trades rekent de Review Agent voor elk van de drie een stap omhoog en omlaag door op de laatste 20 trades.
- Alleen de beste variant wordt overgenomen, en alleen als die minstens 0,25R beter had gewerkt. Eén aanpassing per ronde.
- Elke trade onthoudt zijn eigen waarden, dus een lopende trade verandert niet halverwege.

**Resultaten per segment.** De Review Agent houdt bij hoe trades het doen per richting, sessie (Azië, Europa, VS), regime, modus en verplicht/niet-verplicht. Een combinatie met minstens 15 trades en gemiddeld −0,25R of slechter (bijvoorbeeld "short in de Aziatische sessie") wordt 14 dagen geblokkeerd. Een hele richting, sessie of regime blokkeert hij nooit; dat is te grof en kan in een trendmaand precies de goede kant uitzetten. De segmenten staan in het dashboard.

Daarnaast past hij na **elke** trade de **timeframe-gewichten** en het **futures-gewicht** in kleine stapjes aan. Timeframes die de echte beweging goed voorspelden krijgen meer gewicht, timeframes die ernaast zaten minder.

Veiligheidsregels voor het bijsturen:
- Alleen parameters van de Chart Agent. De risicoparameters van de Execution Agent blijven altijd van jou.
- Alles blijft binnen vaste grenzen (`BOUNDS` in `strategy_params.py`) en verandert in kleine stappen.
- Elke review trekt de parameters die niet aangepast werden 2% terug richting de standaardwaarde. Zo stapelen oude lessen zich niet eindeloos op.
- Elke wijziging komt met reden in de tabel `param_changes` (zie `report`). De huidige stand staat in `data/strategy_params.json`. Gooi dat bestand weg om terug te gaan naar de standaardwaarden.

### Optioneel: Claude-analyse van verliezen

Zet `llm.enabled: true` en `ANTHROPIC_API_KEY`. Bij elk verlies krijgt Claude (`claude-opus-5-5`) de trade, de multi-timeframe snapshot, de metingen en 15m-candles. Hij schrijft in het Nederlands een samenvatting, oorzaken, lessen en voorgestelde aanpassingen. Dit is **alleen advies**: het komt in de review te staan, maar Claude verandert zelf geen parameters. Server-side refusal fallback staat aan (`fallbacks: "default"`).

## Backtest

30 dagen OKX-data (29 okt – 28 nov 2026, BTC overwegend dalend). Beslismoment elke 5 minuten, $2.000 start, risico vanaf 50 USDT per trade:

| Versie | Trades | Winrate | Profit factor | Resultaat | Max DD |
|---|---|---|---|---|---|
| v1: market-orders, vaste TP | 62 | 34% | 1,11 | +$72 | 12,2% |
| v2: limit-orders, eerste winstname + trailing, futures-data | 59 | 63% | 1,60 | +$429 | 12,7% |
| **v3: + regime, terugval-entries, niveaus, funding-kosten, kwaliteit-sizing, weeklimiet, getest leren** | 60 | 60% | 1,31 | **+$226** | **5,8%** |
| v3 zonder leren | 61 | 61% | 1,28 | +$223 | 6,1% |
| v4: + liquidatieclusters (met leren) | 61 | 61% | 1,24 | +$181 | 5,8% |
| v4 zonder leren | 59 | 63% | 1,37 | +$271 | 4,7% |
| v4, max 5 trades per dag (met leren) | 70 | 61% | 1,33 | +$284 | 6,3% |
| **v5: + exits leren, visie in positiegrootte (max 5/dag, met leren)** | 67 | 61% | 1,59 | **+$418** | **5,1%** |

- **Wat v3 anders maakt:** minder rendement dan v2, maar de grootste daling is gehalveerd.
  - Zwakke signalen krijgen minder risico.
  - Funding-kosten tellen nu mee (−$3,62).
  - Regime en terugval-entries samen leverden +$180 op: zonder die twee haalt v3 maar +$44.
- **Wat er tijdens het testen werd bijgesteld:**
  - Ronde getallen blokkeren geen trades meer, omdat ze vrijwel elke trade tegenhielden.
  - Het blokkeren van segmenten is beperkt tot specifieke combinaties. Eerst blokkeerde de Review Agent in deze dalende maand "alle shorts".
- **Liquidatieclusters (v4):** met leren −$45, zonder leren +$48 ten opzichte van v3, en een iets kleinere maximale daling. Dat is niet van toeval te onderscheiden; ze staan standaard aan.
- **v5:** het afstemmen van de exits en de kleinere positie tegen je visie in leverden in deze periode +$134 op ten opzichte van v4 (max 5/dag), met een kleinere maximale daling. Ook dit is één periode van 30 dagen.
- **Het leren** maakt met de doorreken-test geen schade meer: +$226 met tegenover +$223 zonder. Voorheen kostte het soms veel rendement.
- **Niet in de backtest:** nieuws en de macro-kalender, want daarvan zijn geen historische gegevens.

**Let op:** 30 dagen is statistisch veel te weinig. Kleine wijzigingen verschoven het resultaat in deze tests al met honderden dollars. Laat de bot minstens een paar weken in paper-modus draaien voordat je echt geld inzet.

## Tests

```bash
pytest -q
```

De tests draaien zonder netwerk, op synthetische data. Ze dekken de positiegrootte en het risico, de leverage-cap, geweigerde signalen, de dagverlieslimiet en kill switch, de SL/TP/break-even-simulatie (long en short), de diagnoses van de Review Agent, de parametergrenzen, en het dagquotum met cooldown.

## Belangrijk

Dit is software, geen financieel advies. Futures met leverage kunnen snel tot grote verliezen leiden, ook met een stop-loss (gaps, slippage, storingen bij de exchange). Elke strategie die met verplichte trades werkt, neemt per definitie ook zwakkere trades. Zet alleen geld in dat je kunt missen.
