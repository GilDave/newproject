"""ENA 저장소에서 실행(ena_audit.py 를 프로젝트 루트에 두고 tests/ 로 복사)."""
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ena_audit as au  # noqa: E402

H4 = 4 * 3_600_000


def make_env(tmp_path, *, lag_bars=0, halted=False, stop=False, orders_src=True, cycles=6):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"mode": "paper", "data_dir": str(data), "trend": {"btc_shadow": True}}), encoding="utf-8")
    now = int(time.time() * 1000)
    last = (now // H4) * H4 - H4 - lag_bars * H4
    con = sqlite3.connect(data / "bot.db")
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts_ms INTEGER, kind TEXT, data TEXT)")
    con.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
    for i in range(cycles):
        ts = last - (cycles - 1 - i) * H4
        rec = {"ts": ts, "price": 0.1, "raw_target": -0.5, "mult": 1.0, "why": [], "target_exposure": -0.5, "qty": -1000.0 if i >= 2 else 0.0, "delta": -1000.0 if i == 2 else 0.0, "equity": 1000.0}
        con.execute("INSERT INTO events (ts_ms, kind, data) VALUES (?, 'trend_cycle', ?)", (ts + H4 + 120_000, json.dumps(rec)))
        con.execute("INSERT INTO events (ts_ms, kind, data) VALUES (?, 'trend_shadow', ?)", (ts + H4 + 120_000, json.dumps({"ts": ts, "equity": 1000.0})))
        con.execute("INSERT INTO events (ts_ms, kind, data) VALUES (?, 'funding', ?)", (ts + H4 + 120_000, json.dumps({"mode": "actual"})))
    con.execute("INSERT INTO kv VALUES ('trend_last_ts', ?)", (json.dumps(last),))
    con.execute("INSERT INTO kv VALUES ('risk_state', ?)", (json.dumps({"halted": halted, "halt_reason": "max_drawdown 11%", "peak_equity": 1000}),))
    con.commit(); con.close()
    if stop:
        (data / "STOP").write_text("x")
    (tmp_path / "ena_bot").mkdir(exist_ok=True)
    (tmp_path / "ena_bot/main.py").write_text("def cmd_trend_run(cfg, args):\n    eng = TrendEngine(cfg, client, PaperTrendBroker(cfg), store)\n\ndef cmd_x():\n    LiveBroker()\n" if orders_src else "pass", encoding="utf-8")
    (tmp_path / "ena_bot/trend_engine.py").write_text("class TrendEngine:\n    pass\n", encoding="utf-8")
    return tmp_path


def run(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc = au.main(["--config", "config.json"])
    return rc, capsys.readouterr().out


def test_healthy_state_has_no_failures_and_states_that_orders_are_paper_only(tmp_path, capsys, monkeypatch):
    make_env(tmp_path)
    rc, out = run(tmp_path, capsys, monkeypatch)
    assert "연결돼 있지 않습니다" in out and "PaperTrendBroker" in out and "최신 봉까지 처리됨" in out and "전면 정지 아님" in out
    assert "BTC 필터 그림자 계좌: 이번 봉에 기록됨" in out
    assert "처리하지 못한 4시간 봉" not in out


def test_lagging_halted_and_kill_switch_are_reported_as_problems(tmp_path, capsys, monkeypatch):
    make_env(tmp_path, lag_bars=3, halted=True, stop=True)
    rc, out = run(tmp_path, capsys, monkeypatch)
    assert rc == 1 and "처리하지 못한 4시간 봉이 3개" in out and "전면 정지(halted) 상태" in out and "킬 스위치 파일(data/STOP)이 있습니다" in out


def test_missing_db_and_unrecognized_code_are_flagged(tmp_path, capsys, monkeypatch):
    (tmp_path / "data").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"data_dir": str(tmp_path / "data")}), encoding="utf-8")
    rc, out = run(tmp_path, capsys, monkeypatch)
    assert rc == 1 and "bot.db 가 없습니다" in out


def test_helpers():
    assert au.ago(None, 0) == "기록 없음" and au.ago(0, 0) == "기록 없음" and au.ago(1000, 1000 + 90_000) == "90초 전" and au.ago(1, 1 + 3 * 86_400_000) == "3일 전"
    assert au.J("not json") == {} and au.kst(None) == "—"


def test_new_risk_key_wins_and_old_halt_does_not_alarm(tmp_path, capsys, monkeypatch):
    make_env(tmp_path, halted=True)                               # 옛 공용 키만 정지
    con = sqlite3.connect(tmp_path / "data/bot.db")
    con.execute("INSERT INTO kv VALUES ('trend_risk_state', ?)", (json.dumps({"halted": False, "peak_equity": 1100}),))
    con.commit(); con.close()
    rc, out = run(tmp_path, capsys, monkeypatch)
    assert "전면 정지 아님" in out and "trend_risk_state(추세 봇 전용)" in out and "영향이 없습니다" in out and "전면 정지(halted) 상태" not in out


def test_live_order_words_in_trend_engine_are_flagged(tmp_path, capsys, monkeypatch):
    make_env(tmp_path)
    (tmp_path / "ena_bot/trend_engine.py").write_text("client.create_market_order()", encoding="utf-8")
    rc, out = run(tmp_path, capsys, monkeypatch)
    assert "실주문과 관련된 요소가 보입니다" in out


def test_wired_exchange_broker_is_reported_instead_of_claiming_paper_only(tmp_path, capsys, monkeypatch):
    make_env(tmp_path)
    (tmp_path / "ena_bot/main.py").write_text("def cmd_trend_run(cfg, args):\n    broker = make_trend_broker(cfg, args)\n", encoding="utf-8")
    (tmp_path / "ena_bot/trend_live.py").write_text("class TrendLiveBroker:\n    pass\n", encoding="utf-8")
    rc, out = run(tmp_path, capsys, monkeypatch)
    assert "거래소 주문 브로커(trend_live.py)가 연결돼 있습니다" in out and "거래소로 주문을 내지 않습니다(가상 계좌)" in out
