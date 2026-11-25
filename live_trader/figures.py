"""INDmoney's own account figures, as the live bot records them for the dashboard and Telegram.

The live bot reads GET /funds (realized / unrealized P&L, brokerage, F&O charges, available balance; its
brokerage and charges are topped up where /funds under-reports them, see figures()) and
GET /portfolio/positions every 30 s, keeps the latest in its snapshot (`indmoney`), appends the day's
running P&L to logs/indmoney_intraday.csv and, at the close, one row per day to logs/indmoney_daily.csv.
Nothing here is the bot's own bookkeeping: these are INDmoney's numbers.
"""
from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path

DAILY = "indmoney_daily.csv"
INTRADAY = "indmoney_intraday.csv"


def _f(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def position_name(row: dict) -> str:
    """INDmoney position row -> 'NIFTY 25050 CE 17 Nov'."""
    name = row.get("symbol") or str(row.get("security_id") or "?")
    if row.get("drv_option_type"):
        strike = _f(row.get("drv_strike_price"))
        name += f" {strike:g} {row['drv_option_type']}"
        try:
            name += f" {datetime.strptime(str(row.get('drv_expiry_date'))[:10], '%m/%d/%Y'):%d %b}"
        except ValueError:
            pass
    return name


def figures(funds: dict, positions: list[dict], at: datetime, orders: int = 0, brokerage_per_order: float = 0.0,
            own_charges: float = 0.0) -> dict:
    """Today's figures from INDmoney's /funds and /portfolio/positions responses.

    P&L is INDmoney's (realized_pnl is gross: before brokerage and charges). Its charge fields are not
    trusted on their own: /funds has reported brokerage 0 on a day the app showed Rs 80, and charges a few
    rupees short. So brokerage is `orders` x `brokerage_per_order` when /funds says 0, and the total of
    brokerage + charges is never less than the bot's own cost model for today's fills (`own_charges`)."""
    realized, unrealized = _f(funds.get("realized_pnl")), _f(funds.get("unrealized_pnl"))
    api_brokerage = _f(funds.get("brokerage"))
    api_charges = _f(funds.get("fno_charges")) + _f(funds.get("eq_charges"))
    brokerage = api_brokerage or orders * brokerage_per_order
    total = max(brokerage + api_charges, own_charges)
    charges = total - brokerage
    estimated = brokerage != api_brokerage or charges != api_charges
    avl = funds.get("detailed_avl_balance") or {}
    return {
        "at": at.isoformat(timespec="seconds"),
        "available": _f(avl.get("option_sell")) if avl else _f(funds.get("withdrawal_balance")),
        "sod_balance": _f(funds.get("sod_balance")),
        "funds_added": _f(funds.get("funds_added")),
        "funds_withdrawn": _f(funds.get("funds_withdrawn")),
        "realized": realized, "unrealized": unrealized, "brokerage": brokerage, "charges": charges,
        "charges_estimated": estimated, "api_brokerage": api_brokerage, "api_charges": api_charges,
        "net": realized + unrealized - brokerage - charges,
        "positions": [{"contract": position_name(p), "qty": int(_f(p.get("net_qty"))), "avg_price": _f(p.get("avg_price")),
                       "buy_qty": int(_f(p.get("buy_qty"))), "buy_avg": _f(p.get("buy_avg")),
                       "sell_qty": int(_f(p.get("sell_qty"))), "sell_avg": _f(p.get("sell_avg")),
                       "realized": _f(p.get("realized_profit"))} for p in positions],
    }


def contract_name(inst) -> str:
    """Instrument -> 'NIFTY 25050 CE 17 Nov' (the same form as position_name)."""
    if inst.option_type is None:
        return inst.symbol
    return f"{inst.underlying} {inst.strike:g} {inst.option_type.value} {inst.expiry:%d %b}"


def bot_figures(fills: list, positions: dict, prices: dict, at: datetime, brokerage_per_order: float,
                funds: dict | None = None) -> dict:
    """Today's P&L from the bot's OWN orders only (trades you make yourself on the account are left out).

    fills: today's fills of the bot's orders, at the prices INDmoney reports for them (order book).
    positions: the bot's open legs {Instrument: Position}; prices: {Instrument: live price} for them (a leg
    without one is valued at its average price). Brokerage is `brokerage_per_order` per order the bot placed;
    the other charges are the cost model's (INDmoney reports no per-order charges). `funds` (/funds) is used
    only for the available balance. Same keys as figures(), so the dashboard and Telegram read either."""
    cash, per = 0.0, {}
    for f in fills:
        sign = 1 if f.side.value == "SELL" else -1
        cash += sign * f.quantity * f.price
        p = per.setdefault(f.instrument, {"buy_qty": 0, "buy_val": 0.0, "sell_qty": 0, "sell_val": 0.0})
        side = "sell" if sign > 0 else "buy"
        p[f"{side}_qty"] += f.quantity
        p[f"{side}_val"] += f.quantity * f.price
    unrealized = open_value = 0.0
    for inst, pos in positions.items():
        price = prices.get(inst, pos.avg_price)
        open_value += pos.quantity * price
        unrealized += pos.quantity * (price - pos.avg_price)
    gross = cash + open_value
    orders = len({f.order_id for f in fills if not f.tag.startswith("expiry-settlement")})
    brokerage = orders * brokerage_per_order
    charges = max(sum(f.charges for f in fills) - brokerage, 0.0)
    rows = []
    for inst, p in per.items():
        buy_avg = p["buy_val"] / p["buy_qty"] if p["buy_qty"] else 0.0
        sell_avg = p["sell_val"] / p["sell_qty"] if p["sell_qty"] else 0.0
        pos = positions.get(inst)
        rows.append({"contract": contract_name(inst), "qty": pos.quantity if pos else 0,
                     "avg_price": pos.avg_price if pos else 0.0, "buy_qty": p["buy_qty"], "buy_avg": buy_avg,
                     "sell_qty": p["sell_qty"], "sell_avg": sell_avg,
                     "realized": min(p["buy_qty"], p["sell_qty"]) * (sell_avg - buy_avg)})
    avl = (funds or {}).get("detailed_avl_balance") or {}
    return {
        "at": at.isoformat(timespec="seconds"), "source": "bot orders",
        "available": _f(avl.get("option_sell")) if avl else _f((funds or {}).get("withdrawal_balance")),
        "realized": gross - unrealized, "unrealized": unrealized, "brokerage": brokerage, "charges": charges,
        "charges_estimated": True, "orders": orders,
        "net": gross - brokerage - charges,
        "positions": rows,
    }


def append(log_dir: Path, name: str, row: dict) -> None:
    path = log_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def daily_row(day: date, fig: dict, traded: bool) -> dict:
    return {"date": day.isoformat(), "traded": int(traded), "realized": round(fig["realized"], 2),
            "unrealized": round(fig["unrealized"], 2), "brokerage": round(fig["brokerage"], 2),
            "charges": round(fig["charges"], 2), "net": round(fig["net"], 2), "available": round(fig["available"], 2)}


def read_daily(log_dir: Path) -> list[dict]:
    """One row per day (the last one written wins), oldest first."""
    path = log_dir / DAILY
    if not path.exists():
        return []
    by_day = {r["date"]: r for r in csv.DictReader(path.open())}
    return [by_day[d] for d in sorted(by_day)]


def capital(log_dir: Path, start: float) -> float:
    """The live account's capital: CAPITAL from .env (e.g. 2,25,000) plus INDmoney's net P&L of every closed
    day. It changes once a day, after the close; INDmoney's margin figures (which pledges and blocked
    amounts move around) are not used for it."""
    return start + sum(_f(r["net"]) for r in read_daily(log_dir))


def total_since_start(log_dir: Path, fig: dict | None, today: date) -> float:
    """Sum of INDmoney's daily net P&L, plus today's running figure if today isn't recorded yet."""
    rows = read_daily(log_dir)
    total = sum(_f(r["net"]) for r in rows)
    if fig and today.isoformat() not in {r["date"] for r in rows}:
        total += fig["net"]
    return total
