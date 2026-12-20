# V46 Bot — Escáner de todas las monedas → Telegram + BingX

Lee velas cerradas de **todas las monedas USDT** de Binance (WebSocket) o BingX, calcula estructura (rupturas, retests,
reacciones), liquidez (barridos), divergencias RSI, cruces de medias/MACD/DMI y una **confluencia 0–100**, y avisa por
**Telegram**. Opcionalmente opera en **BingX** (paper trading integrado).

> ⚠️ Software, no asesoramiento financiero. Sin backtest. Empieza en `TRADING_ENABLED=false`, luego `DRY_RUN=true`, luego demo VST y solo después dinero real con poco riesgo.

## Por qué NO llegaban señales (causa real)
Desde el **23-04-2026 Binance retiró las URLs antiguas del WebSocket de futuros** (`/stream`, `/ws`). Esas rutas aún aceptan la conexión (en los logs sale «WebSocket Binance conectado») pero **ya no envían ninguna vela**, así que el bot quedaba vivo y mudo. Ahora las velas se leen de `wss://fstream.binance.com/market/stream`. Además hay un **vigilante**: si un WebSocket conecta pero no entrega datos en 45 s, lo reinicia y, si persiste, pasa a sondeo REST de Binance y avisa por Telegram.
Al arrancar, el bot también comprueba Telegram (`TELEGRAM OK` o el motivo exacto en los logs) y cada 5 min escribe una línea `ESTADO ...` en los logs de Railway.

## Estrategia SNIPER 3m (por defecto)
`STRATEGY=sniper` porta a Python el indicador **V46 SNIPER 3m LITE**: sesgo 15m (EMA20/50), EMA 9/20, disparadores (rebote en EMA, barrido, reacción en soporte/resistencia, ruptura con volumen, micro-barrido, VWAP, divergencia RSI en las últimas 3 velas), puntuación ≥ 70, ADX ≥ 18, volumen relativo y presión compradora real (taker-buy de Binance), anti-persecución, SL estructural (0,8–2,5 ATR), TP1 1,5R (cierra 50% y SL a break-even) y TP2 3R.
Cada señal llega a Telegram con entrada/SL/TP1/TP2, comisiones en R y enlace a TradingView.
**En Railway debes poner `TIMEFRAME=3m` y `HISTORY_BARS=600`** (si la variable antigua dice 15m, manda sobre el valor por defecto).

### Qué añade esta versión (sniper-2)
- **Seguimiento de señales (`/stats`)**: cada señal se sigue hasta SL / TP1 / TP2 y se acumula el resultado en R **neto de comisiones**, también con `TRADING_ENABLED=false`. Mientras una señal siga abierta no se emite otra en esa moneda (igual que el Pine). Se guarda en el volumen de Railway.
- **Filtro de comisiones** (`SNIPER_MAX_FEE_R=0.30`): con 0,05 % por lado, una señal con SL de 0,1 % pierde media R solo en comisiones. Descarta las de riesgo demasiado pequeño (suele afectar a BTC/ETH en 3m). Ponlo a `0` para desactivarlo.
- **Límite por vela** (`MAX_SIGNALS_PER_BAR=8`): todas las monedas cierran vela a la vez; se envían las de mayor puntuación y un aviso con el resto.
- **Monedas nuevas** cada `UNIVERSE_REFRESH_H` horas, sin reiniciar.
- **Más robusto**: el bot se reinicia por dentro si algo falla (Railway solo reinicia 10 veces), un mensaje corrupto no tumba el WebSocket, y el error 409 de Telegram durante un redespliegue ya no satura la API.
- **Diagnóstico**: `/why MONEDA` (qué filtro bloquea), `/why` (qué filtros frenan más casi-señales), `/status` (con versión), `/test`, línea `ESTADO` cada 5 min en los logs y «bot vivo» en Telegram cada `HEARTBEAT_MIN`.

## Por qué fallaba (`No module named v46bot`)
La carpeta `v46bot/` no estaba en el repositorio. Esta versión es **plana**: todos los `.py` están en la raíz y se arranca con `python main.py`. No hay carpetas.

## Subir a GitHub (todos los archivos en la raíz del repo)
1. Descomprime el ZIP y sube **todos** los archivos al repositorio (Add file → Upload files). Sustituye los antiguos.
2. Renombra `_gitignore` → `.gitignore` si quieres (opcional). `_env.example` es solo plantilla.
3. Railway redespliega solo. En **Deploy Logs** debes ver `Universo: N símbolos` y `WebSocket Binance conectado`.

## Variables en Railway
Copia `_env.example` al editor Raw de **Variables** y rellena al menos `TELEGRAM_BOT_TOKEN`. Escribe `/start` a tu bot para obtener el `TELEGRAM_CHAT_ID`, ponlo y reinicia.

**Región:** Settings → Deploy → *Europe West (Amsterdam)* o *Asia Southeast (Singapore)*. Binance Futures da HTTP 451 desde EE. UU.; si pasa, el bot cambia solo a BingX por sondeo (más lento, solo recomendable con TIMEFRAME ≥ 15m).

## Cobertura de monedas
- `SYMBOLS=ALL` (por defecto): todos los perpetuos USDT con volumen 24h ≥ `MIN_QUOTE_VOLUME` (3 M).
- `MIN_QUOTE_VOLUME=0` y `MAX_SYMBOLS=0` = absolutamente todas. `MAX_SYMBOLS=100` limita a las 100 de más volumen.
- Para ahorrar CPU/RAM en Railway, mantén `TIMEFRAME=15m` o superior y un límite de monedas.

## Eventos (18)
Structure: Bullish Breakout, Bearish Breakdown, Bullish/Bearish Retest, Support/Resistance Reaction · Liquidity: Downside/Upside Sweep · Divergence: Bullish/Bearish RSI · Moving Averages: Golden/Death Cross, Price Cross Above/Below EMA200 · MACD: Bullish/Bearish Cross · ADX and DMI: Bullish/Bearish Cross.
`ALERT_SELECTION=Triggers` (por defecto) solo avisa de los eventos que disparan operaciones; `All` avisa de todos (mucho volumen con muchas monedas).

## Estrategia de trading (configurable)
LONG con un evento de `LONG_TRIGGERS` y confluencia ≥ 60; SHORT con `SHORT_TRIGGERS` y confluencia ≤ 40; si hay ambos en la misma vela no opera. Stop = ATR × 1.5, TP = riesgo × 2, tamaño = `RISK_PCT`% del equity / distancia al stop. Si no se puede colocar SL/TP tras abrir, cierra al instante.

## Comandos de Telegram
`/start` `/status` `/stats` `/why [MONEDA]` `/top` `/positions` `/test` `/pause` `/resume`

## Notas honestas
- El código fuente original de `v46bot` no estaba en los archivos recibidos, así que esto es una **reimplementación**: la lógica es equivalente en espíritu pero **no idéntica** al Pine original (18 eventos en lugar de 35; sin Price Meter ni eventos intrabarra "Reached").
- Medias, VWAP y perfil de volumen se calculan sobre el timeframe configurado.
- El estado del paper trading se guarda en el volumen de Railway si existe (`RAILWAY_VOLUME_MOUNT_PATH`), si no se pierde al reiniciar.
- El cliente de BingX sigue su API v2 pública; pruébalo en la demo VST antes de usar dinero real.

## Local
```bash
pip install -r requirements.txt
cp _env.example .env
python main.py
python smoke_test.py   # prueba offline
```
