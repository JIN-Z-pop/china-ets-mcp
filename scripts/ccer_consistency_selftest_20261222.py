#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ccer_consistency_selftest_20261222.py — CCERの分母と「整合」の行の自己検査。

対象: price_anomaly_detect.py の print_ccer_consistency()/ccer_expected()/ccer_consistency() と
main() の表示(分母の2行と整合の行)。実DBは読まない(小さいDBをメモリ上に組む。main()を通す
場面だけ一時ファイルに写す。日付と価格はすべて架空)。

場面(番号は固定):
  (1) 抜けの無い日次                       -> 食い違い0・印なし
  (2) CCERが1日飛ぶ(gap=2)                 -> 食い違い0・印なし
  (3) (2)の後で、飛んだ日の行が遅れて着く  -> 食い違い log/metrics とも1・印あり
  (4) 表に在る日が系列から消える           -> 系列に無い日 log1・metrics1・印あり
  (5) detect()が入れた値・注記と ccer_expected() が一致する
  (6) (3)の状態を main() で通す            -> 分母の2行は保存済みの行から数える(対象外は減らない)
  (7) 値だけ違う(途中の日の価格が訂正される) -> log2・metrics2
  (8) 区分だけ違う(暦の日が増える)         -> log1・metrics1
  (9) 区分だけ違う(暦の日が減る)           -> log1・metrics1
  (10) (8)の後で日次の実行が回る           -> log0・metrics1でも印あり
  (11) metricsにだけ在る日が系列に無い     -> 系列に無い日 log0・metrics1・印あり
  (12) logに行があるのに1行も照合できない  -> 印あり
  (13) main()を通して整合の行が出る
  (14) logにだけ在る日が系列に無い         -> 系列に無い日 log1・metrics0・印あり
  (15) logの値だけが1行違う                -> log1・metrics0・印あり
非対象: 閾値の妥当性・CEA側の指標・実データの欠測・系列に在って表に行が無い日。

Usage: python scripts/ccer_consistency_selftest_20261222.py
"""
import importlib.util
import re
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parent / "price_anomaly_detect.py"

DAYS = ["2030-01-07", "2030-01-08", "2030-01-09", "2030-01-10", "2030-01-11",
        "2030-01-14", "2030-01-15"]
# 1取引日ごとに+1.0(どの日の前日比も閾値10%より小さい)
PRICES = {d: 80.0 + i for i, d in enumerate(DAYS)}
SKIPPED = "2030-01-10"      # (2)(3)(9)で飛ぶ日
NEXT_DAY = "2030-01-11"     # 飛んだ日の翌取引日
CORRECTED = "2030-01-09"    # (7)で価格が訂正される日
EXTRA_CEA = "2030-01-12"    # (8)(10)で暦に増える日
FLAG = "要確認（再実行で直るとは限らない）"


def _load_module():
    spec = importlib.util.spec_from_file_location("price_anomaly_detect", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DB_PATH = None      # 実DBを指さない((13)だけ一時ファイルを指定する)
    return mod


def _add_cea(conn, date):
    conn.execute("INSERT INTO cea_daily VALUES (?,?,?,?,?,?,?,?)",
                 (date, 50.0, 51.0, 49.0, 50.0, 1000.0, 100.0, f"{date} 20:00:00"))


def _add_ccer(conn, date, fetched_at=None):
    conn.execute("INSERT INTO ccer_daily VALUES (?,?,?)",
                 (date, PRICES[date], fetched_at or f"{date} 20:00:00"))


def _make_db(m, ccer_days):
    """CEAは全取引日(市場カレンダーの代理)、CCERは指定した日だけを持つDBを作り、全期間を判定する。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE cea_daily (date TEXT PRIMARY KEY, opening_price REAL, high_price REAL, "
        "low_price REAL, closing_price REAL, listed_volume REAL, block_volume REAL, "
        "fetched_at TEXT)")
    conn.execute("CREATE TABLE ccer_daily (date TEXT PRIMARY KEY, avg_price REAL, fetched_at TEXT)")
    conn.execute(m.DDL)
    conn.execute(m.DDL_METRICS)
    for d in DAYS:
        _add_cea(conn, d)
    for d in ccer_days:
        _add_ccer(conn, d)
    _judge(m, conn, backfill=True)
    return conn


def _judge(m, conn, backfill):
    """main()と同じ順: logへの挿入 -> 非日次の是正 -> 多軸指標。"""
    m.detect(conn, "CCER", backfill=backfill)
    m.backfill_ccer_gap_fix(conn)
    m.detect_metrics(conn, backfill=backfill)
    conn.commit()


