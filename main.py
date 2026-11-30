"""BTC-бот v10 «Core Hold» для 24-часовой бумажной гонки make.fun.

Идея, своими словами: купить один раз в начале окна и держать до конца,
размер — по силе открытия дня; добавить одну трендовую позицию при
подтверждённом росте и несколько малых покупок после резких падений.
Никаких ранних фиксаций прибыли у основной позиции нет: её продаёт
только аварийный стоп по счёту или сам движок гонки на последнем баре.

Протокол: agent-fun/bars-replay/v1, строки JSON на stdin/stdout.
Только стандартная библиотека, без сети, часов, случайности и чтения
окружения. Все суммы — целые числа: деньги в микро-USDC, биткоин
в сатоши, цены в единицах по 0,00001 доллара.
"""

import json
import sys

SYMBOL_FALLBACK = "CBBTC"
START_CAPITAL_MICRO = 1000000000  # 1000 USDC
MIN_BUY_MICRO = 100000000         # 100 USDC, минимальный номинал покупки
BUY_SLIPPAGE_BPS = 12
SELL_SLIPPAGE_BPS = 300
DEPTH_CAP_BPS = 9                 # покупка не больше 9 б.п. глубины пула
ROUNDTRIP_LIMIT_BPS = 40          # предел ожидаемой цены полного круга
STOP_DRAWDOWN_BPS = 300           # аварийный стоп: -3% от максимума капитала
BAR_MS = 60000

CORE_BAR = 60                     # бар, на котором покупается основа
CORE_LAST_BAR = 70                # крайний бар для повторной попытки основы
MIN_STREAK_TO_ENTER = 5           # входить можно после 5 подряд идущих баров


def _bps(numer, denom):
    """(numer / denom) в базисных пунктах, усечение к нулю."""
    if denom <= 0:
        return 0
    scaled = abs(numer) * 10000 // denom
    return scaled if numer >= 0 else -scaled


def _change_bps(new_price, old_price):
    """Изменение цены в базисных пунктах."""
    return _bps(new_price - old_price, old_price)


