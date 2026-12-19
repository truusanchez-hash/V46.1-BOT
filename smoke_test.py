"""Prueba offline con datos sintéticos: python smoke_test.py"""
import asyncio
import numpy as np

import config
import engine
from trader import Trader


class N:
    def __init__(self): self.msgs = []
    def send(self, t, chat=None): self.msgs.append(t)


def synth(n=500, seed=1, bar=900_000):
    r = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(r.normal(0, 0.004, n) + 0.0004 * np.sin(np.arange(n) / 30)))
    o = np.concatenate(([c[0]], c[:-1]))
    h = np.maximum(o, c) * (1 + r.uniform(0, 0.004, n))
    l = np.minimum(o, c) * (1 - r.uniform(0, 0.004, n))
    v = r.uniform(100, 1000, n)
    t = 1_700_000_000_000 + np.arange(n) * bar
    return np.column_stack((t, o, h, l, c, v))


async def run():
    cfg = config.load()
    cfg.trading_enabled, cfg.dry_run = True, True
    cfg.min_conf_long, cfg.min_conf_short = 0, 100
    tr = Trader(cfg, N(), None, None)
    tr.path = "/tmp/v46_test_state.json"; tr.paper = {}
    total, sigs = {}, 0
    for seed in range(1, 41):
        a = synth(seed=seed)
        mem = {}
        for end in range(300, 500):
            res = engine.analyze(a[:end], cfg.params, mem, cfg.bar_ms)
            assert res is not None
            for e, _ in res["events"]:
                total[e] = total.get(e, 0) + 1
            side = engine.decide(res["events"], res, cfg)
            await tr.on_bar(f"S{seed}", a[end - 1])
            if side:
                sigs += 1
                await tr.on_signal(f"S{seed}", side, res["close"], res["atr"], res["t"], res)
    print("Eventos detectados:")
    for k, v in sorted(total.items()):
        print(f"  {v:5d}  {k}")
    print("Señales:", sigs, "| trades paper:", tr.stats, "| equity", round(tr.equity, 2))
    print(engine.format_alert("TESTUSDT", "15m", [("Confirmed Bullish Breakout", "x")], res, "LONG"))
    assert sum(total.values()) > 0
    print("OK")

asyncio.run(run())
