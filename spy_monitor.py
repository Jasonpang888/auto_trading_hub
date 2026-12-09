"""Read-only SPY quote capture and 15-minute directional screening."""
import argparse
from datetime import datetime, timezone
import json
import os
import re
import time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MYT = ZoneInfo("Asia/Kuala_Lumpur")
WEIGHTS = dict(zip(
    "AAPL NVDA MSFT AMZN GOOGL AVGO META GOOG TSLA LLY".split(),
    (8.144785, 5.819995, 5.703342, 4.003725, 2.730730,
     2.432557, 2.202336, 2.186582, 1.838284, 1.758929),
))


def contract_key(code):
    match = re.fullmatch(r"US\.SPY(\d{6})([CP])(\d+)", code)
    if not match:
        raise ValueError(f"Expected a standard SPY option code: {code}")
    expiry, right, strike = match.groups()
    datetime.strptime(expiry, "%y%m%d")
    return f"SPY   {expiry}{right}{int(strike):08d}"


def timestamp(value):
    dt = datetime.fromisoformat(str(value))
    return dt.replace(tzinfo=ET) if dt.tzinfo is None else dt


def fresh(dt, now, seconds):
    return 0 <= (now - dt).total_seconds() <= seconds


def stock_rows(frame, now, max_age):
    rows = {}
    for row in frame.to_dict("records"):
        raw_time = str(row["data_time"])
        dt = timestamp(raw_time if len(raw_time) > 12 else f"{row['data_date']}T{raw_time}")
        if fresh(dt, now, max_age):
            rows[row["code"].removeprefix("US.")] = {
                "price": float(row["last_price"]),
                "previous_close": float(row["prev_close_price"]),
                "quote_time_utc": dt.astimezone(timezone.utc).isoformat(),
            }
    return rows


def option_book(code, book, now, max_age):
    result = {"code": code, "osi": contract_key(code), "status": "unavailable"}
    if not book.get("Bid") or not book.get("Ask"):
        return result
    for side in ("bid", "ask"):
        price, size, *_ = book[side.title()][0]
        result[side] = float(price)
        result[f"{side}_size"] = int(size)
        try:
            dt = timestamp(book[f"svr_recv_time_{side}"])
        except (KeyError, ValueError):
            return result
        result[f"{side}_server_time_utc"] = dt.astimezone(timezone.utc).isoformat()
    if all(fresh(timestamp(result[f"{s}_server_time_utc"]), now, max_age)
           for s in ("bid", "ask")) and 0 < result["bid"] <= result["ask"]:
        result["status"] = "valid"
    return result


def screen(current, earlier):
    required = {"SPY", *WEIGHTS}
    if not required <= current.keys() or not required <= earlier.keys():
        return {"direction": "WAIT", "reason": "missing or stale stock quotes"}
    previous_close = current["SPY"]["previous_close"]
    if previous_close <= 0 or any(current[s]["previous_close"] <= 0 for s in WEIGHTS):
        return {"direction": "WAIT", "reason": "invalid prior close"}
    contributions = {
        s: previous_close * w / 100 * (current[s]["price"] - earlier[s]["price"])
        / current[s]["previous_close"] for s, w in WEIGHTS.items()
    }
    contributions["Alphabet"] = contributions.pop("GOOG") + contributions.pop("GOOGL")
    total = sum(contributions.values())
    move = current["SPY"]["price"] - earlier["SPY"]["price"]
    direction = "WAIT"
    if move > 0 and total > 0 and sum(v > 0 for v in contributions.values()) >= 5:
        direction = "CALL_WATCH"
    elif move < 0 and total < 0 and sum(v < 0 for v in contributions.values()) >= 5:
        direction = "PUT_WATCH"
    return {"direction": direction, "spy_move": move, "top_ten": total,
            "contributions": contributions}


def main():
    from moomoo import OpenQuoteContext, RET_OK, SubType

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("contracts", nargs="+")
    parser.add_argument("--output", required=True)
    parser.add_argument("--max-age", type=int, default=60)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    contracts = list(dict.fromkeys(args.contracts))
    for code in contracts:
        contract_key(code)
    symbols = [f"US.{s}" for s in ("SPY", "QQQ", "RSP", "IWM", "USO", *WEIGHTS)]
    ctx = OpenQuoteContext(host=os.getenv("MOOMOO_HOST", "127.0.0.1"),
                           port=int(os.getenv("MOOMOO_PORT", "11111")))
    window = {}
    try:
        for codes, subtype in ((symbols, SubType.QUOTE), (contracts, SubType.ORDER_BOOK)):
            status, error = ctx.subscribe(codes, [subtype], subscribe_push=False)
            if status != RET_OK:
                raise RuntimeError(error)
        with open(args.output, "a", encoding="utf-8") as output:
            while True:
                status, frame = ctx.get_stock_quote(symbols)
                raw_books = {code: ctx.get_order_book(code, 1) for code in contracts}
                now = datetime.now(timezone.utc)
                minute = int(now.timestamp()) // 60
                stocks = stock_rows(frame, now, args.max_age) if status == RET_OK else {}
                books = [option_book(code, book, now, args.max_age) if result == RET_OK
                         else {"code": code, "status": "unavailable"}
                         for code, (result, book) in raw_books.items()]
                window = {m: rows for m, rows in window.items() if m >= minute - 15}
                decision = screen(stocks, window.get(minute - 15, {}))
                window[minute] = stocks
                # This screening output never authorizes opening a position.
                record = {"captured_utc": now.isoformat(), "captured_myt": now.astimezone(MYT).isoformat(),
                          "us_date": now.astimezone(ET).date().isoformat(),
                          "stocks": stocks, "options": books, "screen": decision}
                output.write(json.dumps(record, allow_nan=False) + "\n")
                output.flush()
                if args.once:
                    break
                time.sleep(60 - time.time() % 60)
    finally:
        ctx.close()


if __name__ == "__main__":
    main()
