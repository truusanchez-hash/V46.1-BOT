"""Prueba offline con datos sintéticos (sin red): python smoke_test.py"""
import asyncio
import os
import tempfile
import time

import numpy as np

import config
import engine
import sniper
from signals import SignalBurst, SignalTracker
from trader import Trader


class N:
    def __init__(self): self.msgs = []
    def send(self, t, chat=None): self.msgs.append(t)


def synth(n=900, seed=1, bar=180_000):
    r = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(r.normal(0, 0.0025, n) + 0.0006 * np.sin(np.arange(n) / 40)))
    o = np.concatenate(([c[0]], c[:-1]))
    h = np.maximum(o, c) * (1 + r.uniform(0, 0.0025, n))
    l = np.minimum(o, c) * (1 - r.uniform(0, 0.0025, n))
    v = r.uniform(100, 1000, n) * (1 + 2 * (r.random(n) > 0.9))
    tb = v * np.clip(0.5 + 0.35 * np.sign(c - o) * r.random(n) + r.normal(0, 0.1, n), 0, 1)
    t = 1_700_000_000_000 + np.arange(n) * bar
    return np.column_stack((t, o, h, l, c, v, tb))


def mkcfg():
    cfg = config.load()
    cfg.timeframe = "3m"
    cfg.trading_enabled, cfg.dry_run = True, True
    return cfg


# ------------------------------------------------------------------ seguimiento de señales
def test_tracker():
    cfg = mkcfg()
    T0 = 1_700_000_000_000
    bar = cfg.bar_ms

    def sig(side="LONG"):
        s = 1 if side == "LONG" else -1
        return {"side": side, "entry": 100.0, "sl": 100.0 - s, "tp1": 100.0 + 1.5 * s, "tp2": 100.0 + 3 * s,
                "risk": 1.0, "t": T0, "tp1_r": 1.5, "tp2_r": 3.0}

    def b(i, hi, lo, cl=100.0):
        return [T0 + i * bar, 100.0, hi, lo, cl, 1.0, 0.5]

    def run(side, bars):
        tr = SignalTracker(cfg, path=os.path.join(tempfile.mkdtemp(), "s.json"))
        tr.add("X", sig(side))
        last = None
        for bb in bars:
            ev = tr.update("X", bb)
            if ev:
                last = ev
        return tr, last

    fee = 0.1  # 2 * 0.05% / 1% de riesgo
    # la propia vela de la señal no cuenta
    tr = SignalTracker(cfg, path=os.path.join(tempfile.mkdtemp(), "s.json")); tr.add("X", sig())
    assert tr.update("X", b(0, 200, 1)) is None and tr.is_open("X")
    # SL
    tr, ev = run("LONG", [b(1, 100.5, 98.9)]); assert ev["kind"] == "SL" and abs(ev["r"] - (-1 - fee)) < 1e-9
    # TP1 y luego break-even
    tr, ev = run("LONG", [b(1, 101.6, 100.2), b(2, 100.5, 99.9)])
    assert ev["kind"] == "BE" and abs(ev["r"] - (0.75 - fee)) < 1e-9 and tr.st["tp1"] == 1
    # TP1 y luego TP2
    tr, ev = run("LONG", [b(1, 101.6, 100.2), b(2, 103.2, 101.0)])
    assert ev["kind"] == "TP2" and abs(ev["r"] - (2.25 - fee)) < 1e-9
    # TP1 y TP2 en la misma vela
    tr, ev = run("LONG", [b(1, 103.5, 100.5)]); assert ev["kind"] == "TP2" and abs(ev["r"] - (2.25 - fee)) < 1e-9
    # SL y TP1 en la misma vela -> SL (conservador)
    tr, ev = run("LONG", [b(1, 101.6, 98.5)]); assert ev["kind"] == "SL"
    # expiración
    tr, ev = run("LONG", [b(i, 100.5, 99.5, 100.4) for i in range(1, 62)])
    assert ev["kind"] == "EXP" and abs(ev["r"] - (0.4 - fee)) < 1e-9 and not tr.is_open("X")
    # SHORT
    tr, ev = run("SHORT", [b(1, 101.2, 99.5)]); assert ev["kind"] == "SL"
    tr, ev = run("SHORT", [b(1, 99.8, 98.4), b(2, 99.0, 96.9)])
    assert ev["kind"] == "TP2" and abs(ev["r"] - (2.25 - fee)) < 1e-9
    # estadística y persistencia
    tr, _ = run("LONG", [b(1, 101.6, 100.2), b(2, 103.2, 101.0)])
    tr.add("Y", {**sig(), "t": T0 + 10 * bar})
    tr2 = SignalTracker(cfg, path=tr.path)
    assert tr2.st["tp2"] == 1 and tr2.is_open("Y") and abs(tr2.st["r_net"] - 2.15) < 1e-9
    assert "TP2 1" in tr2.stats_text()
    print("  tracker: SL, TP1+BE, TP2, misma vela, expiración, short y persistencia OK")


