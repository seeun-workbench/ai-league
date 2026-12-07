"""AI 투자 리그: Claude 여러 명이 가상 1천만 원으로 한국 주식을 모의 매매한다.

하루 한 번(평일 장 마감 후) 실행한다.
  1) 어제 낸 주문을 오늘 시가로 체결
  2) 오늘 종가로 평가
  3) 각 선수가 오늘 종가까지의 정보로 내일 주문(목표 비중)을 냄
  4) 상태 저장, 페이지(docs/index.html) 생성, 슬랙 알림(선택)

실제 돈은 들어가지 않는다. 결과는 구경거리일 뿐 투자 조언이 아니다.

사용법
  python league.py              # 실제 실행 (ANTHROPIC_API_KEY 필요)
  python league.py --force      # 휴장일 판단, 중복 실행 방지를 건너뜀
  python league.py --dry-run    # 가짜 시세와 가짜 판단으로 30일 시뮬레이션 (API 호출 없음)
  python league.py --reset      # 리그를 처음부터 다시 시작
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state" / "state.json"
PAGE_PATH = ROOT / "docs" / "index.html"
KST = ZoneInfo("Asia/Seoul")

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
MODEL = os.environ.get("LEAGUE_MODEL", "claude-fable-5-2")                    # 매매 판단
RESEARCH_MODEL = os.environ.get("LEAGUE_RESEARCH_MODEL", "claude-sonnet-5-5")  # 웹 조사(검색 결과가 길어서 입력 토큰이 큼)
MARKET_CLOSE_READY = (15, 50)  # 이 시각(KST) 이후에만 그날 시세를 종가로 인정
FALLBACK_MODEL = "claude-sonnet-5-5"   # 예산이 빠듯하면 이 모델로 내려감
MONTHLY_BUDGET = float(os.environ.get("LEAGUE_MONTHLY_BUDGET", "100"))  # 달러
SEARCH_MAX = int(os.environ.get("LEAGUE_SEARCH_MAX", "6"))             # 선수당 하루 웹 검색 수
# 크레딧 구간. 프로모션 크레딧마다 만료일이 달라서, 구간별로 예산과 강도를 정한다.
# end는 그 크레딧으로 마지막 실행할 날(KST). 구간이 없는 날은 Claude를 부르지 않고 보유만 유지.
CREDIT_WINDOWS = [
    # 10/18(UTC) 만료 크레딧 93.5달러: 남은 거래일이 10/16 하루뿐이라 최대 강도로
    {"id": "promo-1018", "start": "2026-10-16", "end": "2026-10-17", "budget": 90.0,
     "research_model": "claude-fable-5-1", "search_max": 10},
    # 11/18(UTC) 만료 크레딧 100달러: 약 22거래일에 나눠 쓰기
    # 11/4~11/9 실행이 밀려서 건너뛰는 바람에 남은 크레딧이 많아, 11/10부터 모델 대결 선수를 추가하고 강도를 올림.
    # 실제 남은 크레딧(약 50달러)에 맞춰 예산을 85달러로(11/9까지 쓴 35달러 + 50달러).
    {"id": "promo-1118", "start": "2026-10-18", "end": "2026-11-17", "budget": 85.0,
     "research_model": "claude-opus-5-5", "search_max": 8},
    # 12/18 09:00(KST) 만료 Max 월 크레딧: 12/4 잔액 17.68달러. 여유를 두고 16달러를 12/17까지 나눠 쓴다.
    # 이 구간에서는 모델 대결 선수도 조사를 쉬고 판단만 자기 모델로 한다(안 그러면 사나흘 만에 바닥남).
    # 12/5 새벽 중복 실행(7.88달러)이 이 구간 사용액에 잡히지 않아, 12/8 실제 잔액 4.47달러에 맞춰 예산을 9.5달러로
    # (12/7까지 이 구간에 기록된 5.33달러 + 앞으로 쓸 4.17달러). 하루 몫이 0.8달러보다 작아 조사는 쉬고 판단만 한다.
    {"id": "max-1218-tail", "start": "2026-12-04", "end": "2026-12-17", "budget": 9.5,
     "research_model": "claude-sonnet-5-5", "search_max": 4, "battle_research": False},
]

# Max 플랜 월 API 크레딧은 결제 주기마다 들어오고 주기 끝에 사라진다(이월 없음).
# 이 계정은 18일 오전 9시(KST)에 만료되므로, 기본 모드 예산 기간을 18일~다음 달 17일로 잡는다.
CYCLE_START_DAY = int(os.environ.get("LEAGUE_CYCLE_START_DAY", "18"))


def window_for(d):
    for w in CREDIT_WINDOWS:
        if w["start"] <= d.isoformat() <= w["end"]:
            return w
    # 정해둔 크레딧 구간 밖: 월 100달러 기본 모드. 기간은 크레딧 주기에 맞춰 CYCLE_START_DAY일~다음 달 그 전날.
    # 크레딧이 없으면 호출이 실패하고 보유만 유지한다.
    if d.day >= CYCLE_START_DAY:
        first = d.replace(day=CYCLE_START_DAY)
    else:
        first = (d.replace(day=1) - timedelta(days=1)).replace(day=CYCLE_START_DAY)
    last = (first + timedelta(days=32)).replace(day=CYCLE_START_DAY) - timedelta(days=1)
    return {"id": "cycle-" + first.isoformat(), "start": first.isoformat(), "end": last.isoformat(),
            "budget": MONTHLY_BUDGET, "research_model": RESEARCH_MODEL, "search_max": SEARCH_MAX}


def month_setting(d, key, default):
    w = window_for(d)
    return w.get(key, default) if w else default


TRADING_DAYS_PER_MONTH = 21
# 100만 토큰당 달러 (입력, 출력). 바뀌면 여기만 고치면 됨
PRICES = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
SEARCH_PRICE = 0.01
START_CASH = 10_000_000
BUY_FEE = 0.00015            # 한국 매수 수수료 0.015%
SELL_FEE = 0.00015 + 0.002   # 한국 매도 수수료 0.015% + 거래세 약 0.2% (단순화)
US_FEE = 0.001               # 미국 매수, 매도 각각 약 0.1% (수수료와 환전 비용, 세금 없음으로 단순화)
MAX_WEIGHT = 40.0            # 한 종목 최대 비중(%)
JOURNAL_KEEP = None          # 선수별 일지 보관 개수 (None이면 전부 보관)

UNIVERSE_KR = {
    "005930.KS": "삼성전자",
    "000660.KS": "SK하이닉스",
    "373220.KS": "LG에너지솔루션",
    "207940.KS": "삼성바이오로직스",
    "005380.KS": "현대차",
    "000270.KS": "기아",
    "068270.KS": "셀트리온",
    "035420.KS": "NAVER",
    "035720.KS": "카카오",
    "105560.KS": "KB금융",
    "055550.KS": "신한지주",
    "005490.KS": "POSCO홀딩스",
    "051910.KS": "LG화학",
    "006400.KS": "삼성SDI",
    "012330.KS": "현대모비스",
    "028260.KS": "삼성물산",
    "066570.KS": "LG전자",
    "017670.KS": "SK텔레콤",
    "032830.KS": "삼성생명",
    "329180.KS": "HD현대중공업",
}
UNIVERSE_US = {
    "AAPL": "애플", "MSFT": "마이크로소프트", "NVDA": "엔비디아", "GOOGL": "알파벳",
    "AMZN": "아마존", "META": "메타", "TSLA": "테슬라", "AVGO": "브로드컴",
    "AMD": "AMD", "TSM": "TSMC", "LLY": "일라이릴리", "JPM": "JP모건",
    "XOM": "엑슨모빌", "COST": "코스트코", "NFLX": "넷플릭스",
}
UNIVERSE = {**UNIVERSE_KR, **UNIVERSE_US}
BENCH = "069500.KS"  # KODEX 200
BENCH_NAME = "KOSPI200 지수"
BENCH_US = "SPY"     # S&P500 ETF, 원화로 환산해 비교
BENCH_US_NAME = "S&P500 지수"
FX = "KRW=X"         # 원달러 환율


def is_us(t):
    return t in UNIVERSE_US or t == BENCH_US

PLAYERS = {
    "value": {
        "name": "가치투자자 김버핏",
        "short": "김버핏",
        "kind": "llm",
        "color": "#2F6B4F",
        "persona": (
            "당신은 장기 가치투자자다. 많이 빠졌지만 사업이 튼튼한 대형주를 싸게 사서 오래 들고 간다. "
            "매매는 드물게 한다. 특별한 이유가 없으면 지금 포트폴리오를 그대로 유지한다. "
            "단기 등락에 흔들리지 않고, 3~6종목에 나눠 담는다."
        ),
        "research": "보유 종목과 관심 종목의 최근 실적, PER, PBR, 배당, 재무 건전성 관련 소식",
    },
    "momentum": {
        "name": "추세 추종자 박모멘텀",
        "short": "박모멘텀",
        "kind": "llm",
        "color": "#C6613F",
        "persona": (
            "당신은 추세 추종 트레이더다. 최근 20일과 60일 수익률이 강한 종목을 타고, "
            "산 가격보다 8% 넘게 빠진 종목은 미련 없이 자른다. 2~5종목에 집중한다."
        ),
        "research": "오늘 거래대금과 외국인, 기관 수급이 몰린 종목, 신고가 종목, 주도 업종",
    },
    "news": {
        "name": "뉴스 헌터 이속보",
        "short": "이속보",
        "kind": "llm",
        "color": "#2D5FA8",
        "persona": (
            "당신은 뉴스에 반응하는 단기 트레이더다. 오늘 나온 실적, 정책, 업황 뉴스를 보고 "
            "수혜가 예상되는 종목을 사고 악재가 나온 종목은 판다. 뉴스가 별로 없으면 관망한다."
        ),
        "research": "오늘 한국 증시 마감 시황, 지난밤 미국 증시와 빅테크 뉴스, 종목별 실적 발표, 정책, 수주, 업황 뉴스",
        "research_model": "claude-opus-5-5",  # 뉴스가 핵심이라 이 선수만 조사를 Opus로(2026-10-21 비교 결과)
    },
    "contrarian": {
        "name": "역발상 최반대",
        "short": "최반대",
        "kind": "llm",
        "color": "#7A4FA8",
        "persona": (
            "당신은 역발상 투자자다. 시장이 공포에 빠져 과하게 빠진 종목을 사고, 모두가 열광하는 종목은 판다. "
            "최근 5일과 20일 낙폭이 큰 종목을 눈여겨보되, 망할 회사는 피한다. 3~5종목."
        ),
        "research": "최근 급락한 종목의 하락 이유와 과매도 여부, 시장 심리와 공포 지표",
    },
    "semi": {
        "name": "반도체 덕후 정반도",
        "short": "정반도",
        "kind": "llm",
        "color": "#B8860B",
        "persona": (
            "당신은 반도체와 IT 하드웨어만 깊게 파는 전문 투자자다. 삼성전자, SK하이닉스, 엔비디아, AMD, TSMC, 브로드컴을 중심으로 "
            "반도체 관련주만 다룬다. 업황이 나쁘다고 판단하면 현금 비중을 크게 늘린다."
        ),
        "research": "메모리 반도체 가격, HBM, AI 서버 수요, 엔비디아, AMD, TSMC, 브로드컴 실적과 주가, 삼성전자, SK하이닉스 소식",
    },
    "bio": {
        "name": "바이오 전문가 한바이오",
        "short": "한바이오",
        "kind": "llm",
        "color": "#1F8A8A",
        "persona": (
            "당신은 바이오 전문 투자자다. 삼성바이오로직스, 셀트리온, 일라이릴리를 주로 다루고, 바이오에 확신이 없을 땐 "
            "다른 대형주나 현금으로 피신한다. 임상, 수주, 규제 뉴스에 민감하다."
        ),
        "research": "삼성바이오로직스, 셀트리온의 수주, 임상, 바이오시밀러, 일라이릴리 비만약과 실적, 미국 관세와 규제 소식, 글로벌 바이오 업황",
    },
    "defensive": {
        "name": "배당 지킴이 오배당",
        "short": "오배당",
        "kind": "llm",
        "color": "#6B675C",
        "persona": (
            "당신은 잃지 않는 게 최우선인 방어형 투자자다. 금융, 통신, 보험, 필수소비재, 에너지처럼 배당이 높고 덜 흔들리는 종목을 "
            "선호하고, 시장이 불안하면 현금을 늘린다. 매매는 적게 한다."
        ),
        "research": "금리, 환율, 배당 정책, 밸류업 프로그램, 한국 은행과 보험, 통신사, JP모건, 엑슨모빌, 코스트코 관련 소식",
    },
    "flow": {
        "name": "수급 추종자 강수급",
        "short": "강수급",
        "kind": "llm",
        "color": "#A0522D",
        "persona": (
            "당신은 외국인과 기관 수급을 따라가는 투자자다. 큰손이 며칠째 사는 종목을 따라 사고, "
            "큰손이 팔기 시작하면 먼저 뺀다. 2~5종목."
        ),
        "research": "한국 외국인, 기관 순매수와 순매도 상위 종목, 미국 대형 기술주 자금 흐름과 ETF 유출입",
    },
    "macro": {
        "name": "거시경제 박사 윤매크로",
        "short": "윤매크로",
        "kind": "llm",
        "color": "#4A5A86",
        "persona": (
            "당신은 금리, 환율, 미국 증시, 유가 같은 거시 변수로 업종을 고르는 투자자다. "
            "환율이 오르면 수출주, 금리가 오르면 금융주처럼 큰 흐름에 맞춰 비중을 조절한다. 3~6종목."
        ),
        "research": "미국 증시 마감과 업종별 흐름, 미국 국채 금리, 원달러 환율, 유가, 한국은행과 연준 관련 최신 소식",
    },
    "chart": {
        "name": "차트 장인 서캔들",
        "short": "서캔들",
        "kind": "llm",
        "color": "#9C3D6B",
        "persona": (
            "당신은 차트만 믿는 기술적 분석가다. 이동평균, 신고가 돌파, 과매수와 과매도, 거래량 급증을 보고 "
            "짧게 사고판다. 손절은 -5%. 2~4종목."
        ),
        "research": "대형주들의 기술적 신호(골든크로스, 신고가 돌파, RSI 과매수와 과매도, 거래량 급증) 관련 오늘 시황 기사",
    },
    # 모델 대결: 성격은 똑같이 두고 모델만 다르게. 조사와 판단 모두 자기 모델로 한다(예산 조정으로 모델을 바꾸지 않음).
    **{pid: {
        "name": f"{label} (모델 대결)",
        "short": label,
        "kind": "llm",
        "model": model,
        "color": color,
        "persona": (
            "당신은 정해진 스타일이 없는 자유 투자자다. 가치, 추세, 뉴스, 수급, 거시 중 무엇이든 "
            "지금 가장 이길 수 있다고 판단하는 방법을 스스로 고른다. 다른 참가자들은 같은 조건의 다른 AI 모델이다. 1~8종목."
        ),
        "research": "오늘 한국과 미국 증시 전반, 내일 수익률에 가장 중요한 뉴스와 수급, 거래 가능 종목 중 기회와 위험",
    } for pid, label, model, color in [
        ("m_fable", "Fable 5.2", "claude-fable-5-2", "#D97757"),
        ("m_opus", "Opus 5.5", "claude-opus-5-5", "#3B6FB6"),
        ("m_sonnet", "Sonnet 5.5", "claude-sonnet-5-5", "#4E9A6A"),
        ("m_haiku", "Haiku 5.5", "claude-haiku-5-5", "#B58AD6"),
    ]},
    "monkey": {
        "name": "원숭이 랜덤",
        "short": "원숭이",
        "kind": "random",
        "color": "#8C897F",
        "persona": "매주 월요일마다 아무 종목이나 3개 골라 똑같이 나눠 산다.",
    },
}

# ---------------------------------------------------------------------------
# 시세
# ---------------------------------------------------------------------------

def fetch_prices() -> dict[str, pd.DataFrame]:
    import yfinance as yf

    tickers = list(UNIVERSE) + [BENCH, BENCH_US, FX]
    raw = yf.download(tickers, period="6mo", interval="1d", group_by="ticker",
                      auto_adjust=False, progress=False, threads=True)
    out = {}

    def take(t, frame):
        try:
            df = frame[["Open", "Close"]].dropna()
        except KeyError:
            return
        df.index = pd.to_datetime(df.index).date
        if len(df):
            out[t] = df

    for t in tickers:
        try:
            take(t, raw[t])
        except KeyError:
            continue
    # 한꺼번에 받다가 yfinance 내부 캐시가 겹쳐 쓰여(database is locked) 일부 종목이 빠지는 날이 있다.
    # 빠진 종목만 하나씩 다시 받는다.
    import time
    for attempt in range(2):
        missing = [t for t in tickers if t not in out]
        if not missing:
            break
        print("시세 다시 받기:", ", ".join(missing))
        time.sleep(3)
        for t in missing:
            try:
                one = yf.download(t, period="6mo", interval="1d", auto_adjust=False, progress=False,
                                  threads=False, multi_level_index=False)
                take(t, one)
            except Exception as e:
                print(f"{t} 다시 받기 실패: {e}")
    return out


def fake_prices(n_days: int, end: date, seed: int = 7) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end=end, periods=n_days).date
    out = {}
    for i, t in enumerate(list(UNIVERSE) + [BENCH, BENCH_US, FX]):
        drift = rng.normal(0.0004, 0.0008)
        vol = 0.004 if t == FX else 0.012 if t in (BENCH, BENCH_US) else rng.uniform(0.015, 0.03)
        base = 1400 if t == FX else (100 + i * 20) if is_us(t) else 50_000 * (1 + i * 0.3)
        close = base * np.exp(np.cumsum(rng.normal(0 if t == FX else drift, vol, n_days)))
        open_ = close * np.exp(rng.normal(0, vol / 3, n_days))
        nd = 2 if (is_us(t) or t == FX) else -1
        out[t] = pd.DataFrame({"Open": open_.round(nd), "Close": close.round(nd)}, index=days)
    return out


def fx_at(data, d):
    """d 이전(포함) 마지막 원달러 환율."""
    df = data.get(FX)
    if df is not None:
        s = df.loc[:d, "Close"].dropna()
        if len(s):
            return float(s.iloc[-1])
    return 1400.0


def us_exec_date(data, since, d):
    """since(주문 낸 날, KST) 이후 처음 열린 미국장 날짜. 아직 없으면 None.
    한국 시간 오후에 낸 주문은 그날 밤(미국 날짜로 같은 날) 미국장 시가에 체결된다."""
    df = data.get(BENCH_US)
    if df is None or since is None:
        return None
    for x in df.index:
        if since <= x < d:
            return x
    return None


def krw(data, t, price, d):
    return price * fx_at(data, d) if (price and is_us(t)) else price


def px(data, t, d, col):
    df = data.get(t)
    if df is None or d not in df.index:
        return None
    v = float(df.loc[d, col])
    return v if v > 0 and not math.isnan(v) else None


def market_table(data, d) -> tuple[str, dict]:
    rows, stats = [], {}
    for t, name in UNIVERSE.items():
        df = data.get(t)
        if df is None:
            continue
        c = df.loc[:d, "Close"]
        if len(c) < 2:
            continue
        last = float(c.iloc[-1])

        def ret(n):
            return (last / float(c.iloc[-n - 1]) - 1) * 100 if len(c) > n else float("nan")

        vol20 = float(c.pct_change().iloc[-20:].std() * math.sqrt(252) * 100)
        hi60 = float(c.iloc[-60:].max())
        s = {"close": last, "r1": ret(1), "r5": ret(5), "r20": ret(20), "r60": ret(60),
             "vol": vol20, "from_hi": (last / hi60 - 1) * 100}
        s["close_krw"] = krw(data, t, last, d)
        s["us"] = is_us(t)
        stats[t] = s
        unit = f"${last:,.2f}" if is_us(t) else f"{last:,.0f}원"
        rows.append(f"{t} {name} | 종가 {unit} | 1일 {s['r1']:+.1f}% | 5일 {s['r5']:+.1f}% | "
                    f"20일 {s['r20']:+.1f}% | 60일 {s['r60']:+.1f}% | 변동성 {vol20:.0f}% | "
                    f"60일 고점 대비 {s['from_hi']:+.1f}%")
    head = (f"[한국 종목은 한국 종가 기준, 미국 종목은 지난밤 미국 종가 기준(달러). 원달러 환율 {fx_at(data, d):,.1f}원]\n")
    return head + "\n".join(rows), stats


# ---------------------------------------------------------------------------
# 상태와 체결
# ---------------------------------------------------------------------------

def new_state(d: date) -> dict:
    st = {"start_date": d.isoformat(), "last_date": None, "players": {},
          "bench": {"shares": 0, "cash": START_CASH, "history": []},
          "bench_us": {"shares": 0, "cash": START_CASH, "history": []},
          "usage": {"input_tokens": 0, "output_tokens": 0, "web_searches": 0,
                    "cost_usd": 0.0, "by_month": {}}}
    return ensure_players(st)


def ensure_players(st: dict) -> dict:
    """PLAYERS에 새 선수를 추가하면 다음 실행부터 1천만 원으로 합류한다."""
    for pid in PLAYERS:
        st["players"].setdefault(pid, {"cash": START_CASH, "positions": {}, "cost": {},
                                       "pending": None, "history": [], "journal": [], "trades": []})
    st.setdefault("bench_us", {"shares": 0, "cash": START_CASH, "history": []})
    u = st.setdefault("usage", {})
    for k, v in {"input_tokens": 0, "output_tokens": 0, "web_searches": 0,
                 "cost_usd": 0.0, "by_month": {}}.items():
        u.setdefault(k, v)
    return st


def load_state(d: date) -> dict:
    if STATE_PATH.exists():
        return ensure_players(json.loads(STATE_PATH.read_text()))
    return new_state(d)


def save_state(st: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def equity_at(p, data, d, col="Close"):
    total = p["cash"]
    for t, sh in p["positions"].items():
        total += sh * (last_krw(data, t, d) or 0)
    return total


def last_krw(data, t, d):
    """d 이전(포함) 마지막 종가를 원화로."""
    return krw(data, t, _last_close(data, t, d), d)


def _last_close(data, t, d):
    df = data.get(t)
    if df is None:
        return None
    s = df.loc[:d, "Close"]
    return float(s.iloc[-1]) if len(s) else None


def rebalance(p, targets: dict[str, float], data, d, us_date=None):
    """목표 비중(%)대로 맞춘다. 한국 종목은 오늘 한국장 시가, 미국 종목은 주문 뒤 처음 열린 미국장 시가(원화 환산).
    체결 가격이 없는 종목(미국 휴장 등)은 이번에는 건드리지 않는다. 매도 먼저, 그다음 매수.
    비중을 주식 수로 바꿀 때는 가장 가까운 정수로 반올림한다(한 종목 최대 비중은 넘지 않게).
    예전에는 소수점을 버려서, 한 주가 비싼 종목(일라이릴리 한 주가 자산의 약 19%)은 목표를 경계 바로 밑으로 적으면
    한 주씩 깎였다(11/26 한바이오: 릴리 36.4%가 한 주로, 코스트코 14.2%가 0주로).
    돌려주는 값: 이번에 체결된 거래 목록과, 비중을 적었지만 0주가 된 종목 목록(다음 판단 때 보여 준다)."""
    fills, zero = [], []
    prices, native, when = {}, {}, {}
    for t in set(targets) | set(p["positions"]):
        if is_us(t):
            o = px(data, t, us_date, "Open") if us_date else None
            native[t], prices[t], when[t] = o, krw(data, t, o, us_date) if o else None, us_date
        else:
            o = px(data, t, d, "Open")
            native[t], prices[t], when[t] = o, o, d
    eq = p["cash"] + sum(sh * (prices.get(t) or last_krw(data, t, d) or 0) for t, sh in p["positions"].items())
    buy_fee = lambda t: US_FEE if is_us(t) else BUY_FEE
    sell_fee = lambda t: US_FEE if is_us(t) else SELL_FEE
    want = {}
    for t, w in targets.items():
        if prices.get(t):
            per = prices[t] * (1 + buy_fee(t))
            n = int(eq * w / 100 / per + 0.5)
            if n * per > eq * MAX_WEIGHT / 100:
                n = int(eq * MAX_WEIGHT / 100 // per)
            want[t] = n
            if n == 0 and w > 0:
                zero.append(t)
    # 매도
    for t, sh in list(p["positions"].items()):
        price = prices.get(t)
        if not price:
            continue
        diff = sh - want.get(t, 0)
        if diff > 0:
            p["cash"] += diff * price * (1 - sell_fee(t))
            pnl = (price / p["cost"].get(t, price) - 1) * 100
            p["trades"].append({"date": when[t].isoformat(), "side": "매도", "ticker": t,
                                "shares": diff, "price": native[t], "pnl": round(pnl, 2)})
            fills.append(p["trades"][-1])
            p["positions"][t] = sh - diff
            if p["positions"][t] == 0:
                del p["positions"][t]
                p["cost"].pop(t, None)
    # 매수
    for t, target_sh in want.items():
        price = prices[t]
        cur = p["positions"].get(t, 0)
        diff = target_sh - cur
        if diff <= 0:
            continue
        diff = min(diff, int(p["cash"] // (price * (1 + buy_fee(t)))))
        if diff <= 0:
            continue
        p["cash"] -= diff * price * (1 + buy_fee(t))
        old_cost = p["cost"].get(t, price)
        p["cost"][t] = (old_cost * cur + price * diff) / (cur + diff)
        p["positions"][t] = cur + diff
        p["trades"].append({"date": when[t].isoformat(), "side": "매수", "ticker": t,
                            "shares": diff, "price": native[t]})
        fills.append(p["trades"][-1])
    p["trades"] = p["trades"][-200:]
    return fills, zero


def clean_targets(raw) -> dict[str, float]:
    out = {}
    for item in raw or []:
        t, w = item.get("ticker"), item.get("weight")
        if t in UNIVERSE and isinstance(w, (int, float)) and w > 0:
            out[t] = min(float(w), MAX_WEIGHT)
    s = sum(out.values())
    if s > 100:
        out = {t: w * 100 / s for t, w in out.items()}
    return out


# ---------------------------------------------------------------------------
# 판단
# ---------------------------------------------------------------------------
SUBMIT_TOOL = {
    "name": "submit_orders",
    "description": "목표 포트폴리오를 제출한다. 한국 종목은 내일 한국장 시가, 미국 종목은 오늘 밤 미국장 시가에 맞춘다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "keep_current": {"type": "boolean",
                             "description": "true면 지금 포트폴리오를 그대로 둔다(targets 무시)."},
            "targets": {
                "type": "array",
                "description": "종목별 목표 비중(%). 한국과 미국 종목을 합쳐 전체 자산 기준, 합이 100 이하, 나머지는 원화 현금.",
                "items": {"type": "object",
                          "properties": {"ticker": {"type": "string"},
                                         "weight": {"type": "number"}},
                          "required": ["ticker", "weight"]},
            },
            "reason": {"type": "string", "description": "판단 근거 2~3문장. '~했다', '~이다'로 끝나는 평서문, 목록이나 굵은 글씨 없이"},
            "diary": {"type": "string", "description": "오늘의 한 줄 일기, 캐릭터 말투로"},
        },
        "required": ["keep_current", "targets", "reason", "diary"],
    },
}


def holdings_text(p, stats):
    if not p["positions"]:
        return "보유 종목 없음"
    lines = []
    for t, sh in p["positions"].items():
        cur = stats.get(t, {}).get("close_krw")
        cost = p["cost"].get(t)
        pnl = f"{(cur / cost - 1) * 100:+.1f}%" if cur and cost else "?"
        val = f", 평가 {sh * cur:,.0f}원" if cur else ""
        lines.append(f"{t} {UNIVERSE.get(t, t)} {sh}주 (원화 평단 {cost:,.0f}원, 수익률 {pnl}{val})")
    return "\n".join(lines)


def fills_text(fills, zero):
    """지난 주문이 실제로 어떻게 체결됐는지. 일기에 적은 주문과 계좌가 다를 때 이유를 알 수 있게."""
    if fills is None:
        return None
    lines = []
    for f in fills:
        unit = f"${f['price']:,.2f}" if is_us(f["ticker"]) else f"{f['price']:,.0f}원"
        lines.append(f"- {f['date']} {UNIVERSE.get(f['ticker'], f['ticker'])} {f['shares']}주 {f['side']} ({unit})")
    for t in zero:
        lines.append(f"- {UNIVERSE.get(t, t)}: 비중을 적었지만 한 주 값에 비해 너무 작아 0주가 되어 사지 않음")
    return "\n".join(lines) or "- 체결 없음(주문을 내지 않았거나 이미 목표대로라서)"


def share_text(stats, equity):
    """한 주 값이 자산에서 차지하는 비중. 비싼 종목은 비중을 이 단위로 생각해야 원하는 주식 수가 된다."""
    rows = []
    for t, s in stats.items():
        w = (s.get("close_krw") or 0) / equity * 100 if equity else 0
        if w >= 2:
            rows.append(f"{UNIVERSE[t]} {w:.1f}%")
    return ", ".join(rows) or None


def build_prompt(pid, p, table, stats, d, equity, news=None, fills=None):  # news = 내 조사 노트, fills = (체결, 0주 종목)
    recent = "\n".join(f"- {j['date']}: {j['diary']}" for j in p["journal"][-3:]) or "- 없음"
    ret = (equity / START_CASH - 1) * 100
    parts = [
        f"오늘은 {d.isoformat()} 한국 증시 마감 직후다. 가상 1천만 원으로 하는 모의투자 대회에 참가 중이다.",
        f"규칙: 아래 한국 {len(UNIVERSE_KR)}개, 미국 {len(UNIVERSE_US)}개 종목만 거래 가능. 한 종목 최대 {MAX_WEIGHT:.0f}%. "
        "비중은 한국과 미국을 합친 전체 자산 기준이고, 미국 종목은 원화를 달러로 바꿔 산다(환율 변동도 수익률에 반영). "
        "한국 종목은 내일 한국장 시가, 미국 종목은 오늘 밤 미국장 시가에 체결된다. "
        "비중은 체결 가격으로 주식 수로 바뀌고, 가장 가까운 정수 주로 반올림된다. 원하는 주식 수가 있으면 "
        "'한 주 비중 x 주식 수'로 비중을 적는다. "
        "한국 종목은 팔 때 약 0.2%, 미국 종목은 사고팔 때 각각 약 0.1% 비용이 든다. 다른 참가자보다 수익률이 높아야 한다.",
        f"\n[내 상태]\n총자산 {equity:,.0f}원 (시작 대비 {ret:+.2f}%), 현금 {p['cash']:,.0f}원\n"
        + holdings_text(p, stats),
    ]
    done = fills_text(*fills) if fills else None
    if done:
        parts.append(f"\n[지난 주문 체결 결과]\n{done}")
    one = share_text(stats, equity)
    if one:
        parts.append(f"\n[한 주 값이 내 자산에서 차지하는 비중, 2% 이상만]\n{one}")
    parts += [
        f"\n[최근 내 일기]\n{recent}",
        f"\n[오늘 시세]\n{table}",
    ]
    if news:
        parts.append(f"\n[오늘 내가 조사한 내용]\n{news}")
    parts.append("\nsubmit_orders 도구로 내일 목표 포트폴리오를 제출하라. 일기는 한국어로.")
    return "\n".join(parts)


def spend_key(d):
    w = window_for(d)
    return w["id"] if w else d.strftime("%Y-%m")


def month_cost(usage, d):
    """지금 크레딧 구간에서 쓴 금액(구간 밖이면 그달)."""
    return usage["by_month"].get(spend_key(d), 0.0)


def pick_model(usage, d):
    """지금 크레딧 구간의 남은 예산과 남은 거래일을 보고 모델과 조사 여부를 정한다."""
    w = window_for(d)
    if w is None:
        return None, False                      # 쓸 크레딧이 없는 날: 판단 쉼(보유 유지)
    spent = month_cost(usage, d)
    budget = w["budget"]
    if spent >= budget:
        return None, False                      # 예산 소진
    remaining = budget - spent
    days_left = max(1, len(pd.bdate_range(d, date.fromisoformat(w["end"]))))
    allowance = remaining / days_left           # 남은 거래일에 고르게 나눈 오늘 몫
    if allowance >= 4.0:
        return MODEL, True                      # Fable 판단 + 조사
    if allowance >= 2.0:
        return "claude-opus-5-5", True          # 조금 빠듯하면 판단을 Opus로
    if allowance >= 0.8:
        return FALLBACK_MODEL, True             # 더 빠듯하면 Sonnet 판단 + 조사
    return FALLBACK_MODEL, False                # 거의 없으면 조사 생략


def call_claude(client, usage, d, model, stage=None, pid=None, **kw):
    resp = client.messages.create(model=model, **kw)
    it, ot = resp.usage.input_tokens, resp.usage.output_tokens
    usage["input_tokens"] += it
    usage["output_tokens"] += ot
    searches = 0
    stu = getattr(resp.usage, "server_tool_use", None)
    if stu is not None:
        searches = getattr(stu, "web_search_requests", 0) or 0
        usage["web_searches"] += searches
    pin, pout = PRICES.get(model, PRICES["claude-fable-5-1"])
    cost = it / 1e6 * pin + ot / 1e6 * pout + searches * SEARCH_PRICE
    usage["cost_usd"] += cost
    key = spend_key(d)
    usage["by_month"][key] = usage["by_month"].get(key, 0.0) + cost
    # 어디에 썼는지 나눠 적는다(2026-12-05부터). 선수가 하는 일은 그대로이고 기록만 늘어난다.
    # usage["daily"][날짜] = {"research": 조사, "decide": 판단, "searches": 웹 검색 수, "players": {선수: 금액}}
    day = usage.setdefault("daily", {}).setdefault(d.isoformat(), {"research": 0.0, "decide": 0.0,
                                                                   "searches": 0, "players": {}})
    st_key = stage if stage in ("research", "decide") else "decide"
    day[st_key] = round(day[st_key] + cost, 6)
    day["searches"] += searches
    if pid:
        day["players"][pid] = round(day["players"].get(pid, 0.0) + cost, 6)
    return resp


EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D][ \\t]?")   # 지시를 어기고 넣은 이모지는 저장할 때 뺀다

_TAG_WORDS = {"확인": "확인|사실|확인된 사실|팩트", "추측": "추측|전망|해석|추정|예상"}
_TAG_ANY = "확인|사실|확인된 사실|팩트|추측|전망|해석|추정|예상"


def tidy_note(note):
    """모델이 지시와 다르게 쓴 꼬리표(【확인】, (사실), [추측, 전망] 등)를 [확인], [추측]으로 맞추고 이모지를 뺀다."""
    note = EMOJI.sub("", note.replace("·", ", "))
    for tag, words in _TAG_WORDS.items():
        note = re.sub(rf"[【\[(（<]\s*(?:{words})(?:\s*[,/]\s*(?:{_TAG_ANY}))*\s*[】\])）>]", f"[{tag}]", note)
    return re.sub(r"^(\s*\d+\.\s*)\*\*(\[(?:확인|추측)\])\s*", r"\1\2 **", note, flags=re.M)


# 조사 노트 형식. 선수와 모델이 달라도 같은 모양으로 읽히게 한다.
NOTE_FORMAT = ("형식은 꼭 이렇게 맞춰. 제목이나 머리말 없이 바로 번호 목록으로 시작한다. "
               "각 항목은 '1. [확인] 주제: 내용' 꼴이고, 꼬리표는 [확인]과 [추측] 두 가지만 항목 맨 앞에 쓴다. "
               "주제에는 종목명이나 '코스피 수급', '미국 증시'처럼 짧은 이름을 쓴다. 한 항목은 세 문장 이내로 하고 중요한 것부터 적는다. "
               "문장은 '~했다', '~이다'로 끝낸다. 굵은 글씨, 표, 이모지, 다른 모양의 꼬리표, 맺음말은 쓰지 않는다. ")


def research(client, usage, d, model, pid):
    names = ", ".join(UNIVERSE.values())
    focus = PLAYERS[pid].get("research", "오늘 한국 증시 주요 뉴스")
    msgs = [{"role": "user", "content":
             f"{d.isoformat()} 기준으로 웹에서 다음을 조사해서 15줄 이내로 정리해줘: {focus}. "
             "한국과 미국 시장을 모두 본다. "
             f"관련 종목명을 꼭 붙이고, 확인한 사실과 추측을 구분해. 거래 가능 종목: {names}. "
             + NOTE_FORMAT +
             "이 단계는 조사만 한다. 매수, 매도, 유지 같은 결정이나 비중 제안은 쓰지 말고, "
             "변수 이름이나 코드 같은 프로그램 용어도 쓰지 마."}]
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": month_setting(d, "search_max", SEARCH_MAX),
              "user_location": {"type": "approximate", "country": "KR", "timezone": "Asia/Seoul"}}]
    # max_tokens는 API 호출마다 꼭 정해야 하는 출력 길이 상한이에요. 실제로 쓴 만큼만 돈이 나가요.
    # 처음 2,500에서 10/16에 8,000으로 올렸는데, 검색 사이사이 쓰는 글까지 이 한도에 들어가서
    # 11/30에는 7명의 노트가 비거나 끊겼어요(Fable, Haiku, 김버핏, 정반도는 통째로 빔). 그래서 16,000으로 올려요.
    resp, parts, best = None, [], ""
    for _ in range(4):
        resp = call_claude(client, usage, d, model, stage="research", pid=pid, max_tokens=16000,
                           system=PLAYERS[pid]["persona"], tools=tools, messages=msgs)
        # 검색 전 "찾아볼게요" 같은 말은 버리고, 마지막 검색 결과 뒤에 나온 정리만 모은다
        chunk = []
        for b in resp.content:
            if b.type == "web_search_tool_result":
                seg = "".join(chunk).strip()
                if len(seg) > len(best):
                    best = seg                    # 검색 사이에 써 둔 정리 중 가장 긴 것(최후의 대비책)
                chunk, parts = [], []
            elif b.type == "text":
                chunk.append(b.text)
        parts.extend(chunk)
        if resp.stop_reason != "pause_turn":
            break
        msgs = msgs + [{"role": "assistant", "content": resp.content}]
    text = "".join(parts).strip()
    if resp.stop_reason == "max_tokens":
        # 길이 제한에 걸리면 노트가 중간에 끊기거나 통째로 비어요. 지금까지 찾은 것만으로 한 번 더 짧게 정리시켜요.
        # 11/30에는 이 단계에서 모델이 또 검색하려 하거나 끝을 못 맺어 빈 노트가 남았어요.
        # 그래서 검색을 아예 못 하게(tool_choice none) 하고, 끝을 못 맺어도 정리된 만큼은 써요.
        redo = ""
        try:
            keep = [b for b in resp.content if b.type != "text"]
            while keep and keep[-1].type == "server_tool_use":   # 결과 없이 끊긴 검색 요청은 뺀다
                keep.pop()
            if keep:
                kw = dict(max_tokens=4000, system=PLAYERS[pid]["persona"], tools=tools,
                          messages=msgs + [{"role": "assistant", "content": keep},
                                           {"role": "user", "content": "길이 제한에 걸렸어. 새로 검색하지 말고 "
                                            "지금까지 찾은 내용만 같은 형식으로 12줄 이내로 처음부터 다시 정리해줘."}])
                try:
                    again = call_claude(client, usage, d, model, stage="research", pid=pid,
                                        tool_choice={"type": "none"}, **kw)
                except Exception as e:   # tool_choice none을 받지 않는 모델이면 예전 방식으로
                    print("조사 노트 다시 정리(tool_choice none) 실패, 예전 방식으로:", e)
                    again = call_claude(client, usage, d, model, stage="research", pid=pid, **kw)
                redo = "".join(b.text for b in again.content if b.type == "text").strip()
                if redo and again.stop_reason == "end_turn":
                    return redo
                print(f"{pid} 조사 노트 다시 정리가 끝을 못 맺음: stop_reason={again.stop_reason}, {len(redo)}자")
        except Exception as e:  # 다시 정리가 안 되면 끊긴 노트를 그대로 쓴다
            print("조사 노트 다시 정리 실패:", e)
        text = max([text, redo] + ([best] if len(best) > 200 else []), key=len)   # 짧은 "찾아볼게요"는 쓰지 않음
        text += "\n(길이 제한으로 여기까지)"
    return text or "조사 결과 없음"


def decide_llm(client, usage, d, model, pid, p, table, stats, equity, news=None, fills=None):
    # 일부 모델(Fable 등)은 도구 강제 지정(tool_choice tool/any)을 지원하지 않아 auto로 두고,
    # 도구를 안 쓰고 끝나면 한 번 더 요청한다.
    system = (PLAYERS[pid]["persona"]
              + " 답할 때는 반드시 submit_orders 도구를 정확히 한 번 호출해서 결정을 제출한다."
              " 일기와 근거에서 단어를 가운뎃점(·)으로 잇지 말고 쉼표를 쓴다.")
    msgs = [{"role": "user", "content": build_prompt(pid, p, table, stats, d, equity, news, fills)}]
    for _ in range(2):
        resp = call_claude(client, usage, d, model, stage="decide", pid=pid, max_tokens=4000, system=system,
                           tools=[SUBMIT_TOOL], messages=msgs)
        for b in resp.content:
            if b.type == "tool_use" and b.name == "submit_orders":
                return b.input
        msgs = msgs + [{"role": "assistant", "content": resp.content},
                       {"role": "user", "content": "submit_orders 도구로 결정을 제출해줘."}]
    return {"keep_current": True, "targets": [], "reason": "도구 호출 없이 끝나 유지", "diary": "(응답 없음)"}


def decide_mock(pid, p, stats, d):
    """--dry-run 용 가짜 판단. API를 부르지 않는다."""
    rng = random.Random(f"{pid}{d}")
    ranked = sorted(stats, key=lambda t: stats[t]["r20"], reverse=True)
    if pid == "semi":
        picks = ["005930.KS", "000660.KS", "NVDA"]
        return {"keep_current": False, "targets": [{"ticker": t, "weight": 30} for t in picks],
                "reason": "가짜 판단(dry-run)", "diary": "HBM과 GPU가 답이다."}
    if pid == "contrarian":
        picks = ranked[-3:]
        diary = f"다들 {UNIVERSE[picks[0]]}를 버릴 때 나는 줍는다."
    elif pid == "semi":
        picks = ["005930.KS", "000660.KS"]
        diary = "HBM이 답이다."
    elif pid == "bio":
        picks = ["207940.KS", "068270.KS"]
        diary = "바이오는 기다림의 미학."
    elif pid == "defensive":
        if p["positions"] and rng.random() < 0.85:
            return {"keep_current": True, "targets": [], "reason": "유지", "diary": "배당은 배신하지 않는다."}
        picks = ["105560.KS", "055550.KS", "017670.KS", "032830.KS"]
        diary = "금융과 통신으로 단단하게."
    elif pid == "momentum":
        picks = ranked[:3]
        diary = f"{UNIVERSE[picks[0]]}가 제일 세다. 올라탄다."
    elif pid == "value":
        if p["positions"] and rng.random() < 0.8:
            return {"keep_current": True, "targets": [], "reason": "기다린다.", "diary": "오늘도 버틴다."}
        picks = ranked[-4:]
        diary = f"{UNIVERSE[picks[0]]}가 싸 보인다. 조금씩 담는다."
    else:
        picks = rng.sample(list(stats), 3)
        diary = f"{UNIVERSE[picks[0]]} 관련 뉴스가 많았다."
    w = 90 / len(picks)
    return {"keep_current": False, "targets": [{"ticker": t, "weight": w} for t in picks],
            "reason": "가짜 판단(dry-run)", "diary": diary}


def decide_monkey(p, d):
    if p["positions"] and d.weekday() != 0:
        return {"keep_current": True, "targets": [], "reason": "월요일이 아님", "diary": "바나나 먹는 중."}
    rng = random.Random(d.isoformat())
    picks = rng.sample(list(UNIVERSE), 3)
    return {"keep_current": False, "targets": [{"ticker": t, "weight": 33} for t in picks],
            "reason": "무작위", "diary": "우끼끼! " + ", ".join(UNIVERSE[t] for t in picks)}


# ---------------------------------------------------------------------------
# 하루 진행
# ---------------------------------------------------------------------------

def run_day(st, data, d, client=None, dry=False):
    # 1) 지난번 주문 체결 (한국은 오늘 시가, 미국은 주문 뒤 처음 열린 미국장 시가)
    prev = date.fromisoformat(st["last_date"]) if st["last_date"] else None
    us_date = us_exec_date(data, prev, d)
    fills = {}
    for pid, p in st["players"].items():
        if p["pending"] is not None:
            fills[pid] = rebalance(p, p["pending"], data, d, us_date)
            p["pending"] = None
    b = st["bench"]
    if b["shares"] == 0 and px(data, BENCH, d, "Open"):
        o = px(data, BENCH, d, "Open")
        b["shares"] = int(b["cash"] // (o * (1 + BUY_FEE)))
        b["cash"] -= b["shares"] * o * (1 + BUY_FEE)
    bu = st["bench_us"]
    if bu["shares"] == 0 and us_date and px(data, BENCH_US, us_date, "Open"):
        o = krw(data, BENCH_US, px(data, BENCH_US, us_date, "Open"), us_date)
        bu["shares"] = int(bu["cash"] // (o * (1 + US_FEE)))
        bu["cash"] -= bu["shares"] * o * (1 + US_FEE)

    # 2) 평가
    for pid, p in st["players"].items():
        p["history"].append({"date": d.isoformat(), "equity": round(equity_at(p, data, d))})
    bc = px(data, BENCH, d, "Close") or _last_close(data, BENCH, d) or 0
    b["history"].append({"date": d.isoformat(), "equity": round(b["cash"] + b["shares"] * bc)})
    if bu["shares"] or bu["history"]:
        bu["history"].append({"date": d.isoformat(),
                              "equity": round(bu["cash"] + bu["shares"] * (last_krw(data, BENCH_US, d) or 0))})

    # 3) 내일 주문
    table, stats = market_table(data, d)
    usage = st["usage"]
    days_key = "days_" + d.strftime("%Y-%m")
    for pid, p in st["players"].items():
        if pid not in PLAYERS:
            continue
        kind = PLAYERS[pid]["kind"]
        eq = p["history"][-1]["equity"]
        model, do_research = (None, False) if dry else pick_model(usage, d)
        fixed = PLAYERS[pid].get("model")
        if fixed and model is not None:          # 모델 대결 선수: 예산이 남아 있으면 항상 자기 모델로 조사와 판단
            model, do_research = fixed, month_setting(d, "battle_research", True)
        note = None
        if kind == "random":
            dec = decide_monkey(p, d)
        elif dry:
            dec = decide_mock(pid, p, stats, d)
        elif model is None:
            dec = {"keep_current": True, "targets": [], "reason": "쓸 수 있는 크레딧이 없어 쉬는 중",
                   "diary": "(크레딧 소진, 보유 유지)"}
        else:
            try:
                if do_research:
                    rmodel = fixed or PLAYERS[pid].get("research_model") or month_setting(d, "research_model", RESEARCH_MODEL)
                    note = research(client, usage, d, rmodel, pid)
                dec = decide_llm(client, usage, d, model, pid, p, table, stats, eq, note, fills.get(pid))
            except Exception as e:  # 한 선수 오류로 리그 전체가 멈추지 않게
                print(f"{pid} 오류:", e)
                dec = {"keep_current": True, "targets": [], "reason": f"오류로 유지: {e}"[:200],
                       "diary": "(오늘은 판단 실패)"}
        targets = None if dec.get("keep_current") else clean_targets(dec.get("targets"))
        p["pending"] = targets
        p["journal"].append({"date": d.isoformat(), "diary": dec.get("diary", "").replace("·", ", "),
                             "reason": dec.get("reason", "").replace("·", ", "), "targets": targets,
                             "model": model, "research": tidy_note(note) if note else note})
        if JOURNAL_KEEP:
            p["journal"] = p["journal"][-JOURNAL_KEEP:]
    usage.setdefault(days_key, [])
    if d.isoformat() not in usage[days_key]:
        usage[days_key].append(d.isoformat())
    st["last_date"] = d.isoformat()


# ---------------------------------------------------------------------------
# 페이지
# ---------------------------------------------------------------------------

def md(s):
    """조사 노트, 일기의 간단한 마크다운(굵게, 기울임, 코드, 제목, 목록)을 HTML로."""
    out = []
    for line in esc(s or "").split("\n"):
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<i>\1</i>", line)
        line = re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
        line = re.sub(r"^(\s*\d+\.\s*)\[(확인|추측)\]", r'\1<b class="tag">【\2】</b>', line)   # 조사 노트 꼬리표
        m = re.match(r"^\s*#{1,6}\s+(.*)$", line)
        if m:
            line = f"<b>{m.group(1)}</b>"
        line = re.sub(r"^(\s*)[-*]\s+", r"\1• ", line)
        line = re.sub(r"^(\s*• )([^:<]{1,24}):(?=\s)", r"\1<b>\2</b>:", line)   # '• 종목명: 내용'의 종목명
        out.append(line)
    return "\n".join(out)


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


WEEKDAYS = "월화수목금토일"


def kday(iso, long=False):
    """날짜 표기는 여기 한 곳에서만 정해요. 짧게는 11/27, 길게는 2026년 11월 27일 (금)."""
    try:
        x = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or "-"
    return f"{x.year}년 {x.month}월 {x.day}일 ({WEEKDAYS[x.weekday()]})" if long else f"{x.month}/{x.day}"


NAV_MARK = "<!--daynav-->"
NAV_CSS = (".daynav{display:flex;align-items:center;gap:8px;padding:12px 0 0;font-size:14px}"
           ".daynav a,.daynav span.off{flex:none;min-width:64px;padding:7px 10px;border:1px solid var(--line);border-radius:8px;"
           "color:var(--sub);text-decoration:none;text-align:center;font-variant-numeric:tabular-nums}"
           ".daynav span.off{color:var(--line)}"
           ".daynav select{flex:1;min-width:0;padding:7px 8px;border:1px solid var(--line);border-radius:8px;background:var(--card);"
           "color:var(--ink);font:inherit;font-weight:700;text-align:center;text-align-last:center}"
           ".daynote{margin-top:8px;font-size:13px;color:var(--muted)} .daynote a{color:var(--sub)}")
# 날짜 목록은 days.js 한 파일에만 둬요. 저장된 지난 페이지도 항상 최신 목록으로 이동할 수 있어요.
DAYS_JS = """(function(){
var el=document.getElementById('daynav');if(!el)return;
var days=window.LEAGUE_DAYS||[],cur=el.dataset.day,base=el.dataset.base,home=el.dataset.home;
if(!days.length)return;
var latest=days[0],i=days.indexOf(cur),W='일월화수목금토';
function p(s){var a=s.split('-');return[+a[0],+a[1],+a[2]];}
function wd(s){var a=p(s);return W[new Date(a[0],a[1]-1,a[2]).getDay()];}
function sh(s){var a=p(s);return a[1]+'/'+a[2];}
function url(s){return s===latest?home:base+s+'.html';}
function step(s,label,txt){
  if(!s){var o=document.createElement('span');o.className='off';o.textContent=txt.replace('-','').trim();return o;}
  var a=document.createElement('a');a.href=url(s);a.textContent=txt.replace('-',sh(s));a.setAttribute('aria-label',label+' '+sh(s));return a;}
var older=i>=0?days[i+1]:null,newer=i>0?days[i-1]:null;
var sel=document.createElement('select');sel.setAttribute('aria-label','날짜 선택');
var g=null,gm='';
days.forEach(function(s){
  var a=p(s),m=a[0]+'년 '+a[1]+'월';
  if(m!==gm){g=document.createElement('optgroup');g.label=m;sel.appendChild(g);gm=m;}
  var o=document.createElement('option');o.value=s;o.textContent=a[1]+'월 '+a[2]+'일 ('+wd(s)+')'+(s===latest?' 최신':'');
  if(s===cur)o.selected=true;g.appendChild(o);});
sel.onchange=function(){location.href=url(sel.value);};
el.textContent='';
el.appendChild(step(older,'이전 기록','\u2039 -'));el.appendChild(sel);el.appendChild(step(newer,'다음 기록','- \u203A'));
if(cur!==latest){var n=document.createElement('p');n.className='daynote';
  n.innerHTML='<a href="'+home+'">최신 기록 보기</a>';el.after(n);}
})();
"""


def nav_html(day, snapshot):
    pre, base, home = ("../", "", "../index.html") if snapshot else ("", "days/", "index.html")
    return (f'<nav class="daynav" id="daynav" data-day="{day}" data-base="{base}" data-home="{home}">'
            f'<noscript><a href="{home}">최신 기록</a></noscript></nav><script src="{pre}days.js" defer></script>')


# 사이트 아이콘(파비콘). 파일을 따로 두면 날짜별 페이지(docs/days/)에서 경로가 달라져서 페이지 안에 넣어요.
# 짙은 바탕에 캔들 다섯 개(오르면 빨강, 내리면 파랑)가 오르내리며 올라가요. 선이나 눈금 없이 캔들만. 홈 화면 아이콘 PNG(docs/icon-*.png)도 같은 그림이에요.
FAVICON_SVG = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'><defs><linearGradient id='bg' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#2A2826'/><stop offset='1' stop-color='#151413'/></linearGradient><linearGradient id='r' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#FF7B6E'/><stop offset='1' stop-color='#E5474B'/></linearGradient><linearGradient id='b' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#86B0FF'/><stop offset='1' stop-color='#5683EA'/></linearGradient></defs><rect width='512' height='512' rx='112' fill='url(#bg)'/><line x1='120' y1='300' x2='120' y2='390' stroke='#EE5A55' stroke-width='10' stroke-linecap='round'/><rect x='99' y='318' width='42' height='50' rx='8' fill='url(#r)'/><line x1='188' y1='262' x2='188' y2='384' stroke='#6E98F2' stroke-width='10' stroke-linecap='round'/><rect x='167' y='280' width='42' height='70' rx='8' fill='url(#b)'/><line x1='256' y1='214' x2='256' y2='330' stroke='#EE5A55' stroke-width='10' stroke-linecap='round'/><rect x='235' y='230' width='42' height='76' rx='8' fill='url(#r)'/><line x1='324' y1='230' x2='324' y2='318' stroke='#6E98F2' stroke-width='10' stroke-linecap='round'/><rect x='303' y='244' width='42' height='46' rx='8' fill='url(#b)'/><line x1='392' y1='120' x2='392' y2='262' stroke='#EE5A55' stroke-width='10' stroke-linecap='round'/><rect x='371' y='140' width='42' height='96' rx='8' fill='url(#r)'/></svg>"
FAVICON_TAG = ('<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,'
               + FAVICON_SVG.replace("#", "%23").replace("<", "%3C").replace(">", "%3E") + '">')


def add_favicon(page):
    if 'rel="icon"' in page:
        return page
    return page.replace("</title>", "</title>" + FAVICON_TAG, 1)


# 홈 화면에 추가했을 때 앱처럼(주소창 없이 전체 화면, 아이콘과 이름) 보이게 하는 설정.
# 아이콘 PNG(docs/icon-180, 192, 512)와 docs/manifest.webmanifest는 고정 파일이에요.
# 날짜별 페이지는 docs/days/ 안에 있어서 경로 앞에 ../를 붙여요.
APP_MARK = "<!--appmeta-->"


def app_meta(pre):
    return (f'<link rel="manifest" href="{pre}manifest.webmanifest">'
            f'<link rel="apple-touch-icon" href="{pre}icon-180.png">'
            '<meta name="apple-mobile-web-app-capable" content="yes">'
            '<meta name="mobile-web-app-capable" content="yes">'
            '<meta name="apple-mobile-web-app-title" content="AI 리그">'
            '<meta name="apple-mobile-web-app-status-bar-style" content="default">'
            '<meta name="theme-color" content="#F7F6F2" media="(prefers-color-scheme: light)">'
            '<meta name="theme-color" content="#1A1916" media="(prefers-color-scheme: dark)">')


def add_app_meta(page, pre="../"):
    if 'rel="manifest"' in page:
        return page
    return page.replace("</title>", "</title>" + app_meta(pre), 1)


def upgrade_page(page, day):
    """예전 형식으로 저장된 날짜별 페이지를 지금 형식(날짜 표기, 날짜 이동 줄)으로 한 번만 맞춰요."""
    if 'id="daynav"' in page:
        return page
    snapshot = "../index.html" in page
    page = re.sub(r"<h2>지난 기록</h2>.*?<footer>", "<footer>", page, count=1, flags=re.S)
    page = re.sub(r'(<span class="date">)(\d{4}-\d\d-\d\d)( 마감 기준)', lambda m: m.group(1) + kday(m.group(2), True) + m.group(3), page, count=1)
    page = re.sub(r"(<footer>)(\d{4}-\d\d-\d\d)( 시작)", lambda m: m.group(1) + kday(m.group(2), True) + m.group(3), page, count=1)
    page = re.sub(r"(?<=>)(\d\d)-(\d\d)(?=(?:부터)?<)", lambda m: f"{int(m.group(1))}/{int(m.group(2))}", page)
    if snapshot:
        page = page.replace("<title>AI 투자 리그</title>", f"<title>AI 투자 리그 {kday(day)}</title>", 1)
    page = page.replace("</style>", NAV_CSS + "</style>", 1)
    return page.replace("</header>", "</header>" + nav_html(day, snapshot), 1)


def chart_svg(st):
    series = [(PLAYERS[pid]["name"], PLAYERS[pid]["color"], p["history"])
              for pid, p in st["players"].items()]
    series.append((BENCH_NAME, "var(--bench)", st["bench"]["history"]))
    if st.get("bench_us", {}).get("history"):
        series.append((BENCH_US_NAME, "var(--bench)", st["bench_us"]["history"]))
    n = max(len(h) for _, _, h in series)
    if n < 2:
        return "<p class='muted'>이틀 이상 쌓이면 그래프가 그려져요.</p>"
    W, H, L, R, T, B = 640, 260, 44, 12, 12, 26
    vals = [(e["equity"] / START_CASH - 1) * 100 for _, _, h in series for e in h]
    lo, hi = min(vals + [0]), max(vals + [0])
    pad = max((hi - lo) * 0.1, 0.5)
    lo, hi = lo - pad, hi + pad

    def x(i):
        return L + (W - L - R) * i / (n - 1)

    def y(v):
        return T + (H - T - B) * (hi - v) / (hi - lo)

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="수익률 추이">']
    step = (hi - lo) / 4
    for k in range(5):
        v = lo + step * k
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="grid"/>'
                   f'<text x="{L - 6}" y="{y(v) + 4:.1f}" class="ax" text-anchor="end">{v:+.0f}%</text>')
    out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="zero"/>')
    dates = series[0][2]
    for i in (0, n - 1):
        if i < len(dates):
            out.append(f'<text x="{x(i):.1f}" y="{H - 6}" class="ax" text-anchor="{"start" if i == 0 else "end"}">'
                       f'{kday(dates[i]["date"])}</text>')
    for name, color, h in series:
        off = n - len(h)
        pts = " ".join(f"{x(i + off):.1f},{y((e['equity'] / START_CASH - 1) * 100):.1f}"
                       for i, e in enumerate(h))
        dash = (' stroke-dasharray="5 4"' if name == BENCH_NAME
                else ' stroke-dasharray="1.5 3.5" stroke-linecap="round"' if name == BENCH_US_NAME else "")
        out.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2.2"{dash}>'
                   f'<title>{esc(name)}</title></polyline>')
    out.append("</svg>")
    return "".join(out)


def month_ret(history, d):
    """d가 속한 달의 수익률(%). 기준은 전달 마지막 거래일 평가액, 그 달에 시작했으면 시작 금액."""
    if not history:
        return 0.0
    before = [e["equity"] for e in history if e["date"] < d[:7] + "-01"]
    base = before[-1] if before else START_CASH
    now = [e["equity"] for e in history if e["date"] <= d]
    return ((now[-1] if now else base) / base - 1) * 100


def pct_td(v, digits=2, cls=""):
    return f'<td class="num {"up" if v >= 0 else "down"}{cls}">{v:+.{digits}f}%</td>'


def render(st, data=None):
    d = st["last_date"] or "-"
    mon = f"{int(d[5:7])}월" if d != "-" else "이번 달"
    rows = []
    for pid, p in st["players"].items():
        h = p["history"]
        eq = h[-1]["equity"] if h else START_CASH
        prev = h[-2]["equity"] if len(h) > 1 else START_CASH
        rows.append((pid, eq, (eq / START_CASH - 1) * 100, (eq / prev - 1) * 100))
    bh = st["bench"]["history"]
    beq = bh[-1]["equity"] if bh else START_CASH
    rows.sort(key=lambda r: r[1], reverse=True)

    board = []
    for rank, (pid, eq, tot, day) in enumerate(rows, 1):
        pl = PLAYERS[pid]
        board.append(
            f'<tr><td class="rk">{rank}</td><td><span class="dot" style="background:{pl["color"]}"></span>'
            f'<span class="full">{esc(pl["name"])}</span><span class="short">{esc(pl["short"])}</span></td><td class="num hide-m">{eq:,.0f}원</td>'
            f'<td class="num {"up" if tot >= 0 else "down"}">{tot:+.2f}%</td>'
            + pct_td(month_ret(st["players"][pid]["history"], d)) +
            f'<td class="num {"up" if day >= 0 else "down"}">{day:+.2f}%</td></tr>')
    btot = (beq / START_CASH - 1) * 100
    board.append(f'<tr class="bench"><td class="rk"></td><td><span class="dot dash"></span>KOSPI200</td>'
                 f'<td class="num hide-m">{beq:,.0f}원</td><td class="num {"up" if btot >= 0 else "down"}">{btot:+.2f}%</td>'
                 + pct_td(month_ret(bh, d)) + '<td></td></tr>')
    buh = st.get("bench_us", {}).get("history") or []
    if buh:
        ueq = buh[-1]["equity"]
        utot = (ueq / START_CASH - 1) * 100
        board.append(f'<tr class="bench"><td class="rk"></td><td><span class="dot dot2"></span>S&amp;P500</td>'
                     f'<td class="num hide-m">{ueq:,.0f}원</td><td class="num {"up" if utot >= 0 else "down"}">{utot:+.2f}%</td>'
                     + pct_td(month_ret(buh, d)) + '<td></td></tr>')

    battle = []
    mrows = [r for r in rows if PLAYERS[r[0]].get("model")]
    for rank, (pid, eq, tot, day) in enumerate(mrows, 1):
        pl = PLAYERS[pid]
        since = kday(st["players"][pid]["history"][0]["date"]) if st["players"][pid]["history"] else "-"
        battle.append(
            f'<tr><td class="rk">{rank}</td><td><span class="dot" style="background:{pl["color"]}"></span>{esc(pl["short"])}</td>'
            f'<td class="num muted hide-m">{since}부터</td>'
            f'<td class="num {"up" if tot >= 0 else "down"}">{tot:+.2f}%</td>'
            + pct_td(month_ret(st["players"][pid]["history"], d)) +
            f'<td class="num {"up" if day >= 0 else "down"}">{day:+.2f}%</td></tr>')
    battle_html = (
        '<h2>모델 대결</h2><p class="muted" style="font-size:13.5px;margin-bottom:6px">'
        '성격과 정보는 같고 모델만 달라요. 조사와 판단 모두 각자 모델로 해요.</p>'
        f'<table><tr><td></td><td class="muted">모델</td><td class="num muted hide-m">참가</td><td class="num muted">누적</td><td class="num muted">{mon}</td>'
        f'<td class="num muted">오늘</td></tr>{"".join(battle)}</table>') if battle else ""

    cards = []
    for pid, eq, tot, _ in rows:
        p, pl = st["players"][pid], PLAYERS[pid]
        j = p["journal"][-1] if p["journal"] else {}
        hold = []
        for t, sh in sorted(p["positions"].items(), key=lambda kv: -kv[1]):
            price = last_krw(data, t, date.fromisoformat(st["last_date"])) if data else None
            cost = p["cost"].get(t)
            pnl = f' <span class="{"up" if price >= cost else "down"}">{(price / cost - 1) * 100:+.1f}%</span>' \
                if price and cost else ""
            flag = ' <span class="muted">미국</span>' if is_us(t) else ""
            hold.append(f"<li>{esc(UNIVERSE.get(t, t))}{flag} {sh}주{pnl}</li>")
        cash_pct = p["cash"] / eq * 100 if eq else 0
        hold.append(f'<li class="muted">현금 {cash_pct:.0f}%</li>')
        plan = j.get("targets")
        plan_txt = "그대로 유지" if plan is None else (
            ", ".join(f"{UNIVERSE[t]} {w:.0f}%" for t, w in plan.items()) or "전부 현금")
        cards.append(
            f'<article class="card" style="--c:{pl["color"]}"><h3>{esc(pl["name"])}</h3>'
            f'<p class="diary">“{md(j.get("diary", ""))}”</p>'
            f'<p class="reason">{md(j.get("reason", ""))}</p>'
            f'<div class="k">보유</div><ul>{"".join(hold)}</ul>'
            f'<div class="k">내일 계획</div><p class="plan">{esc(plan_txt)}</p>'
            + (f'<details><summary>오늘 조사 노트</summary><p class="note">{md(j["research"])}</p></details>'
               if j.get("research") else "")
            + '</article>')

    trades = []
    for pid, p in st["players"].items():
        for t in p["trades"]:
            trades.append((t["date"], PLAYERS[pid]["short"], t))
    trades.sort(key=lambda x: x[0], reverse=True)
    trow_list = []
    for dt, nm, t in trades[:20]:
        pnl = f'{t["pnl"]:+.1f}%' if "pnl" in t else ""
        side_cls = "up" if t["side"] == "매수" else "down"
        trow_list.append(
            f'<tr><td>{kday(dt)}</td><td>{esc(nm)}</td><td class="{side_cls}">{t["side"]}</td>'
            f'<td>{esc(UNIVERSE.get(t["ticker"], t["ticker"]))}</td><td class="num">{t["shares"]}주</td>'
            f'<td class="num hide-m">{("$" + format(t["price"], ",.2f")) if is_us(t["ticker"]) else format(t["price"], ",.0f")}</td>'
            f'<td class="num">{pnl}</td></tr>')
    thead = ('<tr><td class="muted">날짜</td><td class="muted">선수</td><td class="muted">구분</td><td class="muted">종목</td>'
             '<td class="num muted">수량</td><td class="num muted hide-m">체결가</td><td class="num muted">손익</td></tr>')
    trows = (thead + "".join(trow_list)) if trow_list else '<tr><td colspan="7" class="muted">아직 체결된 거래가 없어요.</td></tr>'

    u = st["usage"]
    days = len(st["bench"]["history"])
    legend = "".join(f'<span><i style="background:{PLAYERS[pid]["color"]}"></i>{esc(PLAYERS[pid]["name"])}</span>'
                     for pid in st["players"]) + f'<span><i class="dash"></i>{BENCH_NAME}</span>' \
        + (f'<span><i class="dot2"></i>{BENCH_US_NAME}</span>' if st.get("bench_us", {}).get("history") else "")

    html = f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light dark"><title>AI 투자 리그</title>{FAVICON_TAG}{APP_MARK}
<style>
:root{{--bg:#F7F6F2;--card:#FFFFFF;--ink:#23221F;--sub:#55534C;--muted:#8C897F;--line:#E6E3DA;--up:#C2352B;--down:#2D5FA8;--bench:#55534C}}
@media (prefers-color-scheme:dark){{:root{{--bg:#1A1916;--card:#22211D;--ink:#EEEBE3;--sub:#C2BEB3;--muted:#8B877D;--line:#34322D;--up:#F07C70;--down:#8DB4EC;--bench:#C2BEB3}}}}
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:var(--bg);color:var(--ink);font-family:-apple-system,"Apple SD Gothic Neo","Noto Sans KR","Malgun Gothic",sans-serif;line-height:1.55;word-break:keep-all}}
.shell{{max-width:760px;margin:0 auto;padding:0 16px 40px}}
header{{display:flex;justify-content:space-between;align-items:baseline;gap:12px;padding:20px 0 12px;border-bottom:3px solid var(--ink)}}
h1{{font-size:22px;font-weight:800}} .date{{color:var(--sub);font-size:14px}}
.lede{{padding:18px 0;font-size:17px;font-weight:700;color:var(--sub)}}
h2{{font-size:16px;font-weight:800;margin:32px 0 10px;padding-bottom:8px;border-bottom:1.5px solid var(--ink)}}
table{{width:100%;border-collapse:collapse;font-size:14.5px}}
td{{padding:10px 6px;border-bottom:1px solid var(--line)}} .num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.rk{{width:24px;font-weight:800;color:var(--muted)}} tr.bench td{{color:var(--sub)}}
.dot{{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px;vertical-align:0}}
.dot.dash,.legend i.dash{{background:none;border-top:2px dashed var(--bench);border-radius:0;height:0;width:14px;vertical-align:4px}}
.dot.dot2,.legend i.dot2{{background:none;border-top:2px dotted var(--bench);border-radius:0;height:0;width:14px;vertical-align:4px}}
.up{{color:var(--up)}} .down{{color:var(--down)}} .muted{{color:var(--muted)}}
svg{{width:100%;height:auto;display:block}} .grid{{stroke:var(--line)}} .zero{{stroke:var(--muted);stroke-width:1}}
.ax{{fill:var(--muted);font-size:11px}}
.legend{{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:var(--sub);margin-top:8px}}
.legend i{{display:inline-block;width:14px;height:3px;margin-right:6px;vertical-align:4px;border-radius:2px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}}
.card{{background:var(--card);border:1px solid var(--line);border-top:4px solid var(--c);border-radius:10px;padding:14px}}
.card h3{{font-size:15px;font-weight:800}} .diary{{margin-top:8px;font-size:15px;font-weight:600}}
.reason{{margin-top:6px;font-size:13px;color:var(--sub)}} .k{{margin-top:12px;font-size:12px;font-weight:700;color:var(--muted)}}
.card ul{{list-style:none;font-size:13.5px;margin-top:2px}} .plan{{font-size:13.5px}}
details{{margin-top:10px;font-size:13px}} summary{{cursor:pointer;color:var(--sub);font-weight:700}}
.note{{white-space:pre-wrap;margin-top:6px;color:var(--sub);font-size:12.5px}} .note b{{color:var(--ink)}} .note b.tag{{font-size:.9em;margin-right:2px;color:var(--sub)}} code{{font-size:.95em;background:var(--line);padding:0 3px;border-radius:3px}}
.trades td{{font-size:13px;padding:7px 4px;white-space:nowrap}} .short{{display:none}}
@media (max-width:520px){{.full{{display:none}} .short{{display:inline}} .hide-m{{display:none}} h1{{font-size:20px}}}}
{NAV_CSS}
footer{{margin-top:36px;padding-top:12px;border-top:3px solid var(--ink);font-size:12.5px;color:var(--muted)}}
</style></head><body><div class="shell">
<header><h1>AI 투자 리그</h1><span class="date">{kday(d, True)} 마감 기준</span></header>{NAV_MARK}
<p class="lede">가상 1천만 원으로 한국과 미국 주식을 굴린 지 {days}거래일째.</p>
<h2>순위</h2>
<table><tr><td></td><td class="muted">선수</td><td class="num muted hide-m">총자산</td><td class="num muted">누적</td><td class="num muted">{mon}</td><td class="num muted">오늘</td></tr>{"".join(board)}</table>
{battle_html}
<h2>수익률 추이</h2>{chart_svg(st)}<div class="legend">{legend}</div>
<h2>선수별 오늘</h2><div class="cards">{"".join(cards)}</div>
<h2>최근 거래</h2><table class="trades">{trows}</table>
<footer>{kday(st["start_date"], True)} 시작. 한국 종목은 다음 거래일 한국장 시가, 미국 종목은 그날 밤 미국장 시가에 체결. 미국 종목과 S&amp;P500은 원화로 환산.<br>
한국 매도 시 약 0.2%, 미국 매수와 매도 시 각각 약 0.1% 비용 반영.<br>
지금 크레딧 구간 사용액 약 ${month_cost(u, date.fromisoformat(st["last_date"])) if st["last_date"] else 0:.2f} / ${month_setting(date.fromisoformat(st["last_date"]), "budget", MONTHLY_BUDGET) if st["last_date"] else MONTHLY_BUDGET:.0f}.
누적 ${u["cost_usd"]:.2f}, 입력 {u["input_tokens"]:,} 토큰, 출력 {u["output_tokens"]:,} 토큰, 웹 검색 {u["web_searches"]}회.</footer>
</div></body></html>"""
    PAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    days_dir = PAGE_PATH.parent / "days"
    days_dir.mkdir(exist_ok=True)
    live = PAGE_PATH.name == "index.html"      # dry-run은 날짜별 기록을 건드리지 않아요
    PAGE_PATH.write_text(html.replace(NAV_MARK, nav_html(d, False) if live else "", 1).replace(APP_MARK, app_meta(""), 1))
    if not live:
        return
    if d != "-":                               # 같은 날 다시 그리면 최신으로 갱신
        (days_dir / f"{d}.html").write_text(
            html.replace(NAV_MARK, nav_html(d, True), 1).replace(APP_MARK, app_meta("../"), 1)
                .replace("<title>AI 투자 리그</title>", f"<title>AI 투자 리그 {kday(d)}</title>", 1))
    for f in days_dir.glob("????-??-??.html"):
        old = f.read_text()
        new = add_app_meta(add_favicon(upgrade_page(old, f.stem)))
        if new != old:
            f.write_text(new)
    past = sorted((f.stem for f in days_dir.glob("????-??-??.html")), reverse=True)
    (PAGE_PATH.parent / "days.js").write_text(f"window.LEAGUE_DAYS={json.dumps(past)};\n" + DAYS_JS)


