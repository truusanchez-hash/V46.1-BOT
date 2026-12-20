"""Seguimiento virtual de señales (estadística en R, como la tabla del Pine) y control de ráfagas.

SignalTracker: sigue cada señal enviada hasta que toca SL / TP1 / TP2 y acumula resultados en múltiplos de R
(neto de comisiones). Funciona SIEMPRE, también con TRADING_ENABLED=false, y mientras una señal sigue abierta
no se emite otra en esa moneda (igual que `tradeSide == 0` en el Pine).
SignalBurst: todas las monedas cierran vela a la vez; agrupa las señales de una misma vela y envía solo las mejores.
"""
import asyncio
import json
import logging
import os

log = logging.getLogger("signals")


class SignalTracker:
    def __init__(self, cfg, path=None):
        self.cfg = cfg
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", ".")
        self.path = path or os.path.join(vol, "v46_signals.json")
        self.open = {}
        self.st = {"signals": 0, "sl": 0, "tp1": 0, "tp2": 0, "be": 0, "exp": 0, "closed": 0,
                   "r_gross": 0.0, "r_net": 0.0}
        self.recent = []
        self._load()

    # ---------- persistencia ----------
    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.open = d.get("open", {})
            self.st.update(d.get("st", {}))
            self.recent = d.get("recent", [])[-8:]
            log.info("Seguimiento restaurado: %d abiertas, %d señales históricas", len(self.open), self.st["signals"])
        except Exception:
            pass

    def save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"open": self.open, "st": self.st, "recent": self.recent[-8:]}, f)
            os.replace(tmp, self.path)
        except Exception as e:  # noqa
            log.debug("no se pudo guardar seguimiento: %s", e)

    # ---------- ciclo de vida ----------
    def is_open(self, sym):
        return sym in self.open

    def add(self, sym, r):
        self.open[sym] = {"side": r["side"], "entry": r["entry"], "sl": r["sl"], "sl0": r["sl"],
                          "tp1": r["tp1"], "tp2": r["tp2"], "risk": r["risk"], "t": r["t"], "stage": 0,
                          "banked": 0.0, "tp1_r": r["tp1_r"], "tp2_r": r["tp2_r"]}
        self.st["signals"] += 1
        self.save()

    @staticmethod
    def _r(tr, price):
        return (price - tr["entry"]) / tr["risk"] * (1 if tr["side"] == "LONG" else -1)

    def _fee_r(self, tr):
        return 2 * self.cfg.fee_pct / (tr["risk"] / tr["entry"] * 100)

    def update(self, sym, bar):
        """Procesa una vela cerrada. Devuelve None o {'sym','kind','r','final','text'}."""
        tr = self.open.get(sym)
        if not tr:
            return None
        t, hi, lo, cl = float(bar[0]), float(bar[2]), float(bar[3]), float(bar[4])
        if t <= tr["t"]:
            return None
        long = tr["side"] == "LONG"
        f = self.cfg.tp1_pct / 100.0
        elapsed = (t - tr["t"]) / self.cfg.bar_ms
        maxb = float((getattr(self.cfg, "sniper", None) or {}).get("max_bars", 60))
        hit_sl = (lo <= tr["sl"]) if long else (hi >= tr["sl"])
        hit_tp1 = (hi >= tr["tp1"]) if long else (lo <= tr["tp1"])
        hit_tp2 = (hi >= tr["tp2"]) if long else (lo <= tr["tp2"])
        full2 = f * tr["tp1_r"] + (1 - f) * tr["tp2_r"]

        if tr["stage"] == 0:
            if hit_sl:
                return self._close(sym, tr, "SL", -1.0)
            if hit_tp1:
                self.st["tp1"] += 1
                tr["banked"], tr["stage"], tr["sl"] = f * tr["tp1_r"], 1, tr["entry"]
                if hit_tp2:
                    return self._close(sym, tr, "TP2", full2)
                self.save()
                return {"sym": sym, "kind": "TP1", "r": tr["banked"], "final": False,
                        "text": f"🎯 TP1 {sym} {tr['side']} alcanzado (+{tr['banked']:.2f}R asegurado, SL a break-even)"}
            if elapsed >= maxb:
                return self._close(sym, tr, "EXP", min(max(self._r(tr, cl), -1.0), tr["tp1_r"]))
        else:
            if hit_sl:  # el SL ya está en la entrada
                return self._close(sym, tr, "BE", tr["banked"])
            if hit_tp2:
                return self._close(sym, tr, "TP2", full2)
            if elapsed >= maxb * 2:
                rest = min(max(self._r(tr, cl), 0.0), tr["tp2_r"])
                return self._close(sym, tr, "EXP", tr["banked"] + (1 - f) * rest)
        return None

    def _close(self, sym, tr, kind, gross):
        net = gross - self._fee_r(tr)
        s = self.st
        s["closed"] += 1
        s["r_gross"] += gross
        s["r_net"] += net
        key = {"SL": "sl", "TP2": "tp2", "BE": "be", "EXP": "exp"}[kind]
        s[key] += 1
        del self.open[sym]
        icon = {"SL": "❌", "TP2": "✅", "BE": "➖", "EXP": "⏱"}[kind]
        label = {"SL": "Stop loss", "TP2": "TP2 completo", "BE": "TP1 + break-even", "EXP": "Expirada"}[kind]
        self.recent.append(f"{sym} {tr['side']} {net:+.2f}R ({kind})")
        self.recent = self.recent[-8:]
        self.save()
        return {"sym": sym, "kind": kind, "r": net, "final": True,
                "text": f"{icon} {label}: {sym} {tr['side']} → {net:+.2f}R neto (bruto {gross:+.2f}R)"}

    # ---------- informes ----------
    def stats_text(self):
        s = self.st
        dec = s["tp1"] + s["sl"]
        wr = f"{100 * s['tp1'] / dec:.0f}%" if dec else "n/d"
        avg = f"{s['r_net'] / s['closed']:+.2f}R" if s["closed"] else "n/d"
        lines = [f"📊 Señales emitidas: {s['signals']} · abiertas ahora: {len(self.open)}",
                 f"TP1 {s['tp1']} · SL {s['sl']} · expiradas {s['exp']} → acierto {wr} (TP1 vs SL)",
                 f"Tramo final: TP2 {s['tp2']} · break-even {s['be']}",
                 f"R neto de comisiones: {s['r_net']:+.1f}R · media {avg} por señal cerrada"]
        if self.recent:
            lines.append("Últimas: " + " · ".join(self.recent[-5:]))
        if s["closed"] < 30:
            lines.append("⚠️ Muestra pequeña (<30 cerradas): no saques conclusiones todavía.")
        return "\n".join(lines)

    def short(self):
        s = self.st
        dec = s["tp1"] + s["sl"]
        wr = f"{100 * s['tp1'] / dec:.0f}%" if dec else "n/d"
        return f"señales {s['signals']} · TP1/SL {s['tp1']}/{s['sl']} ({wr}) · {s['r_net']:+.1f}R neto"


class SignalBurst:
    """Agrupa las señales de una misma vela, ordena por puntuación y entrega solo las mejores."""

    def __init__(self, window_s, max_n, deliver):
        self.window, self.max_n, self.deliver = window_s, max_n, deliver
        self.items = []
        self._task = None

    def add(self, sym, r):
        self.items.append((sym, r))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        await asyncio.sleep(self.window)
        items, self.items = self.items, []

        def key(x):
            rv = x[1]["rvol"]
            return (-x[1]["score"], -(rv if rv == rv else 0.0))

        items.sort(key=key)
        n = self.max_n if self.max_n > 0 else len(items)
        try:
            await self.deliver(items[:n], items[n:])
        except Exception:
            log.exception("error entregando señales")

    def close(self):
        if self._task and not self._task.done():
            self._task.cancel()
