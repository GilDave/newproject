"""ENA 봇 전수 점검(읽기 전용): 매매·설정·DB 를 바꾸지 않고, 각 로직이 '실제로 돌고 있는지'를 증거와 함께 한 번에 보여 준다.
확인 항목: 주문 능력(가상/실거래) · 프로세스·launchd · 4시간 봉 처리 지연 · 사이클 부속 로직(펀딩·그림자 계좌·ML·뉴스) · 위험 정지/킬스위치 ·
현재 포지션과 마지막 리밸런싱 · 설정 스위치(매매에 영향 vs 기록만) · 알림 · 대시보드 보조 수집기 · 옛 3분봉 엔진.
실행(ENA 폴더에서):  .venv/bin/python ena_audit.py [--config config.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")
H4 = 4 * 3_600_000
OK, WARN, FAIL, INFO = "OK", "주의", "문제", "참고"
ICON = {OK: "✅", WARN: "⚠️ ", FAIL: "❌", INFO: "ℹ️ "}


class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str, str]] = []

    def add(self, area: str, status: str, what: str, evidence: str = ""):
        self.rows.append((area, status, what, evidence))

    def render(self) -> str:
        out, cur = [], None
        for area, st, what, ev in self.rows:
            if area != cur:
                out.append(f"\n## {area}")
                cur = area
            out.append(f"{ICON[st]} [{st}] {what}" + (f"\n      근거: {ev}" if ev else ""))
        cnt = {k: sum(1 for r in self.rows if r[1] == k) for k in (FAIL, WARN, OK, INFO)}
        head = f"# ENA 전수 점검 — 문제 {cnt[FAIL]} · 주의 {cnt[WARN]} · 정상 {cnt[OK]} · 참고 {cnt[INFO]}"
        return head + "\n" + "\n".join(out)


def ago(ms: int | None, now_ms: int) -> str:
    if not ms:
        return "기록 없음"
    s = max(0, (now_ms - ms) // 1000)
    return f"{s}초 전" if s < 120 else f"{s // 60}분 전" if s < 7200 else f"{s // 3600}시간 전" if s < 172800 else f"{s // 86400}일 전"


def kst(ms: int | None) -> str:
    if not ms:
        return "—"
    return time.strftime("%m-%d %H:%M", time.gmtime(ms / 1000 + 9 * 3600)) + " KST"


def sh(cmd: list[str], timeout: int = 8) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:  # noqa: BLE001
        return ""


def load(db: Path):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    ev = {}
    for kind, ts, data in con.execute("select kind, ts_ms, data from events order by id"):
        ev.setdefault(kind, []).append((ts, data))
    kv = {k: v for k, v in con.execute("select key, value from kv")}
    con.close()
    return ev, kv


def J(s):
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return {}


def check_orders(R: Report, cfg, root: Path):
    area = "1. 주문 능력 (가장 중요)"
    def read(rel):
        p = root / rel
        return p.read_text(encoding="utf-8", errors="ignore") if p.exists() else ""
    main, tr, live = read("ena_bot/main.py"), read("ena_bot/trend_engine.py"), read("ena_bot/trend_live.py")
    i = main.find("def cmd_trend_run")
    body = main[i:main.find("\ndef ", i + 10)] if i >= 0 else ""
    wired = "make_trend_broker" in body and bool(live)
    if not body or not tr:
        R.add(area, WARN, "추세 봇 코드(main.py·trend_engine.py)를 읽지 못해 주문 능력을 판단할 수 없습니다", f"위치 확인: {root.resolve()}")
    elif wired:
        R.add(area, INFO, "추세 봇에는 거래소 주문 브로커(trend_live.py)가 연결돼 있습니다. config의 mode 가 paper 이면 가상 계좌만 쓰고, testnet/live 일 때만 거래소로 주문합니다.",
              f"지금 config mode={cfg.mode}, live_enabled={cfg.live_enabled} · 이 설정에서는 " + ("거래소로 주문을 내지 않습니다(가상 계좌)." if cfg.mode == "paper" else "거래소로 주문을 냅니다. 테스트넷인지 메인넷인지 반드시 확인하세요."))
        if cfg.mode == "live":
            R.add(area, WARN, "mode=live(메인넷 실거래)입니다. 의도한 것이 아니라면 즉시 확인하세요.", "")
    elif "create_market_order" in tr or "LiveBroker" in body:
        R.add(area, WARN, "추세 봇 코드에 실주문과 관련된 요소가 보입니다. 가상 계좌 전용이라고 단정할 수 없습니다.", "")
    else:
        R.add(area, INFO, "추세 봇(trend-run)에는 거래소에 주문을 내는 코드가 연결돼 있지 않습니다. 가상 계좌(PaperTrendBroker)만 씁니다.", f"config mode={cfg.mode}")
    R.add(area, INFO, "mode=paper 일 때 화면의 '봇 매매'·'기준 계좌 숏 평단'은 가상 계좌의 기록입니다. 대시보드 헤더의 PAPER 표시가 이 뜻입니다.", "")
    keys = [k for k in ("BYBIT_API_KEY", "BYBIT_API_SECRET", "BYBIT_TESTNET_API_KEY", "BYBIT_TESTNET_API_SECRET", "BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_API_SECRET")
            if os.environ.get(k) or _env_has(root / ".env", k)]
    R.add(area, INFO, f"거래소 API 키 항목: {', '.join(keys) if keys else '없음'} (존재 여부만 확인, 값은 보지 않음)", "")


def _env_has(path: Path, key: str) -> bool:
    try:
        return any(l.split("=", 1)[0].strip() == key and l.split("=", 1)[1].strip().strip("\"'") for l in path.read_text().splitlines() if "=" in l and not l.strip().startswith("#"))
    except OSError:
        return False


def check_processes(R: Report):
    ps = sh(["ps", "-axo", "pid,etime,command"])
    def find(pat):
        return [l.strip() for l in ps.splitlines() if pat in l and "ena_audit" not in l and "grep" not in l and "caffeinate" not in l]
    trend, dash, oll = find("ena_bot") , find("ollama serve"), None
    t = [l for l in find("trend-run")]
    d = [l for l in find("dashboard") if "ena_bot" in l]
    R.add("2. 프로세스", OK if t else FAIL, "추세 봇(trend-run) 실행 중" if t else "추세 봇(trend-run)이 실행되고 있지 않습니다 → 새 봉을 처리하지 않습니다", t[0][:110] if t else "ps 에서 trend-run 을 찾지 못함")
    if len(t) > 1:
        R.add("2. 프로세스", WARN, f"trend-run 이 {len(t)}개 동시에 돌고 있습니다(중복 실행은 같은 DB 에 두 번 기록할 수 있음)", " | ".join(x[:60] for x in t))
    R.add("2. 프로세스", OK if d else WARN, "대시보드 실행 중" if d else "대시보드 프로세스를 찾지 못했습니다", d[0][:110] if d else "")
    o = find("ollama serve")
    R.add("2. 프로세스", OK if o else INFO, "Ollama 실행 중" if o else "Ollama 가 실행되고 있지 않습니다(뉴스 점수·요약만 영향, 매매에는 영향 없음)", "")
    lc = sh(["launchctl", "list"])
    for label in ("com.ena.trend", "com.ena.dashboard", "com.ena.ollama", "com.ena.report", "com.ena.usdeforward"):
        line = next((l for l in lc.splitlines() if label in l.split()), None)
        if line:
            pid, status = line.split()[0], line.split()[1]
            ok = pid != "-" or label in ("com.ena.report", "com.ena.usdeforward")
            R.add("2. 프로세스", OK if ok and status in ("0", "-") or (pid != "-") else WARN, f"launchd {label}: pid={pid} 마지막 종료 코드={status}", "KeepAlive 작업은 pid 가 있어야 정상, 주기 작업(report·usdeforward)은 pid '-' 가 정상")
        else:
            R.add("2. 프로세스", INFO, f"launchd 에 {label} 없음(터미널에서 직접 실행했거나 설치하지 않음)", "")


def check_cycle(R: Report, ev, kv, now_ms, cfg):
    last = int(J(kv.get("trend_last_ts", "0")) or 0)
    cyc = ev.get("trend_cycle", [])
    area = "3. 4시간 봉 처리"
    expected = (now_ms // H4) * H4 - H4
    if not cyc:
        R.add(area, FAIL, "trend_cycle 기록이 하나도 없습니다(봇이 한 번도 봉을 처리하지 못함)", "")
        return None
    behind = int((expected - last) // H4) if last else None
    if last and expected - last >= H4 and now_ms - (expected + H4) > 15 * 60_000:
        R.add(area, FAIL, f"처리하지 못한 4시간 봉이 {behind}개입니다(마지막 처리 {kst(last)})", f"지금쯤 처리돼 있어야 할 봉 시작 {kst(expected)}")
    else:
        R.add(area, OK, f"최신 봉까지 처리됨(마지막 처리한 봉 {kst(last)}, 기록은 {ago(cyc[-1][0], now_ms)})", f"기대 최신 봉 {kst(expected)}")
    stale = [e for e in ev.get("stale_bar", []) if now_ms - e[0] < 3 * 86_400_000]
    R.add(area, OK if not stale else WARN, "최근 3일 지연 경고 없음" if not stale else f"최근 3일 지연(stale_bar) 경고 {len(stale)}건", "")
    errs = [e for e in ev.get("error", []) if now_ms - e[0] < 86_400_000]
    unresolved = [e for e in errs if e[0] > cyc[-1][0]]
    R.add(area, OK if not unresolved else FAIL, f"최근 24시간 오류 {len(errs)}건 중 복구 안 된 것 {len(unresolved)}건" if errs else "최근 24시간 오류 없음", "; ".join(J(e[1]).get("error", "")[:80] for e in unresolved[-2:]) if unresolved else "")
    c = J(cyc[-1][1])
    return c


def check_parts(R: Report, ev, kv, now_ms, cfg, c):
    area = "4. 사이클 부속 로직 (같은 봉에서 함께 기록돼야 하는 것)"
    ts = (c or {}).get("ts")
    def has(kind):
        return any(J(d).get("ts") == ts for _, d in ev.get(kind, [])[-6:])
    rows = [("펀딩비 반영", "funding", True, "")]
    if cfg.trend.btc_shadow:
        rows.append(("BTC 필터 그림자 계좌", "trend_shadow", True, ""))
    ml_on = (cfg.trend.ml_shadow.get("enabled", True) if isinstance(cfg.trend.ml_shadow, dict) else bool(cfg.trend.ml_shadow))
    has_model = bool(kv.get("learn2_model"))
    if ml_on and not has_model:
        R.add(area, WARN, "ML 그림자 계좌 설정은 켜져 있지만 학습 모델(learn2_model)이 없습니다 → ML 계좌는 만들어지지 않습니다", "learn-train 으로 모델을 만들어야 함")
    if ml_on and has_model:
        rows.append(("ML 게이트 그림자 계좌", "ml_shadow", True, ""))
        rows.append(("ML 예측 기록(전진검증)", "ml2_pred", False, "예측이 없는 봉에서는 건너뛸 수 있음"))
    for name, kind, must, note in rows:
        if kind == "funding":
            f = ev.get("funding", [])
            fresh = f and now_ms - f[-1][0] < 8 * 3_600_000
            R.add(area, OK if fresh else WARN, f"{name}: 마지막 기록 {ago(f[-1][0], now_ms) if f else '없음'}" + (f" ({J(f[-1][1]).get('mode')})" if f else ""), "")
            continue
        ok = has(kind)
        R.add(area, OK if ok else (WARN if must else INFO), f"{name}: " + ("이번 봉에 기록됨" if ok else f"이번 봉({kst(ts)})에 기록이 없습니다"), note)
    n = cfg.news
    if n.enabled:
        ns = ev.get("news_score", [])
        R.add(area, OK if ns and now_ms - ns[-1][0] < 6 * 3_600_000 else WARN, f"뉴스 점수: 마지막 {ago(ns[-1][0], now_ms) if ns else '기록 없음'} (apply={'켜짐: 노출을 줄이는 데 사용' if n.apply else '꺼짐: 기록만, 매매에 영향 없음'})", "Ollama 가 꺼져 있으면 기록이 끊깁니다")
    else:
        R.add(area, INFO, "뉴스 점수 로직이 꺼져 있습니다(news.enabled=false)", "")
    ln = J(kv.get("learn_state", "{}"))
    R.add(area, OK if ln else WARN, f"온라인 학습(learner): {'상태 저장됨' if ln else '상태 없음'}", "")


def check_risk(R: Report, ev, kv, now_ms, cfg, data: Path, c):
    area = "5. 위험 정지·킬스위치 (여기에 걸리면 목표 노출이 0 이 됩니다)"
    own = J(kv.get("trend_risk_state", "{}"))
    legacy = J(kv.get("risk_state", "{}"))
    if kv.get("trend_risk_state"):
        rs, src = own, "trend_risk_state(추세 봇 전용)"
        if legacy.get("halted"):
            R.add(area, INFO, f"옛 키 risk_state 는 정지 상태입니다({legacy.get('halt_reason')}). 3분봉 엔진의 기록이며 추세 봇은 이 키를 쓰지 않아 영향이 없습니다.", "")
    else:
        rs, src = legacy, "risk_state(옛 공용 키 — 3분봉 엔진과 같이 씀)"
        if legacy.get("halted"):
            R.add(area, WARN, "추세 봇 전용 위험 키(trend_risk_state)가 없어 옛 공용 키를 봅니다. wire_trend_risk_key.py 를 적용하면 3분봉 엔진의 정지가 추세 봇에 번지지 않습니다.", "")
    last_why = (c or {}).get("why") or []
    ran_halted = any(str(w).startswith("halted") for w in last_why)
    if rs.get("halted"):
        R.add(area, FAIL, f"전면 정지(halted) 상태입니다 → 새 포지션을 내지 않습니다: {rs.get('halt_reason')}", f"출처 {src} · 해제는 `python -m ena_bot resume` 로만 가능")
    else:
        R.add(area, OK, "전면 정지 아님" + (f" (낙폭 정지 한도 {cfg.risk.max_drawdown_pct}%)"), f"출처 {src} · peak={rs.get('peak_equity')}")
    if rs.get("halted") != ran_halted and c:
        R.add(area, WARN, "정지 상태와 마지막 사이클 기록이 일치하지 않습니다(기록은 '정지' 사유 " + ("있음" if ran_halted else "없음") + ")", "다른 프로세스가 같은 키에 쓰고 있을 수 있습니다")
    stop = data / "STOP"
    R.add(area, FAIL if stop.exists() else OK, "킬 스위치 파일(data/STOP)이 있습니다 → 목표 노출 0" if stop.exists() else "킬 스위치 파일 없음", "")
    if kv.get("resume_request"):
        R.add(area, WARN, "정지 해제 요청이 대기 중입니다(봇이 다음 사이클에 적용)", kv.get("resume_request", ""))
    if c:
        R.add(area, OK if not last_why else WARN, "마지막 사이클에서 노출을 줄이는 사유 없음" if not last_why else "마지막 사이클의 감축 사유: " + ", ".join(map(str, last_why)), f"raw_target={c.get('raw_target')} · mult={c.get('mult')} · target_exposure={c.get('target_exposure')}")


def check_position(R: Report, ev, now_ms, cfg, c):
    area = "6. 포지션과 매매 이력 (가상 계좌)"
    cyc = [(t, J(d)) for t, d in ev.get("trend_cycle", [])]
    if not c:
        return
    R.add(area, INFO, f"현재 가상 포지션: 수량 {c.get('qty'):+.0f} · 목표 노출 {c.get('target_exposure'):+.2f} · 자본 {c.get('equity', 0):.2f} USDT", f"마지막 봉 {kst(c.get('ts'))} 종가 {c.get('price')}")
    reb = [(t, d) for t, d in cyc if abs(float(d.get("delta") or 0)) > 0]
    week = [x for x in reb if now_ms - x[0] < 7 * 86_400_000]
    R.add(area, OK if reb else WARN, f"마지막 리밸런싱(수량 변경): {ago(reb[-1][0], now_ms) if reb else '없음'} · 최근 7일 {len(week)}회", "목표-현재 차이가 rebalance_threshold 를 넘을 때만 수량을 바꿉니다")
    flat_bars = sum(1 for _, d in cyc[-18:] if not d.get("qty"))
    R.add(area, INFO, f"최근 18개 봉(3일) 중 포지션이 없던 봉 {flat_bars}개", "추세 신호 부호 평균이 0 이거나 변동성 데이터 부족이면 포지션이 없습니다")
    legacy = [e for e in ev.get("trade_closed", [])]
    R.add(area, INFO, f"옛 3분봉 엔진 기록: 거래 종료 {len(legacy)}건, 마지막 {ago(legacy[-1][0], now_ms) if legacy else '없음'}" , "이 엔진(ena_bot run)은 trend-run 과 별개이며 지금 돌고 있지 않으면 새 거래가 없는 것이 정상입니다")


def check_switches(R: Report, cfg):
    area = "7. 설정 스위치 (매매에 영향 vs 기록만)"
    t = cfg.trend
    R.add(area, INFO, f"calendar_gate={t.calendar_gate} — {'켜짐: 지표 발표 전후 노출을 줄임' if t.calendar_gate else '꺼짐(18코인 시험에서 효과 없어 기본 꺼짐)'}", "")
    R.add(area, INFO, f"news.apply={cfg.news.apply} — {'켜짐: 뉴스 점수로 노출 감축' if cfg.news.apply else '꺼짐: 기록만'}", "")
    R.add(area, INFO, f"btc_shadow={t.btc_shadow} · ml_shadow={t.ml_shadow} — 그림자 계좌는 비교용 가상 계좌이며 기준 계좌의 매매에 영향이 없습니다", "")
    R.add(area, INFO, f"rebalance_threshold={t.rebalance_threshold} · target_annual_vol={t.target_annual_vol} · max_exposure={t.max_exposure}", "threshold 0 이면 목표가 조금만 바뀌어도 매 봉 수량을 조정합니다")


def check_misc(R: Report, root: Path, data: Path, now_ms: int):
    area = "8. 알림·보조 수집기·로그"
    tg = bool(os.environ.get("TELEGRAM_BOT_TOKEN") or _env_has(root / ".env", "TELEGRAM_BOT_TOKEN"))
    R.add(area, OK if tg else WARN, "텔레그램 알림 설정됨(존재 여부만 확인)" if tg else "텔레그램 알림이 설정되지 않았습니다 → 정지·오류가 나도 알림이 오지 않습니다", "")
    log = data / "trend-run.log"
    if log.exists():
        age = now_ms // 1000 - int(log.stat().st_mtime)
        tail = log.read_text(encoding="utf-8", errors="ignore").splitlines()[-2000:]
        cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ms / 1000 - 86400 + 9 * 3600))      # 로그 시각은 한국 시간(로컬)
        recent = [l for l in tail if l[:19] >= cutoff and l[:4].isdigit()]
        bad = [l for l in recent if "Traceback" in l or " ERROR " in l or "WARNING" in l or "failed" in l.lower()]
        old_bad = [l for l in tail if l[:4].isdigit() and l[:19] < cutoff and (" ERROR " in l or "WARNING" in l)]
        R.add(area, OK if not bad else WARN, f"trend-run.log: 마지막 기록 {age // 60}분 전 · 최근 24시간 경고·오류 줄 {len(bad)}개 (그 이전 {len(old_bad)}개는 과거 기록)", (bad[-1][:150] if bad else ""))
    else:
        R.add(area, INFO, "data/trend-run.log 없음(launchd 가 아니라 터미널에서 실행했을 수 있음)", "")
    for name, label, ttl in (("econ_calendar.json", "경제지표 일정 수집", 7200), ("us_market.json", "미국 주식 시세 수집", 900), ("econ_reactions.jsonl", "지표 발표 반응 기록", None)):
        p = data / name
        if not p.exists():
            R.add(area, INFO, f"{label}: 파일 없음(해당 기능을 적용하지 않았거나 아직 한 번도 수집되지 않음)", name)
            continue
        age = now_ms // 1000 - int(p.stat().st_mtime)
        if ttl is None:
            R.add(area, INFO, f"{label}: {sum(1 for _ in p.open())}건, 마지막 갱신 {age // 3600}시간 전", name)
        else:
            R.add(area, OK if age < ttl else WARN, f"{label}: 마지막 갱신 {age // 60}분 전", f"대시보드가 켜져 있을 때만 갱신됩니다 · {name}")
    for cand in sorted((data / "forward").glob("usde_*")) if (data / "forward").exists() else []:
        age = now_ms // 1000 - int(cand.stat().st_mtime)
        R.add(area, OK if age < 2 * 86400 else WARN, f"USDe 전진검증 기록({cand.name}): 마지막 갱신 {age // 3600}시간 전", "매일 09:23 launchd 로 쌓입니다")
        break
    else:
        R.add(area, INFO, "USDe 전진검증 기록 파일을 찾지 못함", "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.json")
    a = ap.parse_args(argv)
    from ena_bot.config import load_config
    root = Path(".")
    cfg = load_config(a.config if Path(a.config).exists() else None)
    data = cfg.data_path
    now_ms = int(time.time() * 1000)
    R = Report()
    R.add("0. 점검 대상", INFO, f"설정 파일: {a.config if Path(a.config).exists() else '없음(내장 기본값 사용)'} · 데이터 폴더: {data} · 지금 {kst(now_ms)}", "")
    check_orders(R, cfg, root)
    check_processes(R)
    db = data / "bot.db"
    if not db.exists():
        R.add("3. 4시간 봉 처리", FAIL, f"{db} 가 없습니다", "")
    else:
        try:
            ev, kv = load(db)
        except Exception as exc:  # noqa: BLE001
            R.add("3. 4시간 봉 처리", FAIL, f"DB 를 읽지 못했습니다: {str(exc)[:100]}", "")
        else:
            c = check_cycle(R, ev, kv, now_ms, cfg)
            check_parts(R, ev, kv, now_ms, cfg, c)
            check_risk(R, ev, kv, now_ms, cfg, data, c)
            check_position(R, ev, now_ms, cfg, c)
    check_switches(R, cfg)
    check_misc(R, root, data, now_ms)
    print(R.render())
    return 1 if any(r[1] == FAIL for r in R.rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