# ---------------------------------------------------------------------------
# 알림
# ---------------------------------------------------------------------------

def notify_slack(st):
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        return
    ranked = sorted(st["players"].items(), key=lambda kv: kv[1]["history"][-1]["equity"], reverse=True)
    parts = [f"{i}위 {PLAYERS[pid]['name']} {(p['history'][-1]['equity'] / START_CASH - 1) * 100:+.1f}%"
             for i, (pid, p) in enumerate(ranked, 1)]
    b = st["bench"]["history"][-1]["equity"]
    text = (f"AI 투자 리그 {kday(st['last_date'], True)}\n" + "\n".join(parts)
            + f"\n(KOSPI200 {(b / START_CASH - 1) * 100:+.1f}%)")
    if st.get("bench_us", {}).get("history"):
        u_ = st["bench_us"]["history"][-1]["equity"]
        text += f" (S&P500 {(u_ / START_CASH - 1) * 100:+.1f}%)"
    top = ranked[0][1]["journal"][-1]["diary"] if ranked[0][1]["journal"] else ""
    if top:
        text += f"\n1위의 한마디: {top}"
    page = os.environ.get("LEAGUE_PAGE_URL")
    if page:
        text += f"\n{page}"
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # 알림 실패는 리그 진행에 영향 없음
        print("슬랙 알림 실패:", e)


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    today = datetime.now(KST).date()

    if a.dry_run:
        global STATE_PATH, PAGE_PATH
        STATE_PATH = ROOT / "state" / "dry_state.json"
        PAGE_PATH = ROOT / "docs" / "dry_run.html"
        data = fake_prices(130, today)
        dates = sorted(data[BENCH].index)[-a.days:]
        st = new_state(dates[0])
        for d in dates:
            run_day(st, data, d, dry=True)
        save_state(st)
        render(st, data)
        print(f"dry-run 완료: {PAGE_PATH}")
        return

    if a.reset and STATE_PATH.exists():
        STATE_PATH.unlink()

    data = fetch_prices()
    if BENCH not in data:
        sys.exit("시세를 받지 못했어요.")
    # 한 종목이라도 빠지면 그 종목을 가진 선수 자산이 0원으로 계산된다(11/13에 삼성전자로 실제로 생김).
    # 틀린 기록을 남기느니 오늘 실행을 멈추고, 다시 실행하게 한다.
    missing = [t for t in list(UNIVERSE) + [BENCH, BENCH_US, FX] if t not in data]
    if missing:
        sys.exit("시세를 받지 못한 종목이 있어 멈춰요: " + ", ".join(UNIVERSE.get(t, t) for t in missing))
    last = max(data[BENCH].index)
    st = load_state(last)
    now = datetime.now(KST)
    if not a.force:
        if last == today and (now.hour, now.minute) < MARKET_CLOSE_READY:
            print(f"장이 아직 안 끝났어요({now:%H:%M}). 15:50 이후에 실행돼야 해요.")
            return
        # GitHub 예약 실행이 몇 시간씩 밀려 자정을 넘기는 일이 잦다. 다음 날 한국장 시작(09:00) 전이면
        # 직전 거래일 몫으로 실행한다. 이미 했으면 아래 중복 방지에서 걸러진다.
        late = last < today and now.hour < 9 and (today - last).days <= 3
        if last != today and not late:
            print(f"오늘({today})은 휴장일이거나 시세가 아직 없어요. 마지막 거래일 {last}")
            return
        # 시세에서 최근 거래일이 빠져 오면 last가 이미 처리한 날보다 과거로 잡힌다(12/5 새벽에 12/3을 다시 처리함).
        # 그래서 같은 날뿐 아니라 더 과거인 날도 막는다.
        if st["last_date"] and last.isoformat() <= st["last_date"]:
            print(f"이미 실행했어요. 마지막 처리 {st['last_date']}, 시세의 마지막 거래일 {last}")
            return

    import anthropic
    client = anthropic.Anthropic()
    run_day(st, data, last, client=client)
    save_state(st)
    render(st, data)
    notify_slack(st)
    print(f"{last} 완료")


if __name__ == "__main__":
    main()
