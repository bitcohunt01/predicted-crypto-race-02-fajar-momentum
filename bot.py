"""Fajar Momentum: live paper-trading bot for predicted-crypto-race-02.

Runs on the entrant's own machine against https://api.predicted.gg.
Strategy, in one paragraph: every minute, rank BTC/ETH/SOL by a blended
6-hour + 1-hour momentum score from Kraken's public hourly candles, hold
at most one long position (crypto instruments here expose no shortable
flag, so the book is long/flat), size 15-25% of equity when the signal
is genuinely positive and a 2% minimum size when it is not (the race
needs >=10 fills and >=80% tagged orders, so quiet markets still get
small round-trips), and protect each UTC-day split: flatten and stop
for the split at -0.35% split equity, drop to minimum size after
+0.25%, and go flat 20 minutes before the split boundary and before
the deadline. Every race order is tagged mf1.<commit8>.<n> with a
monotonic counter persisted outside the repository, so a restart
resumes numbering and adopts any open position from the API instead
of double-trading. The API key is read from a secret file outside the
repository (or the environment); it is never committed.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
UA = {"User-Agent": "fajar-momentum-bot/1.0"}
DEADLINE = datetime(2026, 12, 22, 21, 15, tzinfo=timezone.utc)
SYMBOLS = {"BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD", "SOL-USD": "SOLUSD"}
MIN_QTY = {"BTC-USD": 0.00006, "ETH-USD": 0.002, "SOL-USD": 0.05}
TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[0-9]+$")


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {msg}", flush=True)


def http_json(url, key=None, body=None, method=None):
    headers = dict(UA)
    data = None
    if key:
        headers["Authorization"] = "Bearer " + key
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    last_exc = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 502, 503):
                raise
            last_exc = exc
            time.sleep(2 * (attempt + 1))
        except Exception as exc:  # transient disconnects are common
            last_exc = exc
            time.sleep(2 * (attempt + 1))
    raise last_exc


def kraken_momentum():
    """Return {symbol: (score, last_price)} from Kraken hourly candles."""
    out = {}
    for symbol, pair in SYMBOLS.items():
        url = f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60"
        payload = http_json(url)
        series = next(v for k, v in payload["result"].items() if k != "last")
        closes = [float(row[4]) for row in series]
        last = closes[-1]
        mom6 = last / closes[-7] - 1.0
        mom1 = last / closes[-2] - 1.0
        out[symbol] = (0.7 * mom6 + 0.3 * mom1, mom1, last)
    return out


def mppm(returns, gamma=10.0):
    """Annualized MPPM over daily split returns (rf = 0)."""
    total = sum((1.0 + r) ** (1.0 - gamma) for r in returns)
    return (365.0 / (1.0 - gamma)) * math.log(total / len(returns))


class Bot:
    def __init__(self, key, commit8, state_path, dry_run=False):
        self.key = key
        self.commit8 = commit8
        self.state_path = state_path
        self.dry_run = dry_run
        self.state = self.load_state()

    def load_state(self):
        if os.path.exists(self.state_path):
            with open(self.state_path) as fh:
                return json.load(fh)
        return {"n": 0, "split": None, "split_start_equity": None,
                "halted": [], "locked": [], "round_trips": {},
                "entry_at": None, "entry_symbol": None, "last_action": 0}

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def account(self):
        return http_json(API + "/v1/account", self.key)

    def positions(self):
        data = http_json(API + "/v1/positions", self.key)
        return [p for p in data.get("items", []) if float(p["qty"]) != 0.0]

    def recover_counter(self):
        try:
            data = http_json(API + "/v1/orders?limit=100", self.key)
        except Exception as exc:  # counter in state is the fallback
            log(f"counter recovery skipped: {exc}")
            return
        highest = self.state["n"]
        for order in data.get("items", []):
            cid = order.get("client_order_id", "")
            if TAG_RE.match(cid) and cid.split(".")[1] == self.commit8:
                highest = max(highest, int(cid.split(".")[2]))
        if highest != self.state["n"]:
            log(f"counter recovered {self.state['n']} -> {highest}")
            self.state["n"] = highest
            self.save_state()

    def place(self, symbol, side, qty):
        """Place one market order, halving qty on the venue volume cap.

        predicted.gg refuses an order above 10% of the symbol's traded
        volume over the last minute (422 volume_cap), which is far below
        a 15-25% equity position in one clip. Positions are therefore
        built and unwound in small chunks; a refused clip is retried at
        half size under a fresh counter value until it is accepted or
        reaches the instrument minimum.
        """
        attempt_qty = qty
        while True:
            self.state["n"] += 1
            cid = f"mf1.{self.commit8}.{self.state['n']}"
            assert TAG_RE.match(cid), cid
            body = {"client_order_id": cid, "symbol": symbol,
                    "asset_class": "crypto", "side": side, "type": "market",
                    "time_in_force": "gtc", "qty": f"{attempt_qty:.8f}"}
            self.save_state()  # persist counter before sending: no reuse
            if self.dry_run:
                log(f"DRY-RUN would place {body}")
                return {"order": {"client_order_id": cid,
                                  "status": "dry-run"}}
            try:
                result = http_json(API + "/v1/orders", self.key, body)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode()
                if exc.code == 422 and "volume_cap" in detail \
                        and attempt_qty / 2 >= MIN_QTY[symbol]:
                    attempt_qty = math.floor(attempt_qty / 2 * 1e8) / 1e8
                    log(f"volume_cap on {symbol}: retry qty {attempt_qty}")
                    continue
                raise
            order = result.get("order", {})
            log(f"order {cid} {side} {attempt_qty:.8f} {symbol} -> "
                f"{order.get('status')} filled={order.get('filled_qty')} "
                f"avg={order.get('avg_fill_price')}")
            return result

    def split_key(self, now):
        return now.strftime("%Y-%m-%d")

    def flat_window(self, now):
        boundary = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return (boundary - now <= timedelta(minutes=20)
                or DEADLINE - now <= timedelta(minutes=20)
                or now >= DEADLINE)

    def step(self):
        now = datetime.now(timezone.utc)
        acct = self.account()
        equity = float(acct["equity"])
        split = self.split_key(now)
        if self.state["split"] != split:
            self.state["split"] = split
            self.state["split_start_equity"] = equity
            self.save_state()
            log(f"split {split} start equity {equity:.2f}")
        start_eq = self.state["split_start_equity"] or equity
        split_ret = equity / start_eq - 1.0
        if split_ret <= -0.0035 and split not in self.state["halted"]:
            self.state["halted"].append(split)
            log(f"split stop hit {split_ret:+.4%}: flatten, halt {split}")
        if split_ret >= 0.0025 and split not in self.state["locked"]:
            self.state["locked"].append(split)
            log(f"profit locked {split_ret:+.4%}: minimum size only")
        self.save_state()

        held = self.positions()
        signals = kraken_momentum()
        ranked = sorted(signals.items(), key=lambda kv: kv[1][0],
                        reverse=True)
        best_symbol, (best_score, best_mom1, best_price) = ranked[0]
        trips = self.state["round_trips"].get(split, 0)
        log(f"equity {equity:.2f} split_ret {split_ret:+.4%} trips {trips} "
            f"held {[p['symbol'] for p in held]} best {best_symbol} "
            f"score {best_score:+.4%} mom1 {best_mom1:+.4%}")

        if held:
            pos = held[0]
            qty = float(pos["qty"])
            entry_at = self.state.get("entry_at")
            held_min = ((now.timestamp() - entry_at) / 60.0
                        if entry_at else 999.0)
            avg_cost = float(pos.get("avg_cost") or 0)
            mark = float(pos.get("mark_price") or signals[pos["symbol"]][2])
            pos_ret = mark / avg_cost - 1.0 if avg_cost else 0.0
            held_score = signals[pos["symbol"]][0]
            exit_reason = None
            if self.flat_window(now):
                exit_reason = "flat window"
            elif split in self.state["halted"]:
                exit_reason = "split stop"
            elif pos_ret >= 0.006:
                exit_reason = f"take profit {pos_ret:+.3%}"
            elif pos_ret <= -0.008:
                exit_reason = f"position stop {pos_ret:+.3%}"
            elif held_score < -0.002 and held_min >= 10:
                exit_reason = f"momentum flip {held_score:+.3%}"
            elif held_min >= 90:
                exit_reason = "max hold 90m"
            elif trips < 3 and held_min >= 6 and self.quota_pressure(now):
                exit_reason = "quota round-trip cycle"
            if self.state.get("exiting"):
                exit_reason = self.state["exiting"]
            if exit_reason and qty > 0:
                # Unwind in <=$500 clips: a full-position sell would hit
                # the same volume cap as the entry did.
                clip = min(qty, 500.0 / mark) if mark else qty
                if qty - clip < MIN_QTY[pos["symbol"]]:
                    clip = qty
                log(f"exit {pos['symbol']} clip {clip:.8f}/{qty}: "
                    f"{exit_reason}")
                self.place(pos["symbol"], "sell", clip)
                self.state["last_action"] = now.timestamp()
                if clip >= qty:
                    self.state["round_trips"][split] = trips + 1
                    self.state["entry_at"] = None
                    self.state["entry_symbol"] = None
                    self.state["exiting"] = None
                else:
                    self.state["exiting"] = exit_reason
                self.save_state()
                return
            # Build toward the target size in clips while the signal
            # stays strong and no quota cycle is pressing.
            target = equity * min(0.25, max(0.15, 0.15 + held_score * 8.0))
            held_notional = qty * mark
            if held_score > 0.0015 and held_notional < target \
                    and split not in self.state["locked"] \
                    and split not in self.state["halted"] \
                    and not (trips < 3 and self.quota_pressure(now)) \
                    and not self.flat_window(now):
                clip_qty = 500.0 / mark
                log(f"add {pos['symbol']} clip ${500:.0f} toward "
                    f"target {target:.0f} (held {held_notional:.0f})")
                self.place(pos["symbol"], "buy", clip_qty)
                self.state["last_action"] = now.timestamp()
                self.save_state()
            return

        # Flat: decide whether to enter.
        if now >= DEADLINE or self.flat_window(now):
            log("flat window: no entry")
            return
        cooldown = now.timestamp() - float(self.state.get("last_action") or 0)
        strong = best_score > 0.0015 and best_mom1 > -0.0005
        quota = trips < 3 and self.quota_pressure(now)
        if split in self.state["halted"] and not quota:
            log("split halted: no entry")
            return
        if not strong and not quota:
            # Still take an occasional minimum-size probe so the fill
            # gate never depends on a last-minute scramble.
            if trips >= 3 or cooldown < 3 * 3600:
                log("signal weak and quota pace fine: wait")
                return
            quota = True
        if cooldown < 120 and not quota:
            log("cooldown after last action")
            return
        if strong and split not in self.state["locked"] \
                and split not in self.state["halted"]:
            fraction = min(0.25, max(0.15, 0.15 + best_score * 8.0))
        else:
            fraction = 0.02
        # First clip only; later steps add clips toward the target.
        notional = min(equity * fraction, 500.0)
        qty = math.floor(notional / best_price * 1e8) / 1e8
        qty = max(qty, MIN_QTY[best_symbol])
        log(f"enter {best_symbol} fraction {fraction:.2%} "
            f"notional {notional:.2f} qty {qty} price~{best_price}")
        self.place(best_symbol, "buy", qty)
        self.state["entry_at"] = now.timestamp()
        self.state["entry_symbol"] = best_symbol
        self.state["last_action"] = now.timestamp()
        self.save_state()

    def quota_pressure(self, now):
        """True when round-trips must cycle soon to clear the fill gate."""
        boundary = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        horizon = min(boundary, DEADLINE)
        return horizon - now <= timedelta(hours=3)

    def run(self, once=False):
        self.recover_counter()
        while True:
            try:
                self.step()
            except urllib.error.HTTPError as exc:
                log(f"HTTP {exc.code}: {exc.read().decode()[:300]}")
            except Exception as exc:
                log(f"step error: {type(exc).__name__} {exc}")
            if once or datetime.now(timezone.utc) >= DEADLINE + timedelta(minutes=5):
                log("bot stopping")
                return
            time.sleep(45)


def selftest():
    assert TAG_RE.match("mf1.0123abcd.1")
    assert not TAG_RE.match("mf1:xyz")
    cases = {((0.001, 0.001), 0.365), ((0.01, 0.01), 3.632),
             ((0.01, -0.01), -0.182), ((0.005, 0.0), 0.900)}
    for returns, expected in cases:
        got = mppm(list(returns))
        assert abs(got - expected) < 0.01, (returns, got, expected)
        print(f"MPPM{returns} = {got:.3f} (expected ~{expected})")
    print("selftest OK")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit8", required=True)
    parser.add_argument("--secret-file",
                        help="JSON file outside the repo holding api_key")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        selftest()
        return 0
    key = os.environ.get("PREDICTED_API_KEY") or os.environ.get("CT_API_KEY")
    if not key and args.secret_file:
        with open(args.secret_file) as fh:
            key = json.load(fh)["api_key"]
    if not key:
        parser.error("no API key: set PREDICTED_API_KEY or --secret-file")
    if not re.fullmatch(r"[0-9a-f]{8}", args.commit8):
        parser.error("--commit8 must be 8 lowercase hex chars")
    Bot(key, args.commit8, args.state_file, args.dry_run).run(args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