# ------------------------------------------------------------------ límite por vela
async def test_burst():
    got = []

    async def deliver(keep, dropped):
        got.append(([s for s, _ in keep], [s for s, _ in dropped]))

    b = SignalBurst(0.05, 3, deliver)
    for s, sc in (("A", 72), ("B", 90), ("C", 81), ("D", 75), ("E", 70)):
        b.add(s, {"score": sc, "rvol": 1.0})
    await asyncio.sleep(0.2)
    assert got == [(["B", "C", "D"], ["A", "E"])], got
    b.add("Z", {"score": 71, "rvol": float("nan")})   # rvol NaN no rompe el orden
    await asyncio.sleep(0.2)
    assert got[1] == (["Z"], [])
    print("  límite por vela: orden por puntuación y descarte OK")


# ------------------------------------------------------------------ motor Sniper
def test_sniper():
    cfg = mkcfg()
    a = synth(seed=30)
    first_sig = None
    for end in range(600, 900):
        r = sniper.evaluate(a[:end], cfg, {})
        if r["side"]:
            first_sig = (end, r); break
    assert first_sig, "no hubo señal"
    end, r = first_sig
    # operación abierta bloquea
    rb = sniper.evaluate(a[:end], cfg, {}, busy=True)
    assert rb["side"] is None and "operación abierta" in (rb["block_long"] + rb["block_short"])
    # commit activa el enfriamiento
    mem = {}
    sniper.commit(mem, r)
    r2 = sniper.evaluate(a[:end], cfg, mem)
    assert r2["side"] is None and "enfriamiento" in (r2["block_long"] + r2["block_short"])
    # filtro de comisiones: con comisiones enormes se bloquea; desactivado, pasa
    cfg.fee_pct = 5.0
    rf = sniper.evaluate(a[:end], cfg, {})
    assert rf["side"] is None and any(x.startswith("comisiones") for x in rf["block_long"] + rf["block_short"])
    cfg.sniper = {"max_fee_r": 0}
    assert sniper.evaluate(a[:end], cfg, {})["side"] == r["side"]
    # con 0.05%/lado el nº de señales no debe desplomarse en datos volátiles
    cfg = mkcfg()
    n_all = n_fee = 0
    cfg.sniper = {"max_fee_r": 0}
    for seed in range(1, 9):
        a = synth(seed=seed); m = {}
        for e in range(600, 900):
            n_all += bool(sniper.evaluate(a[:e], cfg, m)["side"])
    cfg.sniper = {}
    for seed in range(1, 9):
        a = synth(seed=seed); m = {}
        for e in range(600, 900):
            n_fee += bool(sniper.evaluate(a[:e], cfg, m)["side"])
    print(f"  sniper: busy/commit/comisiones OK · señales sin filtro de comisiones {n_all} -> con filtro {n_fee}")
    txt = sniper.format_signal("TESTUSDT", "3m", r, sniper.tv_link("TESTUSDT", "3m"))
    assert "TESTUSDT" in txt and "tradingview.com" in txt and "comisiones" in txt
    print(txt)


# ------------------------------------------------------------------ simulación completa
async def test_flow():
    cfg = mkcfg()
    tr = Trader(cfg, N(), None, None)
    tr.path = "/tmp/v46_test_state.json"; tr.paper = {}
    tracker = SignalTracker(cfg, path="/tmp/v46_test_signals.json"); tracker.open = {}
    tracker.st = {k: (0.0 if k.startswith("r_") else 0) for k in tracker.st}
    sigs, dt, calls = 0, 0.0, 0
    for seed in range(1, 31):
        a = synth(seed=seed); mem = {}
        for end in range(600, 900):
            tracker.update(f"S{seed}", a[end - 1])
            t0 = time.perf_counter()
            r = sniper.evaluate(a[:end], cfg, mem, busy=tracker.is_open(f"S{seed}"))
            dt += time.perf_counter() - t0; calls += 1
            assert r is not None
            await tr.on_bar(f"S{seed}", a[end - 1])
            if r["side"]:
                sigs += 1
                sniper.commit(mem, r); tracker.add(f"S{seed}", r)
                s = 1 if r["side"] == "LONG" else -1
                assert s * (r["tp2"] - r["tp1"]) > 0 and s * (r["tp1"] - r["entry"]) > 0 and s * (r["entry"] - r["sl"]) > 0
                await tr.on_signal(f"S{seed}", r["side"], r["entry"], r["atr"], r["t"], r,
                                   plan=(r["sl"], r["tp1"], r["tp2"]))
    print(f"  flujo: {calls} evaluaciones a {dt / calls * 1000:.1f} ms · {sigs} señales · paper {tr.stats} equity {tr.equity:.2f}")
    print("  " + tracker.stats_text().replace("\n", "\n  "))
    assert sigs > 0 and tracker.st["signals"] == sigs
    # el motor antiguo sigue funcionando
    assert engine.analyze(synth()[:700], cfg.params, {}, cfg.bar_ms) is not None
    assert sniper.evaluate(synth()[:700, :6], cfg, {}) is not None    # 6 columnas (sin taker-buy)


if __name__ == "__main__":
    print("Pruebas offline:")
    test_tracker()
    asyncio.run(test_burst())
    test_sniper()
    asyncio.run(test_flow())
    print("OK")
