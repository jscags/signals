#!/usr/bin/env python3
"""Steps 1-3 and 8-9 of the put-selling process: is a ticker set up today?

This module is deliberately only the PRICE half of the process. Steps 4-7 are
strikes and premium, and --probe-brent's sibling settled what is available
there: the free tier answers a live options chain with 403 NOT_AUTHORIZED, so
nothing here can tell you which strike pays 5%. It can tell you whether a
ticker is in a state where you should go and look, which is what steps 1-3
actually are.

That division is honest rather than reluctant. A screener that guessed at a
premium it could not see would be inventing the most important number in the
trade.

WHAT "SET UP" MEANS HERE
------------------------
    step 1   the ticker is one of a small fixed watchlist (your choice, not
             the screener's -- it is a list, not a ranking)
    step 2   both EMA clouds are green, meaning the fast EMA of each pair sits
             above the slow one
    step 3   the most recent session closed down by at least the drop
             threshold

All three must hold on the SAME day. A ticker that had a 5% red day a
fortnight ago is not set up now, and a ticker whose clouds turned green
yesterday after a red day the week before never had a qualifying day at all.

POINT IN TIME
-------------
Every EMA on day D is computed from closes through D and no further. This is
the same discipline setup_pit.py enforces for filings, for the same reason: a
backtest that lets day D see day D+1 produces a rule that cannot be traded.
The signal day is the red close; the earliest honest entry is the next open,
which is what the backtest uses.
"""

import sys

# The two clouds. These are the common daily-chart pair -- a fast cloud for
# the near-term trend and a slower one for the prevailing one -- but they are
# a parameter, not a law, and the backtest sweeps them. If your charts use a
# different pairing, change these and the numbers follow.
CLOUDS = ((5, 12), (34, 50))

# "Roughly 5%" from step 3. Also swept: the difference between 4% and 6% on a
# 3x fund is the difference between a common event and a rare one, and that
# changes how often capital is deployed more than any other single choice.
DROP_PCT = 5.0
# Per fund, because all three are 3x but the indexes under them are not equally
# jumpy: at 5% SOXL signalled 25 times in two years and SPXL once. Set on
# 2026-12-22 from how often each fires, NOT from which did best -- `--report`
# prints that study, and the samples are too small to choose on.
DROP_PCT_BY_TICKER = {"SOXL": 5.0, "TQQQ": 4.0, "SPXL": 3.0}


def drop_for(ticker, override=None):
    """The red-day threshold for a fund: an explicit override, its own
    setting, or the default."""
    if override is not None:
        return override
    return DROP_PCT_BY_TICKER.get(ticker, DROP_PCT)