def _parse(out):
    """表示から整合の行の数字を読み取る。行が無ければ例外(呼び出し側で落ちる)。"""
    chk = re.search(r"^.*\[CCER 整合\].*$", out, re.M).group(0)

    def nums(pattern):
        return tuple(int(x) for x in re.search(pattern, chk).groups())

    return {
        "log": nums(r"log=(\d+)行")[0],
        "metrics": nums(r"metrics=(\d+)行")[0],
        "compared": nums(r"照合 log (\d+)行・metrics (\d+)行"),
        "absent": nums(r"系列に無い日 log (\d+)行・metrics (\d+)行"),
        "flag": chk.endswith(FLAG),
    }


def _report(m, conn):
    """本番と同じ表示関数を通す。"""
    buf = StringIO()
    with redirect_stdout(buf):
        m.print_ccer_consistency(conn)
    return _parse(buf.getvalue())


def _late_arrival(m):
    """(2)の状態を作ってから、飛んでいた日の行を遅れて着かせ、日次の実行をもう一度回す。"""
    conn = _make_db(m, [d for d in DAYS if d != SKIPPED])
    _add_ccer(conn, SKIPPED, fetched_at="2030-01-16 09:00:00")
    _judge(m, conn, backfill=False)
    return conn


def _run_main(m, conn):
    """DBを一時ファイルに写して main() を引数なしで実行し、表示を返す。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "selftest.db"
        copy = sqlite3.connect(path)
        conn.backup(copy)
        copy.close()
        original_argv = sys.argv
        m.DB_PATH = path
        sys.argv = ["price_anomaly_detect.py"]
        buf = StringIO()
        try:
            with redirect_stdout(buf):
                m.main()
        finally:
            sys.argv = original_argv
            m.DB_PATH = None
    return buf.getvalue()


def run():
    m = _load_module()
    fails = 0
    total = 0

    def check(name, ok, detail=""):
        nonlocal fails, total
        total += 1
        print(f"  {'OK' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            fails += 1

    def counts(r):
        return r["log"], r["metrics"], r["flag"]

    # (1)
    r = _report(m, _make_db(m, DAYS))
    check("(1) 抜けの無い日次: 食い違い0・系列に無い日0・印なし",
          counts(r) == (0, 0, False) and r["absent"] == (0, 0), f"{r}")
    check("(1) 照合した行が 1 行以上ある(0 行の一致を合格と読まない)",
          r["compared"] == (len(DAYS) - 1, len(DAYS) - 1), f"compared={r['compared']}")

    # (2)
    r = _report(m, _make_db(m, [d for d in DAYS if d != SKIPPED]))
    check("(2) 1日飛び: 食い違い0・印なし", counts(r) == (0, 0, False), f"{r}")

    # (3)
    r = _report(m, _late_arrival(m))
    check("(3) 遅れて着いた後: 食い違い log=1・metrics=1・印が出る",
          counts(r) == (1, 1, True), f"{r}")

    # (4) 最後の日を系列から消す(他の日の前日比は変わらない)
    conn = _make_db(m, DAYS)
    conn.execute("DELETE FROM ccer_daily WHERE date=?", (DAYS[-1],))
    r = _report(m, conn)
    check("(4) 表に在る日が系列から消える: 系列に無い日1/1・食い違い0でも印",
          r["absent"] == (1, 1) and counts(r) == (0, 0, True), f"{r}")

    # (5) detect()と ccer_expected() の一致(非日次の行と日次の行の両方を含む状態で)
    conn = _make_db(m, [d for d in DAYS if d != SKIPPED])
    expected = m.ccer_expected(conn)
    rows = conn.execute(
        "SELECT date, metric_value, notes FROM price_anomaly_log WHERE market='CCER'").fetchall()
    diff = [d for d, v, notes in rows
            if round(expected[d][0], 4) != v or ("非日次" in notes) != (expected[d][1] > 1)]
    kinds = {expected[d][1] > 1 for d, _v, _n in rows}
    check("(5) detect()の値・注記 == ccer_expected(): 不一致0(両方の区分を含む)",
          len(rows) > 0 and kinds == {True, False} and not diff,
          f"rows={len(rows)} kinds={sorted(kinds)} diff={diff}")
    check("(5) 飛んだ日の翌日の区分はgap=2", expected[NEXT_DAY][1] == 2, f"{expected[NEXT_DAY]}")

    # (6)(13) は、遅れて着いた後の状態を main() に1回通した同じ表示を読む
    out = _run_main(m, _late_arrival(m))
    # (6) 発火数と同じく保存済みの行から数える。翌日の行は非日次のまま残るので対象外は1
    den = [x for x in out.splitlines() if " 分母]" in x]
    check("(6) 分母の2行は保存済みの行から数える(遅れて着いた後も対象外は減らない)",
          den == [
              "  [CEA 分母] 5行中 判定対象=5・対象外(非日次)=0・発火=0件(0.0%=判定分母基準)",
              "  [CCER 分母] 6行中 判定対象=5・対象外(非日次)=1・発火=0件(0.0%=判定分母基準)",
          ], f"{den}")

    # (7) 値だけ違う: 訂正した日とその翌日の前日比が変わる(区分は変わらない)
    conn = _make_db(m, DAYS)
    conn.execute("UPDATE ccer_daily SET avg_price=avg_price+0.5 WHERE date=?", (CORRECTED,))
    r = _report(m, conn)
    check("(7) 値だけ違う: log=2・metrics=2・印", counts(r) == (2, 2, True), f"{r}")

    # (8) 区分だけ違う(暦の日が増える)
    conn = _make_db(m, DAYS)
    _add_cea(conn, EXTRA_CEA)
    r = _report(m, conn)
    check("(8) 区分だけ違う(暦の日が増える): log=1・metrics=1・印", counts(r) == (1, 1, True), f"{r}")

    # (9) 区分だけ違う(暦の日が減る)
    conn = _make_db(m, [d for d in DAYS if d != SKIPPED])
    conn.execute("DELETE FROM cea_daily WHERE date=?", (SKIPPED,))
    r = _report(m, conn)
    check("(9) 区分だけ違う(暦の日が減る): log=1・metrics=1・印", counts(r) == (1, 1, True), f"{r}")

    # (10) 日次の実行はlogの注記を付け直すが、metricsは取得時刻が同じなので残る
    conn = _make_db(m, DAYS)
    _add_cea(conn, EXTRA_CEA)
    _judge(m, conn, backfill=False)
    r = _report(m, conn)
    check("(10) metricsだけが食い違う: log=0・metrics=1でも印",
          counts(r) == (0, 1, True), f"{r}")

    # (11) metricsにだけ在る日が系列に無い
    conn = _make_db(m, DAYS)
    conn.execute("DELETE FROM ccer_daily WHERE date=?", (DAYS[-1],))
    conn.execute("DELETE FROM price_anomaly_log WHERE date=?", (DAYS[-1],))
    r = _report(m, conn)
    check("(11) metricsにだけ在る日が系列に無い: 系列に無い日0/1・印",
          r["absent"] == (0, 1) and counts(r) == (0, 0, True), f"{r}")

    # (12) logに行があるのに1行も照合できない
    conn = _make_db(m, DAYS)
    conn.execute("DELETE FROM ccer_daily")
    r = _report(m, conn)
    check("(12) 照合できた行が0: 食い違い0でも印",
          r["compared"] == (0, 0) and r["absent"] == (len(DAYS) - 1, len(DAYS) - 1)
          and counts(r) == (0, 0, True), f"{r}")

    # (13) main()を通して整合の行が出る
    try:
        r = _parse(out)
    except AttributeError:      # 整合の行が表示に無い
        r = None
    check("(13) main()の表示に整合の行が出る(log=1・metrics=1・印)",
          r is not None and counts(r) == (1, 1, True), f"{r}")

    # (14) logにだけ在る日が系列に無い
    conn = _make_db(m, DAYS)
    conn.execute("DELETE FROM ccer_daily WHERE date=?", (DAYS[-1],))
    conn.execute("DELETE FROM price_anomaly_metrics WHERE market='CCER' AND date=?", (DAYS[-1],))
    r = _report(m, conn)
    check("(14) logにだけ在る日が系列に無い: 系列に無い日1/0・印",
          r["absent"] == (1, 0) and counts(r) == (0, 0, True), f"{r}")

    # (15) logの値だけが1行違う(metricsは系列と一致したまま)
    conn = _make_db(m, DAYS)
    conn.execute("UPDATE price_anomaly_log SET metric_value=metric_value+0.0001 "
                 "WHERE market='CCER' AND date=?", (CORRECTED,))
    r = _report(m, conn)
    check("(15) logの値だけが違う: log=1・metrics=0・印",
          counts(r) == (1, 0, True), f"{r}")

    print(f"\n=== {'ALL PASS' if fails == 0 else f'{fails} FAIL(S)'} "
          f"({total}件・対象=分母の2行と整合の行(場面1-15)・"
          f"非対象=閾値の妥当性/CEA側の指標/実データの欠測/発火がある時の率) ===")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(run())