class Bot:
    def __init__(self):
        self.symbol = SYMBOL_FALLBACK
        self.fee_bps = 4
        self.slip_bps = 2
        self.warmup_bars = 0
        self.order_no = 0

        # История баров.
        self.closes = []
        self.first_close = 0
        self.last_t = 0
        self.streak = 0

        # Счёт.
        self.cash = START_CAPITAL_MICRO
        self.equity = START_CAPITAL_MICRO
        self.peak_equity = START_CAPITAL_MICRO
        self.stopped = False

        # Части позиции в сатоши: основная, трендовая, отскок.
        self.core_qty = 0
        self.trend_qty = 0
        self.bounce_qty = 0

        # Трендовая добавка.
        self.trend_on = False
        self.trend_bought_this_on = False
        self.trend_entry = 0
        self.trend_high = 0
        self.trend_entry_idx = -1

        # Отскок.
        self.bounce_entry = 0
        self.bounce_high = 0
        self.bounce_entry_idx = -1
        self.last_bounce_decision_idx = -1000000

        # Основная позиция.
        self.core_bought = False

        # Незавершённые заказы: client_id -> (часть, сторона, бар решения,
        # заказанное количество в сатоши для продажи / номинал для покупки).
        self.pending = {}
        self.max_weight_bps = None    # предел веса позиции из hello, если есть

    # -- служебное ----------------------------------------------------

    def _next_client_id(self, leg):
        self.order_no += 1
        return "%s-%d" % (leg, self.order_no)

    def _total_qty(self):
        return self.core_qty + self.trend_qty + self.bounce_qty

    def _leg_qty(self, leg):
        if leg == "core":
            return self.core_qty
        if leg == "trend":
            return self.trend_qty
        if leg == "bounce":
            return self.bounce_qty
        return 0

    def _set_leg_qty(self, leg, qty):
        if leg == "core":
            self.core_qty = qty
        elif leg == "trend":
            self.trend_qty = qty
        elif leg == "bounce":
            self.bounce_qty = qty

    def _pending_side(self, leg, side):
        for _cid, (pleg, pside, _idx, _qty) in self.pending.items():
            if pleg == leg and pside == side:
                return True
        return False

    def _pending_any_sell(self):
        for _cid, (_pleg, pside, _idx, _qty) in self.pending.items():
            if pside == "sell":
                return True
        return False

    def _buy_order(self, leg, notional):
        cid = self._next_client_id(leg)
        self.pending[cid] = (leg, "buy", len(self.closes) - 1, notional)
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": self.symbol,
            "notional_quote_units": str(notional),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def _sell_order(self, leg, qty):
        cid = self._next_client_id(leg)
        self.pending[cid] = (leg, "sell", len(self.closes) - 1, qty)
        return {
            "side": "sell",
            "client_id": cid,
            "symbol": self.symbol,
            "qty": str(qty),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    def _size_buy(self, pct, depth, close):
        """Номинал покупки в микро-USDC или 0, если покупать нельзя."""
        if self.cash <= 0 or depth <= 0:
            return 0
        notional = self.cash * pct // 100
        cap = depth * DEPTH_CAP_BPS // 10000
        if notional > cap:
            notional = cap
        if self.max_weight_bps is not None:
            # Стоимость текущей позиции + новая покупка не больше
            # max_weight_bps от капитала. Стоимость позиции в микро-USDC:
            # количество в сатоши * цену закрытия / 10_000_000.
            pos_value = self._total_qty() * close // 10_000_000
            room = self.max_weight_bps * self.equity // 10000 - pos_value
            if room <= 0:
                return 0
            if notional > room:
                notional = room
        if notional < MIN_BUY_MICRO:
            return 0
        if notional > self.cash:
            notional = self.cash
        impact_bps = notional * 10000 // depth
        roundtrip = 2 * (self.fee_bps + self.slip_bps + impact_bps)
        if roundtrip >= ROUNDTRIP_LIMIT_BPS:
            return 0
        return notional

    # -- входные сообщения --------------------------------------------

    def on_hello(self, msg):
        symbols = msg.get("symbols")
        if isinstance(symbols, list) and symbols:
            first = symbols[0]
            if isinstance(first, dict):
                name = first.get("symbol")
                if isinstance(name, str) and name:
                    self.symbol = name
        capital = msg.get("capital")
        if not isinstance(capital, dict):
            capital = {}
        if capital.get("quote_units"):
            try:
                self.cash = int(capital["quote_units"])
                self.equity = self.cash
                self.peak_equity = self.cash
            except (TypeError, ValueError):
                pass
        fees = msg.get("fees")
        if not isinstance(fees, dict):
            fees = {}
        fee = fees.get("fee_bps")
        if isinstance(fee, int) and not isinstance(fee, bool) and fee >= 0:
            self.fee_bps = fee
        else:
            self.fee_bps = 4
        slip = fees.get("slippage_bps")
        if isinstance(slip, int) and not isinstance(slip, bool) and slip >= 0:
            self.slip_bps = slip
        else:
            self.slip_bps = 2
        caps = msg.get("caps")
        if isinstance(caps, dict):
            cap = caps.get("max_weight_bps")
            if isinstance(cap, int) and not isinstance(cap, bool) and 1 <= cap <= 10000:
                self.max_weight_bps = cap
        warmup = msg.get("warmup_bars")
        if isinstance(warmup, int) and not isinstance(warmup, bool) and warmup >= 0:
            self.warmup_bars = warmup

    def _apply_fills(self, fills):
        idx = len(self.closes) - 1
        for fill in fills or []:
            cid = fill.get("client_id") or ""
            if cid not in self.pending:
                continue
            leg, side, decision_idx, ordered_qty = self.pending.pop(cid)
            if fill.get("status") != "filled":
                continue
            try:
                qty = int(fill.get("qty") or 0)
                price = int(fill.get("price") or 0)
            except (TypeError, ValueError):
                continue
            if qty <= 0 or price <= 0:
                continue
            if side == "buy":
                self._set_leg_qty(leg, self._leg_qty(leg) + qty)
                if leg == "core":
                    self.core_bought = True
                elif leg == "trend":
                    self.trend_bought_this_on = True
                    self.trend_entry = price
                    self.trend_high = price
                    self.trend_entry_idx = idx
                elif leg == "bounce":
                    self.bounce_entry = price
                    self.bounce_high = price
                    self.bounce_entry_idx = idx
                    self.last_bounce_decision_idx = decision_idx
            else:
                if leg == "stop":
                    if qty >= ordered_qty:
                        self.core_qty = 0
                        self.trend_qty = 0
                        self.bounce_qty = 0
                    else:
                        # Частичное исполнение стопа: вычесть исполненное
                        # из частей позиции, остаток допродаётся на
                        # следующих барах (см. ветку stopped в decide).
                        rest = qty
                        for sub in ("core", "bounce", "trend"):
                            take = self._leg_qty(sub) if self._leg_qty(sub) < rest else rest
                            self._set_leg_qty(sub, self._leg_qty(sub) - take)
                            rest -= take
                            if rest <= 0:
                                break
                else:
                    left = self._leg_qty(leg) - qty
                    self._set_leg_qty(leg, left if left > 0 else 0)

    def _apply_account(self, account, total_position_qty):
        if not account:
            return
        try:
            self.cash = int(account.get("cash_quote_units") or self.cash)
            self.equity = int(account.get("equity_quote_units") or self.equity)
        except (TypeError, ValueError):
            return
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        # Сверка частей позиции с общим количеством со счёта, когда
        # нет незавершённых заказов: расхождение относим к основе.
        if not self.pending and total_position_qty is not None:
            diff = total_position_qty - self._total_qty()
            if diff > 0:
                self.core_qty += diff
            elif diff < 0:
                rest = -diff
                take = self.core_qty if self.core_qty < rest else rest
                self.core_qty -= take
                rest -= take
                take = self.bounce_qty if self.bounce_qty < rest else rest
                self.bounce_qty -= take
                rest -= take
                take = self.trend_qty if self.trend_qty < rest else rest
                self.trend_qty -= take

    # -- правила -------------------------------------------------------

    def _change60(self):
        if len(self.closes) < 61 or self.streak < 61:
            return None
        return _change_bps(self.closes[-1], self.closes[-61])

    def _change90(self):
        if len(self.closes) < 91 or self.streak < 91:
            return None
        return _change_bps(self.closes[-1], self.closes[-91])

    def _trend_efficiency(self):
        if len(self.closes) < 31 or self.streak < 31:
            return None
        window = self.closes[-31:]
        total = 0
        for i in range(1, len(window)):
            total += abs(window[i] - window[i - 1])
        if total <= 0:
            return 0
        return _bps(window[-1] - window[0], total)

    def _maybe_core_buy(self, idx, depth):
        if self.core_bought:
            return None
        if idx < CORE_BAR or idx > CORE_LAST_BAR:
            return None
        if self.streak < MIN_STREAK_TO_ENTER:
            return None
        if self._pending_side("core", "buy"):
            return None
        change = _change_bps(self.closes[-1], self.first_close)
        if change >= 50:
            pct = 65
        elif change >= -50:
            pct = 50
        else:
            pct = 35
        notional = self._size_buy(pct, depth, self.closes[-1])
        if notional <= 0:
            return None
        return self._buy_order("core", notional)

    def _maybe_trend_buy(self, depth):
        if self.trend_qty > 0 or not self.trend_on:
            return None
        if self.trend_bought_this_on:
            return None
        if self._pending_side("trend", "buy"):
            return None
        if self.streak < MIN_STREAK_TO_ENTER:
            return None
        change90 = self._change90()
        if change90 is None or change90 <= 25:
            return None
        if len(self.closes) < 6:
            return None
        close = self.closes[-1]
        five_ago = self.closes[-6]
        if close * 10000 > five_ago * 9985:
            return None
        change60 = self._change60()
        eff = self._trend_efficiency()
        if change60 is not None and change60 >= 150 and eff is not None and eff >= 1700:
            pct = 65
        else:
            pct = 34
        notional = self._size_buy(pct, depth, self.closes[-1])
        if notional <= 0:
            return None
        return self._buy_order("trend", notional)

    def _maybe_bounce_buy(self, idx, bar, depth):
        if self.bounce_qty > 0:
            return None
        if self._pending_side("bounce", "buy"):
            return None
        if len(self.closes) < 121:
            return None
        if idx - self.last_bounce_decision_idx < 90:
            return None
        if self.streak < 6:
            return None
        o = bar["o"]
        h = bar["h"]
        l = bar["l"]
        c = bar["c"]
        if _bps(h - l, c) < 45:
            return None
        if _bps(c - l, l) > 12:
            return None
        if _bps(o - c, o) <= 20:
            return None
        if self.streak < 45:
            return None
        window = self.closes[-45:]
        mean45 = sum(window) // len(window)
        if _bps(mean45 - c, mean45) <= 55:
            return None
        if _bps(self.first_close - c, self.first_close) > 90:
            return None
        notional = self._size_buy(44, depth, c)
        if notional <= 0:
            return None
        return self._buy_order("bounce", notional)

    def _bounce_exit(self, idx, close, total_qty):
        if self.bounce_qty <= 0 or self.bounce_entry <= 0:
            return None
        if self._pending_side("bounce", "sell"):
            return None
        if close * 10000 <= self.bounce_entry * 9945:
            pass
        elif close * 10000 <= self.bounce_high * 9935:
            pass
        elif close * 10000 >= self.bounce_entry * 10105:
            pass
        elif idx - self.bounce_entry_idx >= 115:
            pass
        else:
            return None
        return self._sell_order("bounce", self.bounce_qty)

    def _trend_exit(self, close, total_qty):
        if self.trend_qty <= 0 or self.trend_entry <= 0:
            return None
        if self._pending_side("trend", "sell"):
            return None
        if close * 10000 <= self.trend_entry * 9915:
            pass
        elif close * 10000 <= self.trend_high * 9915:
            pass
        else:
            return None
        return self._sell_order("trend", self.trend_qty)

    def decide(self, bar, depth, total_qty):
        """Один заказ за бар, в порядке правил из спецификации."""
        if not self.closes:
            return None
        idx = len(self.closes) - 1
        close = self.closes[-1]

        # 1. Аварийный стоп по счёту.
        if self.peak_equity > 0 and self.equity * 100 <= self.peak_equity * 97:
            self.stopped = True
        if self.stopped:
            if total_qty > 0 and not self._pending_any_sell():
                return self._sell_order("stop", total_qty)
            return None

        if bar is None:
            return None

        # 2. Выход из отскока.
        order = self._bounce_exit(idx, close, total_qty)
        if order is not None:
            return order
        # 3. Выход из трендовой добавки.
        order = self._trend_exit(close, total_qty)
        if order is not None:
            return order
        # 4. Основная позиция.
        order = self._maybe_core_buy(idx, depth)
        if order is not None:
            return order
        # 5. Трендовая добавка.
        order = self._maybe_trend_buy(depth)
        if order is not None:
            return order
        # 6. Покупка отскока.
        order = self._maybe_bounce_buy(idx, bar, depth)
        if order is not None:
            return order
        # 7. Держать.
        return None

    # -- пакет ----------------------------------------------------------

    def on_batch(self, msg):
        seq = msg.get("seq", 0)

        bars = msg.get("bars") or []
        bar = None
        for raw in bars:
            if raw.get("symbol") == self.symbol:
                bar = raw
                break
        if bar is None and bars:
            bar = bars[0]

        parsed = None
        if bar is not None:
            try:
                parsed = {
                    "t": int(bar["t"]),
                    "o": int(bar["o"]),
                    "h": int(bar["h"]),
                    "l": int(bar["l"]),
                    "c": int(bar["c"]),
                }
            except (KeyError, TypeError, ValueError):
                parsed = None

        depth = 0
        if bar is not None:
            c_depth = bar.get("c_depth") or []
            if c_depth:
                try:
                    depth = int(c_depth[0])
                except (TypeError, ValueError):
                    depth = 0

        if parsed is not None:
            if self.last_t and parsed["t"] == self.last_t + BAR_MS:
                self.streak += 1
            else:
                self.streak = 1
            self.last_t = parsed["t"]
            self.closes.append(parsed["c"])
            if self.first_close == 0:
                self.first_close = parsed["c"]
        else:
            # Пакет без бара — пропуск минуты: счётчик подряд идущих
            # баров сбрасывается.
            self.streak = 0

        self._apply_fills(msg.get("fills"))

        # Заказ без отчёта об исполнении за 2 бара считается потерянным:
        # иначе он вечно блокировал бы свою часть позиции.
        now_idx = len(self.closes) - 1
        for cid in [c for c, (_l, _s, didx, _q) in self.pending.items()
                    if now_idx - didx > 2]:
            del self.pending[cid]

        account = msg.get("account") or {}
        total_qty = 0
        for pos in account.get("positions") or []:
            if pos.get("symbol") in (self.symbol, None):
                try:
                    total_qty += int(pos.get("qty") or 0)
                except (TypeError, ValueError):
                    pass
        self._apply_account(account, total_qty)

        if parsed is not None:
            close = parsed["c"]
            if self.trend_qty > 0 and close > self.trend_high:
                self.trend_high = close
            if self.bounce_qty > 0 and close > self.bounce_high:
                self.bounce_high = close
            change60 = self._change60()
            if change60 is not None:
                if change60 > 95:
                    if not self.trend_on:
                        self.trend_on = True
                        self.trend_bought_this_on = False
                elif change60 < 40:
                    self.trend_on = False

        order = None
        if not (isinstance(seq, int) and seq < self.warmup_bars):
            order = self.decide(parsed, depth, total_qty)
        orders = [order] if order is not None else []
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                reply = {
                    "type": "reply",
                    "seq": msg.get("seq", 0),
                    "orders": [],
                }
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
