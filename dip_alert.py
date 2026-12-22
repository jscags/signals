#!/usr/bin/env python3
"""Open a GitHub issue when a watched ETF is set up, or dips.

Two alerts, answering different questions:

  BUY SIGNAL  the rule in wheel.py held: both EMA clouds green and a red day
              past the fund's threshold (wheel.DROP_PCT_BY_TICKER). One issue per qualifying session.
  DIP         the price crossed a depth band below its 20-session high.
              Says nothing about the trend.

NOT SENDING A DIP TWICE, AND NOT GOING QUIET
--------------------------------------------
A selloff is a fortnight, not an instant, so a check that fires whenever
`drawdown >= band` opens an issue every morning until the dip ends. The first
version solved that by staying silent until the fund was back within 2% of
its high. In a long decline that never happens: SOXL alerted on 2026-10-27
and then said nothing for two months, through a fall to -71% and a full
rebound. See decide() for the rule that replaced it.

WHAT IT DOES NOT DO
-------------------
It does not tell you to buy anything. Each issue carries what this repo has
measured about the signal, including that neither one has beaten simply
owning the fund.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

import dips

SCHEMA = """
-- One row per (ticker, depth) that has ever fired. The most recent row per
-- ticker is what decide() measures from. `armed` is left over from the first
-- version and is no longer read.
CREATE TABLE IF NOT EXISTS dip_alert_state (
    ticker     TEXT NOT NULL,
    depth      REAL NOT NULL,
    armed      INTEGER NOT NULL DEFAULT 1,
    last_fired TEXT,
    last_depth REAL,
    issue_url  TEXT,
    updated_at TEXT,
    PRIMARY KEY (ticker, depth)
);
-- One row per buy signal sent, so a session is never announced twice.
CREATE TABLE IF NOT EXISTS setup_alert_state (
    ticker     TEXT NOT NULL,
    day        TEXT NOT NULL,
    issue_url  TEXT,
    updated_at TEXT,
    PRIMARY KEY (ticker, day)
);
"""

# How many sessions back an unsent buy signal is still worth sending. More
# than one, so a failed run delays a signal rather than losing it.
SETUP_LOOKBACK = 3
API = "https://api.github.com"


def ensure(conn):
    conn.executescript(SCHEMA)


def decide(conn, ticker, series, depths=dips.DEPTHS):
    """Which band, if any, should fire for this ticker right now.

    `series` is [(day, drawdown)], oldest first. Fires when a band is crossed
    and any of these holds:

      * nothing has ever fired for this ticker
      * the band is DEEPER than the last one that fired
      * it is a NEW LEG: since the last alert the fund recovered to half that
        band or better, and has now fallen back through it

    The last rule is what keeps a climb out silent without needing a full
    recovery. On the way up, today is always the shallowest reading so far,
    so it can never be twice as deep as the best one.

    The best reading comes from the price series rather than from stored
    state, so a run that never happened cannot leave a gap in it. The reason
    is returned even when nothing fires, because "why was I not told" is the
    question a quiet alerting system eventually has to answer.
    """
    series = [(d, v) for d, v in series if v is not None]
    if not series:
        return None, "no drawdown computed"
    now = series[-1][1]
    matched = [d for d in depths if now >= d]
    if not matched:
        return None, f"-{now:.1f}%, no band crossed"
    deepest = max(matched)

    row = conn.execute(
        "SELECT depth, last_fired FROM dip_alert_state WHERE ticker = ?"
        " AND last_fired IS NOT NULL ORDER BY last_fired DESC, depth DESC",
        (ticker,)).fetchone()
    if row is None:
        return deepest, f"crossed -{deepest:g}% (now -{now:.1f}%)"
    last, fired_on = row
    if deepest > last:
        return deepest, (f"deepened from -{last:g}% to -{deepest:g}% "
                         f"(now -{now:.1f}%)")
    best = min((v for d, v in series if d >= fired_on), default=now)
    if best <= deepest / 2:
        return deepest, (f"new leg down: recovered to -{best:.1f}%, now "
                         f"-{now:.1f}%")
    return None, (f"already alerted at -{last:g}% on {fired_on}; best since "
                  f"-{best:.1f}%, now -{now:.1f}%")


def pending_setups(conn, ticker, rows, lookback=SETUP_LOOKBACK):
    """Recent qualifying sessions that have not been announced."""
    sent = {r[0] for r in conn.execute(
        "SELECT day FROM setup_alert_state WHERE ticker = ?", (ticker,))}
    return [r for r in rows[-lookback:]
            if r["qualifies"] and r["day"] not in sent]


def record_setup(conn, ticker, day, issue_url):
    conn.execute(
        "INSERT OR REPLACE INTO setup_alert_state (ticker, day, issue_url,"
        " updated_at) VALUES (?,?,?,?)",
        (ticker, day, issue_url, datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def record(conn, ticker, depth, drawdown, issue_url, today=None):
    today = (today or date.today()).isoformat()
    conn.execute(
        "INSERT INTO dip_alert_state (ticker, depth, armed, last_fired,"
        " last_depth, issue_url, updated_at) VALUES (?,?,0,?,?,?,?)"
        " ON CONFLICT(ticker, depth) DO UPDATE SET armed = 0,"
        " last_fired = excluded.last_fired, last_depth = excluded.last_depth,"
        " issue_url = excluded.issue_url, updated_at = excluded.updated_at",
        (ticker, depth, today, drawdown, issue_url, today))
    conn.commit()


def evidence(conn, ticker, depth):
    """What followed dips this deep, straight from the stored profile."""
    rows = conn.execute(
        "SELECT horizon, n_episodes, n_outcomes, median, worst, positive"
        " FROM dip_profile WHERE ticker = ? AND depth = ?"
        " ORDER BY horizon", (ticker, depth)).fetchall()
    if not rows:
        return "No dip profile stored for this depth yet."
    out = ["| horizon | episodes | median | worst | positive |",
           "|---|---|---|---|---|"]
    thin = False
    for horizon, n_ep, n_out, median, worst, positive in rows:
        if median is None:
            out.append(f"| {horizon}d | {n_ep} | — | — | — |")
            continue
        if (n_ep or 0) < dips.MIN_EPISODES:
            thin = True
        out.append(f"| {horizon}d | {n_ep} | {median:+.1f}% | {worst:+.1f}% "
                   f"| {positive}/{n_out} |")
    if thin:
        out.append("")
        out.append(f"**Fewer than {dips.MIN_EPISODES} episodes behind at "
                   f"least one row.** Not a tendency; a handful of cases.")
    return "\n".join(out)


def body(conn, ticker, depth, drawdown, close, high, window):
    return "\n".join([
        f"**{ticker} is {drawdown:.1f}% below its "
        f"{dips.HIGH_LOOKBACK}-session high.**",
        "",
        f"- close `{close:,.2f}`, high `{high:,.2f}`",
        f"- crossed the −{depth:g}% band",
        f"- price window behind the figures below: {window}",
        "",
        "### What followed dips this deep",
        "",
        evidence(conn, ticker, depth),
        "",
        "### Read this before acting on it",
        "",
        "This is a notification that a threshold was crossed, not a "
        "recommendation. This repo has looked for an edge in dip depth and "
        "has not found one: medians bounce around zero and are not monotonic "
        "in depth, and the worst outcomes are roughly as bad at every band, "
        "which means buying deeper did not protect.",
        "",
        "A leveraged ETF resets its leverage daily. It decays in choppy "
        "markets and can fail to recover even when the index it tracks does. "
        "The window behind these numbers contains no sustained bear market, "
        "so the case that would hurt most is not in the sample.",
    ])


def track_record(ticker, path="wheel_findings.json"):
    """What the backtest found for this signal, in a sentence."""
    try:
        with open(path) as fh:
            run = json.load(fh)["runs"]["hold"]
        f = run["tickers"][ticker]["filtered"]
    except (OSError, ValueError, KeyError):
        return f"This signal has not been backtested on {ticker}."
    return (f"Backtest, {run['window']['first']} to {run['window']['last']}: "
            f"{f['n']} trades selling puts on this signal summed to "
            f"{f['sum']:+.0f}%, against {f['hold_sum']:+.0f}% for owning "
            f"{ticker} over the same days. No sustained bear market in that "
            f"window.")


def setup_body(ticker, row, latest):
    import wheel
    late = "" if row["day"] == latest["day"] else (
        f"\n**This is late.** The signal was {row['day']}; the newest session "
        f"is {latest['day']}, closing at {latest['close']:,.2f}.\n")
    return "\n".join([
        f"**{ticker} met the setup rule on {row['day']}.**",
        late,
        f"- closed `{row['close']:,.2f}`, {row['move']:+.2f}% on the day "
        f"({ticker} needs −{wheel.drop_for(ticker):g}% or worse)",
        "- both EMA clouds (5/12 and 34/50) green",
        "",
        "Next, at your broker: open the chain about 30 days out, find a "
        "strike paying roughly 5%, sell the cash-secured put, and set the "
        "order to close at 50% profit. This repo cannot see live option "
        "prices, so no strike is suggested here.",
        "",
        track_record(ticker),
        "",
        "A rule was met. That is not a recommendation.",
    ])


def open_issue(repo, token, title, text, labels=("dip-alert",)):
    # Assigned to and mentioning the owner, because an issue opened by a bot
    # may otherwise notify nobody.
    owner = repo.split("/")[0]
    payload = json.dumps({"title": title, "body": f"{text}\n\ncc @{owner}",
                          "labels": list(labels),
                          "assignees": [owner]}).encode()
    request = urllib.request.Request(
        f"{API}/repos/{repo}/issues", data=payload, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json",
                 "User-Agent": "signals-dip-alert"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode()).get("html_url")


def check_ticker(conn, ticker, bars, send):
    """Both alerts for one ticker. `send` opens an issue, or returns None on
    a dry run, in which case nothing is recorded. Returns how many went out."""
    import wheel
    sent = 0
    days = [b[0] for b in bars]
    closes = [float(b[4]) for b in bars]

    # Refuse to alert on a series carrying a corporate action. An unadjusted
    # split reads as an overnight collapse, and both alerts would fire on it
    # with full confidence. Silence here is correct: there is bad data.
    recent = dips.suspect_gaps(days[-(dips.HIGH_LOOKBACK + 1):],
                               closes[-(dips.HIGH_LOOKBACK + 1):])
    splits = [g for g in recent if g["split_like"]]
    if splits:
        g = splits[0]
        print(f"{ticker}: SUSPECT SPLIT on {g['day']} ({g['prev']:.2f} -> "
              f"{g['close']:.2f}, ratio {g['ratio']:.3f}) -- no alert, the "
              f"drawdown here is a corporate action, not a price move")
        return 0

    rows = wheel.evaluate(bars, drop_pct=wheel.drop_for(ticker))
    print(f"{ticker}: buy signal {rows[-1]['day']}: {rows[-1]['why']}")
    for row in pending_setups(conn, ticker, rows):
        url = send(f"BUY SIGNAL: {ticker} is set up "
                   f"({row['move']:+.1f}% red day) — {row['day']}",
                   setup_body(ticker, row, rows[-1]), ("buy-signal",))
        if url:
            record_setup(conn, ticker, row["day"], url)
            sent += 1

    state = dips.current(days, closes)
    depth, why = decide(conn, ticker,
                        list(zip(days, dips.drawdowns(closes))))
    print(f"{ticker}: dip {why}")
    if depth is not None:
        url = send(f"{ticker} −{depth:g}% dip ({state['drawdown']:.1f}% "
                   f"below {dips.HIGH_LOOKBACK}d high) — {days[-1]}",
                   body(conn, ticker, depth, state["drawdown"],
                        state["close"], state["high"],
                        f"{days[0]} to {days[-1]}"), ("dip-alert",))
        if url:
            record(conn, ticker, depth, state["drawdown"], url)
            sent += 1
    return sent


def run(conn, tickers, price_db=None, repo=None, token=None, dry_run=False):
    """Returns (issues opened, tickers that could not be checked)."""
    import market_data
    import wheel
    ensure(conn)
    prices = market_data.connect(price_db)

    def send(title, text, labels):
        if dry_run or not (repo and token):
            print(f"  DRY RUN, would open: {title}")
            return None
        url = open_issue(repo, token, title, text, labels)
        print(f"  opened {url}")
        return url

    opened, broken = 0, []
    for ticker in tickers:
        bars = wheel.load_bars(prices, ticker)
        if len(bars) < dips.HIGH_LOOKBACK + 1:
            print(f"{ticker}: too few bars -- no verdict, not 'no dip'")
            broken.append(ticker)
            continue
        try:
            opened += check_ticker(conn, ticker, bars, send)
        except Exception as exc:
            # One ticker's failure must not cost the others their alerts.
            print(f"::error::{ticker}: {type(exc).__name__}: {exc}")
            broken.append(ticker)
    conn.commit()
    return opened, broken


def replay(tickers, price_db=None, since=None):
    """Every alert these rules would have sent over the stored history."""
    import sqlite3
    import market_data
    import wheel
    prices = market_data.connect(price_db)
    for ticker in tickers:
        bars = wheel.load_bars(prices, ticker)
        days = [b[0] for b in bars]
        dd = dips.drawdowns([float(b[4]) for b in bars])
        setups = [r["day"] for r in wheel.evaluate(
            bars, drop_pct=wheel.drop_for(ticker)) if r["qualifies"]]
        conn = sqlite3.connect(":memory:")
        ensure(conn)
        fired = []
        for i, day in enumerate(days):
            depth, why = decide(conn, ticker, list(zip(days, dd))[:i + 1])
            if depth is not None:
                # Alerts go out on the run after the close, hence the +1.
                record(conn, ticker, depth, dd[i], "replay",
                       today=date.fromisoformat(day) + timedelta(days=1))
                fired.append((day, depth, why))
        print(f"{ticker}: {len(days)} sessions, {len(setups)} buy signals, "
              f"{len(fired)} dip alerts; last buy signals {setups[-3:]}")
        for day, depth, why in fired:
            if since and day >= since:
                print(f"  {day}  -{depth:g}%  {why}")


def selftest():
    import sqlite3
    import wheel
    checks = 0

    def ok(label, cond):
        nonlocal checks
        assert cond, "FAILED: " + label
        checks += 1

    start = date(2026, 1, 1)

    def walk(path, conn=None):
        """Feed drawdowns a day at a time; returns [(index, band)] fired."""
        if conn is None:
            conn = sqlite3.connect(":memory:")
        ensure(conn)
        series, fired = [], []
        for i, value in enumerate(path):
            day = start + timedelta(days=i)
            series.append((day.isoformat(), value))
            picked, _ = decide(conn, "W", series)
            if picked is not None:
                record(conn, "W", picked, value, "u",
                       today=day + timedelta(days=1))
                fired.append((i, picked))
        return fired

    ok("a sustained dip fires once, not once a day",
       walk([0, 9.0, 9.1, 9.4, 8.6, 10.2, 8.2]) == [(1, 8.0)])
    ok("getting deeper fires again",
       walk([0, 9.0, 13.0, 13.5]) == [(1, 8.0), (2, 12.0)])
    ok("the climb out is silent at every band",
       walk([0, 25, 21, 17, 13, 9.5, 8.1, 5.2, 4.0, 3.1, 1.0]) == [(1, 20.0)])
    ok("a wobble around a band does not repeat it",
       walk([0, 8.1, 7.8, 8.2, 7.5, 8.4, 7.0, 8.1]) == [(1, 8.0)])
    ok("a fresh selloff after full recovery fires",
       walk([0, 9.0, 0.5, 9.0]) == [(1, 8.0), (3, 8.0)])

    # THE BUG THIS REPLACED. SOXL's own path, October to December 2026: it
    # fired at -49%, fell to -71%, recovered to -5%, and was still muted.
    soxl = [0, 49.1, 54.0, 70.8, 54.6, 71.2, 59.7, 27.0, 5.3, 4.9]
    ok("a fall past -20% keeps alerting as it deepens",
       walk(soxl) == [(1, 40.0), (2, 50.0), (3, 60.0)])
    ok("and after recovering most of the way, a new drop alerts",
       walk(soxl + [12.5])[-1] == (10, 12.0))
    old = sqlite3.connect(":memory:")
    ensure(old)
    record(old, "W", 20.0, 49.1, "u", today=start)
    ok("state saved by the old version is not stuck either",
       walk([30, 4.9, 12.5], old)[-1] == (2, 12.0))

    ok("no drawdown gives no alert",
       decide(sqlite3.connect(":memory:"), "Y", [("d", None)])[0] is None)
    ok("a shallow wobble gives no alert", walk([0, 1.0, 2.9]) == [])

    # -- buy signals, end to end through check_ticker ---------------------
    def bars_to(moves):
        closes = [100.0 + i for i in range(90)]
        for m in moves:
            closes.append(closes[-1] * (1 + m / 100))
        return [((start + timedelta(days=i)).isoformat(), c, c, c, c, 1)
                for i, c in enumerate(closes)]

    conn = sqlite3.connect(":memory:")
    ensure(conn)
    # The evidence table reads this; an empty one is a valid state.
    conn.executescript(
        "CREATE TABLE dip_profile (ticker TEXT, depth REAL, horizon INT,"
        " n_episodes INT, n_outcomes INT, pending INT, median REAL,"
        " worst REAL, best REAL, positive INT, last_seen TEXT,"
        " window_first TEXT, window_last TEXT, updated_at TEXT);")
    sent = []

    def send(title, text, labels):
        sent.append((title, text, labels))
        return "http://example/1"

    def buys():
        return [t for t, _x, l in sent if "buy-signal" in l]

    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        check_ticker(conn, "T", bars_to([]), send)
        ok("an uptrend with no red day sends nothing", sent == [])
        check_ticker(conn, "T", bars_to([-6]), send)
        ok("a 6% red day in an uptrend sends a buy signal", len(buys()) == 1)
        check_ticker(conn, "T", bars_to([-6]), send)
        ok("the second run of the day does not repeat it", len(buys()) == 1)
        check_ticker(conn, "T", bars_to([-6, 1, 1, 1, 1]), send)
        ok("nor does any later day", len(buys()) == 1)

        fresh = sqlite3.connect(":memory:")
        ensure(fresh)
        fresh.executescript("CREATE TABLE dip_profile AS SELECT 1 AS x"
                            " WHERE 0;")
        missed = pending_setups(fresh, "T", wheel.evaluate(bars_to([-6, 1])))
        ok("a signal missed by a failed run is still sent", len(missed) == 1)
        ok("and says it is late", "This is late" in setup_body(
            "T", missed[0], wheel.evaluate(bars_to([-6, 1]))[-1]))
        ok("but not once it is stale", pending_setups(
            fresh, "T", wheel.evaluate(bars_to([-6, 1, 1, 1]))) == [])
        check_ticker(conn, "D", bars_to([-6]), lambda *a: None)
        ok("a dry run records nothing", conn.execute(
            "SELECT COUNT(*) FROM setup_alert_state WHERE ticker='D'"
            ).fetchone()[0] == 0)
        n = len(sent)
        check_ticker(conn, "S", bars_to([-50]), send)
        ok("a split-like gap sends neither alert", len(sent) == n)
        for tk, move, want in (("SPXL", -3.1, 1), ("SPXL", -2.9, 0),
                               ("TQQQ", -4.1, 1), ("TQQQ", -3.9, 0),
                               ("SOXL", -5.1, 1), ("SOXL", -4.9, 0)):
            one = sqlite3.connect(":memory:")
            ensure(one)
            one.executescript(conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='dip_profile'"
                ).fetchone()[0])
            before = len(buys())
            check_ticker(one, tk, bars_to([move]), send)
            ok(f"{tk} at {move}% sends {want}", len(buys()) - before == want)

    # Evidence must state thinness rather than quote four episodes plainly.
    conn.execute("INSERT INTO dip_profile VALUES"
                 " ('X',8.0,21,4,4,0,39.3,-32.6,50.0,3,'x','a','b','c')")
    ok("a four-episode row is marked thin",
       "Fewer than" in evidence(conn, "X", 8.0))

    print(f"dip_alert selftest: {checks} checks passed")
    return 0


def main():
    import argparse
    import sqlite3
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default="discovery.db")
    ap.add_argument("--tickers", default="TQQQ,SOXL,SPXL")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--replay", metavar="YYYY-MM-DD",
                    help="print what would have been sent since a date")
    ap.add_argument("--test", action="store_true",
                    help="open one test issue, to prove alerts reach you")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    if args.replay:
        replay(tickers, since=args.replay)
        return 0
    repo = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GITHUB_TOKEN")
    if args.test:
        print("opened", open_issue(
            repo, token, "Test alert: this is how a buy signal will reach you",
            "Not a signal. If this arrived by email or on your phone, buy "
            "signals and dip alerts will too. Close it whenever you like.",
            ("test",)))
        return 0
    conn = sqlite3.connect(args.db)
    n, broken = run(conn, tickers, repo=repo, token=token,
                    dry_run=args.dry_run)
    print(f"\n{n} alert(s) opened")
    if broken:
        print(f"::error::could not check {', '.join(broken)}")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
