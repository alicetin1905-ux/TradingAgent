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
  - het aantal trades vandaag (1–3);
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

Het dashboard leest alleen; het kan niets aan de bot veranderen. Het luistert standaard alleen op je eigen computer. Met `--host 0.0.0.0` open je het ook op je telefoon via je wifi (`http://<ip-van-je-pc>:8050`). Doe dat alleen op je eigen netwerk.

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

## Het dagquotum (minimaal 1, maximaal 3 trades)

- Maximaal 3 entries per UTC-dag, minimaal 60 minuten tussen entries en nooit twee posities tegelijk.
- Tot 18:00 UTC handelt de Chart Agent alleen bij een sterk signaal (`entry_threshold`).
- Is er om **18:00 UTC** nog geen trade, dan zakt de drempel naar `fallback_threshold` en vervallen het agreement- en ADX-filter. De positie is dan **half zo groot**.
- Vanaf **21:00 UTC** ("last call") is de richting van de confluence genoeg. De bot handelt dan nog steeds **nooit tegen de 4h/1D-trend in** en stapt niet in bij extreme volatiliteit.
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
Daarnaast past hij na **elke** trade de **timeframe-gewichten** en het **futures-gewicht** in kleine stapjes aan. Timeframes die de echte beweging goed voorspelden krijgen meer gewicht, timeframes die ernaast zaten minder.

Veiligheidsregels voor het bijsturen:
- Alleen parameters van de Chart Agent. De risicoparameters van de Execution Agent blijven altijd van jou.
- Alles blijft binnen vaste grenzen (`BOUNDS` in `strategy_params.py`) en verandert in kleine stappen.
- Elke review trekt de parameters die niet aangepast werden 2% terug richting de standaardwaarde. Zo stapelen oude lessen zich niet eindeloos op.
- Elke wijziging komt met reden in de tabel `param_changes` (zie `report`). De huidige stand staat in `data/strategy_params.json`. Gooi dat bestand weg om terug te gaan naar de standaardwaarden.

### Optioneel: Claude-analyse van verliezen

Zet `llm.enabled: true` en `ANTHROPIC_API_KEY`. Bij elk verlies krijgt Claude (`claude-opus-5-5`) de trade, de multi-timeframe snapshot, de metingen en 15m-candles. Hij schrijft in het Nederlands een samenvatting, oorzaken, lessen en voorgestelde aanpassingen. Dit is **alleen advies**: het komt in de review te staan, maar Claude verandert zelf geen parameters. Server-side refusal fallback staat aan (`fallbacks: "default"`).

## Backtest

30 dagen OKX-data (29 okt – 28 nov 2026, BTC overwegend dalend). Beslismoment elke 5 minuten, $2.000 start, adaptief risico vanaf 50 USDT per trade:

| Versie | Trades | Winrate | Profit factor | Resultaat | Fees | Max DD |
|---|---|---|---|---|---|---|
| Oud: market-orders, vaste TP (met leren) | 62 | 34% | 1,11 | +$71,59 | $173 | 12,2% |
| Oud (zonder leren) | 70 | 36% | 1,18 | +$153,36 | — | 14,1% |
| **Nu: limit-orders, eerste winstname + trailing, futures-data, batch-leren** | 59 | 63% | 1,60 | **+$429,21** | $156 | 12,7% |
| Nu (zonder leren) | 68 | 62% | 1,45 | +$406,35 | $193 | 9,5% |

Wat elk onderdeel deed (nieuwe versie, met leren):
- **zonder limit-orders** (market): −$15;
- **zonder eerste winstname/trailing**: −$89.

Die twee onderdelen leveren dus het meeste op. Het effect van de futures-data en van het leren wisselde sterk per variant (van +$130 tot +$586). Op 30 dagen is dat niet van toeval te onderscheiden. Nieuws telt in backtests niet mee, omdat er geen historische koppen zijn.

**Let op:** 30 dagen is statistisch veel te weinig. Draai zelf langere backtests (`--days 90` of meer) en laat de bot minstens een paar weken in paper-modus draaien voordat je echt geld inzet.

## Tests

```bash
pytest -q
```

De tests draaien zonder netwerk, op synthetische data. Ze dekken de positiegrootte en het risico, de leverage-cap, geweigerde signalen, de dagverlieslimiet en kill switch, de SL/TP/break-even-simulatie (long en short), de diagnoses van de Review Agent, de parametergrenzen, en het dagquotum met cooldown.

## Belangrijk

Dit is software, geen financieel advies. Futures met leverage kunnen snel tot grote verliezen leiden, ook met een stop-loss (gaps, slippage, storingen bij de exchange). Elke strategie die met verplichte trades werkt, neemt per definitie ook zwakkere trades. Zet alleen geld in dat je kunt missen.
