"""V46 Bot: escáner de todas las monedas -> Telegram (+ BingX opcional)."""
import asyncio
import logging
import time

import aiohttp
import numpy as np

import config
import engine
import sniper
from bingx import BingX
from feeds import Feed
from notify import Notifier
from signals import SignalBurst, SignalTracker
from trader import Trader

VERSION = "sniper-2 · WS /market · 2026-12-20"
log = logging.getLogger("v46")

QUIET = ("operación abierta", "enfriamiento")   # bloqueos que no son 'ajustables'


async def main():
    cfg = config.load()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("V46 Bot %s | estrategia=%s TF=%s", VERSION, cfg.strategy, cfg.timeframe)
    if cfg.strategy == "sniper" and cfg.timeframe != "3m":
        log.warning("Sniper está calibrado para TIMEFRAME=3m (ahora %s). Revisa la variable TIMEFRAME.", cfg.timeframe)
    conn = aiohttp.TCPConnector(limit=60, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=conn) as session:
        feed = Feed(cfg, session)
        notify = Notifier(cfg, session)
        bx = BingX(cfg, session)
        trader = Trader(cfg, notify, bx, feed)
        tracker = SignalTracker(cfg)
        selected = engine.selected_events(cfg.alert_selection, cfg.long_triggers, cfg.short_triggers)

        store, mem, scores = {}, {}, {}
        queue = asyncio.Queue()
        stats = {"bars": 0, "last": 0.0, "start": time.time(), "signals": 0, "errors": 0}
        near = {}   # filtro -> veces que fue el único/uno de los dos que impidió una señal (desde el último informe)

        log.info("Obteniendo lista de monedas…")
        syms = await feed.universe()
        if cfg.trading_enabled:
            await feed.load_contracts()
        log.info("Universo: %d símbolos (%s)", len(syms), feed.source)
        if not syms:
            raise SystemExit("No hay símbolos. Baja MIN_QUOTE_VOLUME o revisa SYMBOLS.")
        log.info("Descargando histórico…")
        store.update(await feed.warmup(syms))
        syms = [s for s in syms if s in store]
        for s in syms:
            mem[s] = {}
        log.info("Listo: %d símbolos con histórico (fuente %s)", len(syms), feed.source)

        keep = cfg.history_bars + 100

        def get_last(s):
            a = store.get(s)
            return a[-1, 0] if a is not None and len(a) else 0.0

        async def on_candle(sym, row):
            try:
                arr = store.get(sym)
                if arr is None:
                    return
                last = arr[-1, 0]
                if row[0] <= last:
                    return
                if row[0] > last + cfg.bar_ms:  # hueco: rellenar por REST
                    try:
                        need = int((row[0] - last) / cfg.bar_ms) + 2
                        for r in await feed.recent(sym, min(need, 300)):
                            if r[0] > store[sym][-1, 0] and r[0] < row[0]:
                                store[sym] = np.vstack((store[sym], r))
                    except Exception as e:  # noqa
                        log.debug("relleno %s: %s", sym, e)
                store[sym] = np.vstack((store[sym], row))[-keep:]
                queue.put_nowait(sym)
            except Exception:
                stats["errors"] += 1
                log.exception("error guardando vela de %s", sym)

        # ---------------- entrega de señales (ordenadas y limitadas por vela) ----------------
        async def deliver(keep_, dropped):
            perp = feed.source == "bingx" or cfg.binance_market == "futures"
            for sym, r in keep_:
                sniper.commit(mem[sym], r)
                tracker.add(sym, r)
                stats["signals"] += 1
                log.info("SEÑAL %s %s entrada %.6g SL %.6g TP1 %.6g puntuación %.0f (%s)", r["side"], sym,
                         r["entry"], r["sl"], r["tp1"], r["score"], r["trigger"])
                link = sniper.tv_link(sym, cfg.timeframe, feed.source, perp) if cfg.tv_link else None
                notify.send(sniper.format_signal(sym, cfg.timeframe, r, link))
                try:
                    await trader.on_signal(sym, r["side"], r["entry"], r["atr"], r["t"], r,
                                           plan=(r["sl"], r["tp1"], r["tp2"]))
                except Exception:
                    stats["errors"] += 1
                    log.exception("el trader falló con %s", sym)
            if dropped:
                names = ", ".join(f"{s} {r['score']:.0f}" for s, r in dropped[:12])
                log.info("%d señales omitidas por MAX_SIGNALS_PER_BAR: %s", len(dropped), names)
                notify.send(f"➕ {len(dropped)} señales más en esta vela (límite {cfg.signals_per_bar}): {names}")

        burst = SignalBurst(cfg.signal_window_s, cfg.signals_per_bar, deliver)

        async def process(sym):
            arr = store[sym]
            stats["bars"] += 1
            stats["last"] = time.time()
            if stats["bars"] == 1:
                log.info("Primera vela cerrada recibida (%s). El flujo de datos funciona.", sym)
            await trader.on_bar(sym, arr[-1])
            if cfg.strategy == "sniper":
                ev = tracker.update(sym, arr[-1])
                if ev and cfg.notify_results:
                    notify.send(ev["text"])
                r = sniper.evaluate(arr, cfg, mem[sym], busy=tracker.is_open(sym))
                if not r:
                    return
                scores[sym] = r
                if r["side"]:
                    burst.add(sym, r)
                elif r["long_trig"] or r["short_trig"]:   # casi-señales: qué filtro las frena
                    if r["long_trig"] and not r["short_trig"]:
                        bl = r["block_long"]
                    elif r["short_trig"] and not r["long_trig"]:
                        bl = r["block_short"]
                    else:
                        bl = r["block_long"] if r["long_score"] >= r["short_score"] else r["block_short"]
                    if 0 < len(bl) <= 2 and not any(b in QUIET for b in bl):
                        for b in bl:
                            near[b] = near.get(b, 0) + 1
                return
            res = engine.analyze(arr, cfg.params, mem[sym], cfg.bar_ms)
            if not res:
                return
            scores[sym] = res
            side = engine.decide(res["events"], res, cfg)
            shown = [e for e in res["events"] if e[0] in selected]
            if shown:
                notify.send(engine.format_alert(sym, cfg.timeframe, shown, res, side))
            if side:
                stats["signals"] += 1
                await trader.on_signal(sym, side, res["close"], res["atr"], res["t"], res)

        async def worker():
            while True:
                sym = await queue.get()
                try:
                    await process(sym)
                except Exception:
                    stats["errors"] += 1
                    log.exception("error procesando %s", sym)
                await asyncio.sleep(0)  # cede el bucle: mantiene vivos WebSocket y Telegram

        def near_text():
            if not near:
                return "sin datos aún"
            return ", ".join(f"{k} ×{v}" for k, v in sorted(near.items(), key=lambda kv: -kv[1])[:6])

        async def heartbeat():
            prev, since_tg = 0, 0.0
            while True:
                await asyncio.sleep(300)
                since_tg += 5
                idle = (time.time() - stats["last"]) / 60 if stats["last"] else (time.time() - stats["start"]) / 60
                mute = idle > 3 * cfg.bar_ms / 60000
                log.info("ESTADO datos=%s msgs=%d velas=%d (+%d) señales=%d errores=%d sin_velas=%.1f min | %s | casi: %s",
                         feed.mode, feed.msgs, stats["bars"], stats["bars"] - prev, stats["signals"], stats["errors"],
                         idle, tracker.short(), near_text())
                if mute:
                    log.error("NO LLEGAN VELAS desde hace %.0f min. Revisa región de Railway / endpoint de Binance.", idle)
                tracker.save()
                if cfg.heartbeat_min > 0 and since_tg >= cfg.heartbeat_min:
                    since_tg = 0
                    warn = f"\n⚠️ Sin velas nuevas hace {idle:.0f} min: revisa los logs de Railway." if mute else ""
                    notify.send(f"💓 Bot vivo · {cfg.timeframe} · {len(syms)} monedas · datos {feed.mode}\n"
                                f"Velas procesadas +{stats['bars'] - prev} · errores {stats['errors']}\n"
                                f"{tracker.short()}\n"
                                f"Casi-señales frenadas por: {near_text()}{warn}")
                    near.clear()
                prev = stats["bars"]

        async def universe_loop():
            """Añade monedas recién listadas (cada UNIVERSE_REFRESH_H horas) sin reiniciar."""
            if cfg.universe_refresh_h <= 0 or cfg.symbols != ["ALL"]:
                return
            while True:
                await asyncio.sleep(cfg.universe_refresh_h * 3600)
                try:
                    new = [s for s in await feed.universe() if s not in store]
                    if not new:
                        continue
                    data = await feed.warmup(new)
                    add = [s for s in new if s in data]
                    if not add:
                        continue
                    for s in add:
                        store[s] = data[s]
                        mem[s] = {}
                        syms.append(s)
                    feed.add_symbols(add)
                    log.info("Universo actualizado: +%d monedas nuevas (%s)", len(add), ", ".join(add[:10]))
                except Exception:
                    log.exception("refresco del universo")

        async def on_switch(n, kind="bingx"):
            if kind == "rest":
                notify.send("⚠️ El WebSocket de Binance no entrega velas. Uso sondeo REST de Binance "
                            f"({n} monedas): las señales llegan unos segundos después del cierre de vela.")
            else:
                notify.send(f"⚠️ Binance bloquea la región de este servidor. Uso BingX por sondeo ({n} monedas). "
                            "Para WebSocket, cambia la región de Railway a Europa o Singapur.")

        async def on_command(chat, text):
            cmd = text.split()[0].split("@")[0].lower()
            if cfg.tg_chat and chat != cfg.tg_chat:
                return "No autorizado." if cmd == "/start" else None
            if cmd == "/start":
                return (f"Tu chat_id es {chat}. " + ("" if cfg.tg_chat else "Ponlo en TELEGRAM_CHAT_ID y reinicia.")
                        + "\nComandos: /status /stats /why [MONEDA] /top /positions /test /pause /resume")
            if cmd == "/status":
                up = (time.time() - stats["start"]) / 3600
                return (f"Versión {VERSION}\n"
                        f"Monedas: {len(syms)} · TF {cfg.timeframe} · Fuente {feed.source} · datos {feed.mode} "
                        f"({feed.msgs} msgs WS)\n"
                        f"Velas procesadas: {stats['bars']} · activo {up:.1f} h · errores {stats['errors']}\n"
                        f"Estrategia: {cfg.strategy} · {tracker.short()}\n"
                        f"Trading: {'ON' if cfg.trading_enabled else 'OFF'} · "
                        f"{'REAL' if trader.live else 'PAPER/DRY'} · {'PAUSADO' if trader.paused else 'activo'}\n"
                        f"Paper: equity {trader.equity:.2f} · abiertas {len(trader.paper)} · "
                        f"W/L {trader.stats['wins']}/{trader.stats['losses']} · PnL {trader.stats['pnl']:+.2f}")
            if cmd == "/stats":
                return tracker.stats_text()
            if cmd == "/test":
                return ("✅ Telegram funciona. El bot está recibiendo velas." if stats["bars"]
                        else "✅ Telegram funciona, pero aún no llegó ninguna vela cerrada.")
            if cmd == "/why":
                parts = text.split()
                if len(parts) > 1 and cfg.strategy == "sniper":
                    sym = parts[1].upper().replace("-", "")
                    if not sym.endswith("USDT"):
                        sym += "USDT"
                    return sniper.why_text(sym, scores[sym]) if sym in scores else f"Sin datos de {sym}."
                return "Casi-señales frenadas por (desde el último informe):\n" + near_text()
            if cmd == "/positions":
                return trader.positions_text()
            if cmd == "/pause":
                trader.paused = True
                return "⏸ Operativa pausada (las alertas siguen)."
            if cmd == "/resume":
                trader.paused = False
                return "▶️ Operativa reanudada."
            if cmd == "/top" and cfg.strategy == "sniper":
                if not scores:
                    return "Aún sin datos."
                lg = sorted(scores.items(), key=lambda kv: -kv[1]["long_score"])[:8]
                sh = sorted(scores.items(), key=lambda kv: -kv[1]["short_score"])[:8]
                return ("🟢 Mayor puntuación LONG:\n" + ", ".join(f"{k} {r['long_score']:.0f}" for k, r in lg)
                        + "\n\n🔴 Mayor puntuación SHORT:\n" + ", ".join(f"{k} {r['short_score']:.0f}" for k, r in sh))
            if cmd == "/top":
                if not scores:
                    return "Aún sin datos."
                srt = sorted(scores.items(), key=lambda kv: kv[1]["confluence"])
                bear = ", ".join(f"{s} {r['confluence']:.0f}" for s, r in srt[:8])
                bull = ", ".join(f"{s} {r['confluence']:.0f}" for s, r in srt[::-1][:8])
                return f"🟢 Mayor confluencia:\n{bull}\n\n🔴 Menor confluencia:\n{bear}"
            return None

        await notify.check()
        if cfg.startup_message:
            filt = ""
            if cfg.strategy == "sniper":
                sn = {**sniper.DEFAULTS, **cfg.sniper}
                filt = (f" (sesgo {sn['htf']}, puntuación ≥{sn['min_score']:g}, ADX ≥{sn['min_adx']:g}, "
                        f"comisiones ≤{sn['max_fee_r']:g}R)")
            notify.send(f"✅ V46 Bot iniciado · {VERSION}\n"
                        f"Monedas: {len(syms)} ({feed.source}"
                        f"{' ' + cfg.binance_market if feed.source == 'binance' else ''}) · TF {cfg.timeframe}\n"
                        f"Estrategia: {cfg.strategy}{filt}\n"
                        f"Alertas: {'solo señales' if cfg.strategy == 'sniper' else cfg.alert_selection} · "
                        f"Trading: {'REAL' if trader.live else ('PAPER' if cfg.trading_enabled else 'OFF')}")

        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(notify.run_sender())
                tg.create_task(worker())
                tg.create_task(heartbeat())
                tg.create_task(universe_loop())
                tg.create_task(notify.run_commands(on_command))
                tg.create_task(feed.stream(syms, on_candle, get_last, on_switch))
        except Exception as e:
            await notify.send_now(f"⚠️ El bot tuvo un error interno y se reinicia solo: {e!r}"[:500])
            raise
        finally:
            burst.close()
            tracker.save()


async def supervise():
    """Si algo falla, el bot se reinicia por dentro en vez de morir (Railway solo reinicia 10 veces)."""
    fails = 0
    while True:
        t0 = time.time()
        try:
            await main()
            return
        except Exception:
            logging.getLogger("v46").exception("El bot se detuvo por un error. Reinicio interno en unos segundos")
        fails = fails + 1 if time.time() - t0 < 600 else 1
        await asyncio.sleep(min(300, 10 * fails))


def run():
    try:
        asyncio.run(supervise())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
