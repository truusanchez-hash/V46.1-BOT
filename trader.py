"""Gestión de riesgo, órdenes en BingX y paper trading."""
import json
import logging
import math
import os
import time
from datetime import datetime, timezone

from bingx import BingX, BingXError
from feeds import to_bx

log = logging.getLogger("trader")


def _floor(x, p):
    m = 10 ** p
    return math.floor(x * m + 1e-9) / m


class Trader:
    def __init__(self, cfg, notify, bx: BingX, feed):
        self.cfg, self.notify, self.bx, self.feed = cfg, notify, bx, feed
        self.paused = False
        self.paper = {}
        self.equity = cfg.paper_equity
        self.last_trade = {}
        self.day, self.day_count = None, 0
        self.stats = {"wins": 0, "losses": 0, "pnl": 0.0}
        self._lev_set = set()
        self._dual = None
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", ".")
        self.path = os.path.join(vol, "v46_state.json")
        self._load()

    @property
    def live(self):
        return self.cfg.trading_enabled and not self.cfg.dry_run

    # ----- estado -----
    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.paper, self.equity = d.get("paper", {}), d.get("equity", self.equity)
            self.stats = d.get("stats", self.stats)
            self.last_trade = d.get("last_trade", {})
            log.info("Estado paper restaurado: %d posiciones, equity %.2f", len(self.paper), self.equity)
        except Exception:
            pass

    def _save(self):
        try:
            with open(self.path, "w") as f:
                json.dump({"paper": self.paper, "equity": self.equity, "stats": self.stats,
                           "last_trade": self.last_trade}, f)
        except Exception as e:  # noqa
            log.debug("no se pudo guardar estado: %s", e)

    # ----- paper: seguimiento SL/TP -----
    async def on_bar(self, sym, bar):
        pos = self.paper.get(sym)
        if not pos:
            return
        _, _, hi, lo, _, _ = bar
        long = pos["side"] == "LONG"
        hit_sl = lo <= pos["sl"] if long else hi >= pos["sl"]
        hit_tp = hi >= pos["tp"] if long else lo <= pos["tp"]
        if not (hit_sl or hit_tp):
            return
        exit_px = pos["sl"] if hit_sl else pos["tp"]  # conservador: SL primero
        gross = (exit_px - pos["entry"]) * pos["qty"] * (1 if long else -1)
        fees = (pos["entry"] + exit_px) * pos["qty"] * self.cfg.fee_pct / 100
        net = gross - fees
        self.equity += net
        self.stats["pnl"] += net
        self.stats["wins" if net > 0 else "losses"] += 1
        del self.paper[sym]
        self._save()
        self.notify.send(f"{'✅' if net > 0 else '❌'} PAPER cerrada {sym} {pos['side']} "
                         f"({'TP' if hit_tp and not hit_sl else 'SL'}) @ {exit_px:.6g}\n"
                         f"PnL {net:+.2f} USDT · Equity {self.equity:.2f}")

    # ----- señal -----
    async def on_signal(self, sym, side, price, atr, t, res):
        cfg = self.cfg
        if not cfg.trading_enabled or self.paused:
            return
        day = datetime.fromtimestamp(t / 1000, timezone.utc).date()
        if day != self.day:
            self.day, self.day_count = day, 0
        if self.day_count >= cfg.max_daily:
            return
        if t - self.last_trade.get(sym, 0) < cfg.cooldown_bars * cfg.bar_ms:
            return
        dist = atr * cfg.sl_atr_mult
        if dist <= 0 or dist >= price:
            return
        sl = price - dist if side == "LONG" else price + dist
        tp = price + dist * cfg.rr if side == "LONG" else price - dist * cfg.rr
        if self.live:
            await self._live(sym, side, price, sl, tp, dist, t)
        else:
            await self._paper(sym, side, price, sl, tp, dist, t)

    def _size(self, equity, price, dist):
        cfg = self.cfg
        qty = equity * cfg.risk_pct / 100 / dist
        cap = equity * cfg.max_margin_pct / 100 * cfg.leverage / price
        return min(qty, cap)

    async def _paper(self, sym, side, price, sl, tp, dist, t):
        if sym in self.paper or len(self.paper) >= self.cfg.max_open:
            return
        qty = self._size(self.equity, price, dist)
        if qty <= 0:
            return
        self.equity -= price * qty * self.cfg.fee_pct / 100
        self.paper[sym] = {"side": side, "entry": price, "sl": sl, "tp": tp, "qty": qty, "t": t}
        self.last_trade[sym] = t
        self.day_count += 1
        self._save()
        self.notify.send(f"📝 PAPER {side} {sym} @ {price:.6g}\nSL {sl:.6g} · TP {tp:.6g} · qty {qty:.6g}\n"
                         f"Riesgo {self.cfg.risk_pct}% · Equity {self.equity:.2f}")

    async def _live(self, sym, side, price, sl, tp, dist, t):
        cfg, bx = self.cfg, self.bx
        bsym = to_bx(sym)
        ct = self.feed.contracts.get(bsym)
        if not ct:
            log.info("%s no existe en BingX, solo alerta", sym)
            return
        try:
            opened = await bx.positions()
            if len(opened) >= cfg.max_open or any(p["symbol"] == bsym for p in opened):
                return
            equity = await bx.equity()
            qty = _floor(self._size(equity, price, dist), ct["qty_prec"])
            if qty <= 0 or qty < ct["min_qty"]:
                self.notify.send(f"⚠️ {sym}: cantidad {qty} bajo el mínimo ({ct['min_qty']}). No opero.")
                return
            if self._dual is None:
                self._dual = (cfg.position_mode == "hedge") if cfg.position_mode != "auto" else await bx.dual_side()
            if bsym not in self._lev_set:
                try:
                    await bx.set_margin(bsym, cfg.margin_mode)
                except BingXError as e:
                    log.debug("margin: %s", e)
                for sd in ("LONG", "SHORT") if self._dual else ("BOTH",):
                    try:
                        await bx.set_leverage(bsym, sd, cfg.leverage)
                    except BingXError as e:
                        log.debug("leverage: %s", e)
                self._lev_set.add(bsym)
            pp = ct["px_prec"]
            ps = side if self._dual else "BOTH"
            buy = side == "LONG"
            await bx.order(symbol=bsym, side="BUY" if buy else "SELL", positionSide=ps,
                           type="MARKET", quantity=qty)
        except Exception as e:  # noqa
            self.notify.send(f"❌ Error abriendo {side} {sym}: {e}")
            return
        self.last_trade[sym] = t
        self.day_count += 1
        close_side = "SELL" if buy else "BUY"
        extra = {} if self._dual else {"reduceOnly": "true"}
        try:
            await bx.order(symbol=bsym, side=close_side, positionSide=ps, type="STOP_MARKET",
                           quantity=qty, stopPrice=round(sl, pp), workingType="MARK_PRICE", **extra)
            await bx.order(symbol=bsym, side=close_side, positionSide=ps, type="TAKE_PROFIT_MARKET",
                           quantity=qty, stopPrice=round(tp, pp), workingType="MARK_PRICE", **extra)
        except Exception as e:  # noqa
            try:
                await bx.order(symbol=bsym, side=close_side, positionSide=ps, type="MARKET",
                               quantity=qty, **extra)
                self.notify.send(f"🛑 No pude colocar SL/TP en {sym} ({e}). Posición CERRADA al instante.")
            except Exception as e2:  # noqa
                self.notify.send(f"🚨 URGENTE: {sym} abierta SIN SL/TP y no pude cerrarla: {e2}. Revisa BingX YA.")
            return
        self.notify.send(f"🚀 {side} {sym} @ ~{price:.6g}\nSL {sl:.6g} · TP {tp:.6g} · qty {qty}\n"
                         f"Riesgo {cfg.risk_pct}% · Apalancamiento {cfg.leverage}x")

    # ----- info -----
    def positions_text(self):
        if self.live:
            return "Modo real: consulta tus posiciones en BingX."
        if not self.paper:
            return "Sin posiciones paper abiertas."
        return "\n".join(f"{s} {p['side']} @ {p['entry']:.6g} SL {p['sl']:.6g} TP {p['tp']:.6g}"
                         for s, p in self.paper.items())