def ema(closes, span):
    """Standard EMA, seeded with the SMA of the first `span` closes.

    Returns a list the same length as `closes`, with None for every position
    before the seed is complete. The Nones matter: a chart library would
    happily start the line at bar 0 and the first few values would be mostly
    an artifact of the seed, which on a 50-period EMA is two and a half months
    of made-up trend.
    """
    if span <= 0:
        raise ValueError("span must be positive")
    out = [None] * len(closes)
    if len(closes) < span:
        return out
    seed = sum(closes[:span]) / span
    out[span - 1] = seed
    k = 2.0 / (span + 1.0)
    prev = seed
    for i in range(span, len(closes)):
        prev = closes[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def cloud_greens(closes, clouds=CLOUDS):
    """Per-day: is every cloud green? None until all EMAs are defined.

    None is not False. A day before the slowest EMA has enough history is a
    day we cannot judge, and calling it "not green" would silently turn the
    first fifty sessions of any series into a run of negative answers.
    """
    pairs = [(ema(closes, fast), ema(closes, slow)) for fast, slow in clouds]
    out = []
    for i in range(len(closes)):
        values = [(f[i], s[i]) for f, s in pairs]
        if any(f is None or s is None for f, s in values):
            out.append(None)
        else:
            out.append(all(f > s for f, s in values))
    return out


def daily_moves(closes):
    """Close-to-close percentage change, None for the first bar."""
    out = [None]
    for i in range(1, len(closes)):
        prev = closes[i - 1]
        out.append(None if not prev else (closes[i] - prev) / prev * 100.0)
    return out


def evaluate(bars, clouds=CLOUDS, drop_pct=DROP_PCT):
    """Per-day verdicts for one ticker. `bars` is [(date, open, ..., close)].

    Returns a list of dicts, one per bar, each carrying every input to the
    decision rather than just the verdict. A screener that says "no setup"
    without saying which of the three conditions failed is unauditable, and
    the whole point of this repo is that an absence has to be explicable.
    """
    if not bars:
        return []
    days = [b[0] for b in bars]
    closes = [float(b[4]) for b in bars]
    opens = [b[1] for b in bars]
    greens = cloud_greens(closes, clouds)
    moves = daily_moves(closes)
    out = []
    for i, day in enumerate(days):
        green, move = greens[i], moves[i]
        if green is None:
            why, qualifies = "not enough history for the clouds", False
        elif move is None:
            why, qualifies = "no previous close to measure against", False
        elif not green:
            why, qualifies = "clouds not both green", False
        elif move > -drop_pct:
            why = f"no {drop_pct:g}% red day ({move:+.2f}%)"
            qualifies = False
        else:
            why, qualifies = f"qualifies ({move:+.2f}%)", True
        out.append({"day": day, "close": closes[i], "move": move,
                    "open": opens[i], "intraday": intraday(opens[i],
                                                           closes[i]),
                    "clouds_green": green, "qualifies": qualifies,
                    "why": why})
    return out


def intraday(open_, close):
    """Close against the SAME session's open, in percent, or None.

    A different measurement from `move`, which is close against the PREVIOUS
    close and is what the red-day rule is written in. The two disagree
    whenever a session gaps: a fund can open far below yesterday's close,
    rally all day, and finish red on the rule while being green from the
    open. Both are true and they answer different questions, so this is
    reported alongside `move` rather than instead of it, and the setup rule
    is untouched.

    A missing or non-positive open is None, never 0.0 -- these funds do not
    open at zero, so a zero is a gap in the feed, and dividing by it would
    either crash or invent a number.
    """
    try:
        o, c = float(open_), float(close)
    except (TypeError, ValueError):
        return None
    if o <= 0:
        return None
    return (c - o) / o * 100.0


def latest_state(bars, clouds=CLOUDS, drop_pct=DROP_PCT):
    """What the page shows: today's verdict plus how long the clouds have held.

    The streak is included because step 8 is "live your life until the next red
    day" -- the useful thing to see at a glance is not only whether today
    qualifies but whether the ticker is in the waiting state at all.
    """
    rows = evaluate(bars, clouds, drop_pct)
    if not rows:
        return None
    last = dict(rows[-1])
    streak = 0
    for row in reversed(rows):
        if row["clouds_green"] is True:
            streak += 1
        else:
            break
    last["green_streak"] = streak
    recent = [r for r in rows if r["qualifies"]]
    last["last_qualified"] = recent[-1]["day"] if recent else None
    last["qualified_count"] = len(recent)
    return last


def load_bars(conn, ticker):
    """Bars for one ticker in the shape evaluate() wants, oldest first."""
    return conn.execute(
        "SELECT day, open, high, low, close, volume FROM prices"
        " WHERE ticker = ? AND close > 0 ORDER BY day", (ticker,)).fetchall()


def report(tickers, clouds=CLOUDS, drop_pct=None):
    """Today's state and how often this fired, for the whole watchlist.

    The frequency is the number that decides whether the process is tradeable
    at all. A rule that qualified twice in two years is not a system, and one
    that qualifies weekly means capital is always committed -- which is a very
    different trade from the one the steps describe.
    """
    import market_data
    conn = market_data.connect()
    fetched, cached, failed = market_data.refresh(conn, list(tickers))
    print(f"\nprices: {fetched} fetched, {cached} cached, {failed} failed\n")

    print(f"clouds {clouds}")
    print("=" * 72)
    any_rows = False
    for ticker in tickers:
        bars = load_bars(conn, ticker)
        if not bars:
            # Never silently. An unpriceable ticker is a known unknown.
            print(f"\n{ticker}: NO PRICE DATA -- not 'no setup', no data")
            continue
        any_rows = True
        drop = drop_for(ticker, drop_pct)
        rows = evaluate(bars, clouds, drop)
        state = latest_state(bars, clouds, drop)
        judged = [r for r in rows if r["clouds_green"] is not None]
        hits = [r for r in rows if r["qualifies"]]
        span = f"{bars[0][0]} .. {bars[-1][0]}"
        print(f"\n{ticker}  {len(bars)} sessions  {span}")
        print(f"  judgeable days: {len(judged)} "
              f"(the first {len(rows) - len(judged)} lack EMA history)")
        green = sum(1 for r in judged if r["clouds_green"])
        print(f"  clouds green on {green}/{len(judged)} "
              f"({green / len(judged) * 100:.0f}%)")
        print(f"  qualifying days at -{drop:g}%: {len(hits)}", end="")
        if judged:
            print(f"  (one every {len(judged) / len(hits):.0f} sessions)"
                  if hits else "  -- the rule never fired")
        else:
            print()
        if hits:
            print(f"  most recent: {', '.join(r['day'] for r in hits[-5:])}")
        # Corporate actions, before any statistic derived from the series.
        import dips as _dips
        gaps = _dips.suspect_gaps(
            [b[0] for b in bars], [float(b[4]) for b in bars])
        for g in gaps:
            kind = (f"SPLIT-LIKE (ratio {g['ratio']:.3f} ~ "
                    f"{g['split_like']})" if g["split_like"]
                    else "large but not split-like")
            print(f"  !! {g['day']}: {g['prev']:.2f} -> {g['close']:.2f}"
                  f"  {g['move']:+.1f}%  {kind}")
        if not gaps:
            print("  no suspect single-session gaps")
        print(f"  TODAY ({state['day']}): "
              f"{'SET UP' if state['qualifies'] else 'no'} -- {state['why']}")
        print(f"    clouds green {state['green_streak']} session(s) running")
    if not any_rows:
        return 1
    print("\n" + "=" * 72)
    print("Steps 4-7 are not answered here and cannot be: the free tier")
    print("refuses a live options chain (403). For a ticker marked SET UP,")
    print("the strike and premium are a question for your broker.")
    return 0


STUDY_DROPS = (2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0)
STUDY_HORIZONS = (5, 21, 63)


def forward_from_open(bars, i, horizon):
    """Buy the open after day i, sell `horizon` sessions after day i."""
    if i + horizon >= len(bars) or not bars[i + 1][1]:
        return None
    entry = float(bars[i + 1][1])
    return (float(bars[i + horizon][4]) - entry) / entry * 100.0


def study(tickers, clouds=CLOUDS, drops=STUDY_DROPS):
    """How each red-day threshold would have done, per ticker.

    The first line of each block is every day the clouds were green, red day
    or not. That is the bar: a threshold that does no better than it is only
    choosing WHEN to buy an uptrend, not finding better days to do it.

    `spells` counts signals at least 10 sessions apart. Two signals in one
    week share nearly all of their outcome, so spells is the honest sample.
    """
    import market_data
    conn = market_data.connect()
    for ticker in tickers:
        bars = load_bars(conn, ticker)
        if not bars:
            print(f"\n{ticker}: NO PRICE DATA")
            continue
        rows = evaluate(bars, clouds, 0.0)
        print(f"\n{ticker}  {bars[0][0]} .. {bars[-1][0]}")
        print(f"  {'':>10} {'days':>5} {'spells':>6}" + "".join(
            f" | {h:>2}d median  worst   up" for h in STUDY_HORIZONS))
        for drop in (None,) + tuple(drops):
            idx = [i for i, r in enumerate(rows) if r["clouds_green"]
                   and (drop is None or (r["move"] is not None
                                         and r["move"] <= -drop))]
            spells, last = 0, None
            for i in idx:
                if last is None or i - last >= 10:
                    spells, last = spells + 1, i
            line = (f"  {'any green' if drop is None else f'-{drop:g}%':>10}"
                    f" {len(idx):>5} {spells:>6}")
            for h in STUDY_HORIZONS:
                got = sorted(v for v in (forward_from_open(bars, i, h)
                                         for i in idx) if v is not None)
                line += (f" | {got[len(got) // 2]:+9.1f}% {got[0]:+5.0f}% "
                         f"{sum(v > 0 for v in got):>2}/{len(got):<3}"
                         if got else f" | {'-':>22}")
            print(line)
    return 0


def selftest():
    """Arithmetic and edge cases, offline. No network, no database."""
    checks = 0

    def ok(label, cond):
        nonlocal checks
        assert cond, "FAILED: " + label
        checks += 1

    # EMA against a hand-computed case.
    closes = [1.0, 2.0, 3.0, 4.0, 5.0]
    got = ema(closes, 3)
    ok("EMA is None before its seed", got[0] is None and got[1] is None)
    ok("EMA seeds on the SMA", abs(got[2] - 2.0) < 1e-12)
    # k = 2/4 = .5 -> 4*.5 + 2*.5 = 3.0 -> 5*.5 + 3*.5 = 4.0
    ok("EMA steps correctly", abs(got[3] - 3.0) < 1e-12
       and abs(got[4] - 4.0) < 1e-12)
    ok("EMA of a too-short series is all None", ema([1.0, 2.0], 5) == [None] * 2)

    # A flat series cannot be green: fast == slow is not fast > slow.
    flat = [10.0] * 80
    ok("a flat series is not green", cloud_greens(flat)[-1] is False)
    # A monotonically rising series must be.
    rising = [10.0 + i for i in range(80)]
    ok("a rising series is green", cloud_greens(rising)[-1] is True)
    # Falling must not be.
    falling = [100.0 - i for i in range(80)]
    ok("a falling series is not green", cloud_greens(falling)[-1] is False)
    # Before the slowest EMA is defined, the answer is None, not False.
    ok("unjudgeable days are None, not False",
       cloud_greens(rising)[40] is None)

    # The three conditions must coincide on one day.
    bars = [(f"2026-01-{i + 1:02d}", 0, 0, 0, 10.0 + i) for i in range(80)]
    rows = evaluate(bars)
    ok("a steadily rising series never qualifies",
       not any(r["qualifies"] for r in rows))
    ok("and says why", "no 5% red day" in rows[-1]["why"])

    # Now drop the last close 6% from a green uptrend -> qualifies.
    drop = list(bars)
    prev = drop[-2][4]          # the close the move is measured AGAINST
    drop[-1] = ("2026-03-22", 0, 0, 0, prev * 0.94)
    rows = evaluate(drop)
    ok("a 6% red day in a green trend qualifies", rows[-1]["qualifies"])

    # Same drop with the clouds red must NOT qualify -- this is the condition
    # most likely to be quietly dropped, since a big red day is the eye-catching
    # part and the trend filter is the boring part that does the work.
    down = [(f"2026-01-{i + 1:02d}", 0, 0, 0, 100.0 - i) for i in range(80)]
    prev = down[-2][4]
    down[-1] = ("2026-03-22", 0, 0, 0, prev * 0.94)
    rows = evaluate(down)
    ok("a red day in a downtrend does not qualify", not rows[-1]["qualifies"])
    ok("and blames the clouds", rows[-1]["why"] == "clouds not both green")

    # A drop of exactly the threshold counts; a hair less does not.
    for pct, expect in ((-5.0, True), (-4.99, False)):
        edge = list(bars)
        prev = edge[-2][4]
        edge[-1] = ("2026-03-22", 0, 0, 0, prev * (1 + pct / 100.0))
        ok(f"a {pct}% day qualifies={expect}",
           evaluate(edge)[-1]["qualifies"] is expect)

    ok("no bars gives no rows", evaluate([]) == [])
    ok("no bars gives no state", latest_state([]) is None)

    state = latest_state(drop)
    ok("state reports the green streak", state["green_streak"] > 0)
    ok("state reports the last qualifying day",
       state["last_qualified"] == "2026-03-22")

    # -- close against the open, which is NOT close against yesterday ----
    ok("a close above its open is positive",
       abs(intraday(100.0, 105.0) - 5.0) < 1e-12)
    ok("a close below its open is negative",
       abs(intraday(100.0, 95.0) + 5.0) < 1e-12)
    ok("an unchanged session is zero, not None", intraday(100.0, 100.0) == 0.0)
    # These funds do not open at zero; a zero is a hole in the feed, and
    # dividing by it would either crash or invent a number.
    for bad in (0, 0.0, -1.0, None, "", "n/a"):
        ok(f"a {bad!r} open gives None rather than a number",
           intraday(bad, 100.0) is None)
    ok("a missing close gives None too", intraday(100.0, None) is None)

    # The two measures must disagree on a gap, which is the whole reason
    # both are shown: open far below yesterday's close, rally all day,
    # finish red on the rule and green from the open.
    gap = [("d1", 100.0, 100.0, 100.0, 100.0, 1),
           ("d2", 90.0, 97.0, 90.0, 96.0, 1)]
    rows = evaluate(gap + [], ((1, 2), (1, 2)))
    last = rows[-1]
    ok("the red-day rule still measures close against the previous close",
       abs(last["move"] + 4.0) < 1e-9)
    ok("while vs-open is positive on the same session",
       last["intraday"] is not None and last["intraday"] > 6.0)
    ok("so the two genuinely disagree on a gap day",
       (last["move"] < 0) and (last["intraday"] > 0))
    ok("and the open travels with the row", last["open"] == 90.0)

    ok("each fund has its own threshold", (drop_for("SOXL"), drop_for("TQQQ"),
                                            drop_for("SPXL")) == (5.0, 4.0, 3.0))
    ok("an unlisted fund gets the default", drop_for("UPRO") == DROP_PCT)
    ok("and an explicit value beats both", drop_for("SPXL", 7.0) == 7.0)

    print(f"wheel selftest: {checks} checks passed")
    return 0


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", action="store_true",
                    help="fetch prices and report today's state plus how "
                         "often the rule has fired")
    ap.add_argument("--tickers", default="TQQQ,SOXL,SPXL",
                    help="comma-separated watchlist (your step 1)")
    ap.add_argument("--drop", type=float, default=None,
                    help="one red-day threshold for every ticker, instead of "
                         "each fund's own")
    ap.add_argument("--clouds", default="5/12,34/50",
                    help="EMA cloud pairs, e.g. 5/12,34/50")
    args = ap.parse_args()
    if not args.report:
        return selftest()
    clouds = tuple(tuple(int(n) for n in pair.split("/"))
                   for pair in args.clouds.split(","))
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    code = report(tickers, clouds, args.drop)
    return code or study(tickers, clouds)


if __name__ == "__main__":
    sys.exit(main())
