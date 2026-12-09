"""One-off: ask the 10 persona players (Sonnet 5.5, no web search) for their view on
holding 5 watchlist stocks long term. Small, capped spend; not part of the league."""
import os
import sys
from pathlib import Path

import anthropic

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import league as L  # noqa: E402

MODEL = "claude-sonnet-5-5"
PIDS = ["value", "momentum", "news", "contrarian", "semi", "bio", "defensive", "flow", "macro", "chart"]
PRICE = {"in": 2.0, "out": 10.0}  # USD per 1M tokens (Sonnet 5.5, same as league.py), for the cost line only
CAP_USD = 0.8

FACTS = """2026-12-10 기준으로 정리된 사실(웹 검색 없이 이것만 근거로 판단한다):
- 치폴레(CMG, 미국 외식): 12/8 종가 38.15달러. 1년 +27%, 1개월 +11%. 52주 고점 40.87달러(1/23) 대비 -7%, 10/23 저점 27.52달러 대비 +39%. 3분기 매출 +9.6%, 기존 매장 매출 +2.1%, 방문객 3분기 연속 증가. 영업이익률 15.9%에서 13.7%로 하락, EPS는 예상치 하회. 이익 전망치 하향 추세. 배당 없음.
- 로켓랩(RKLB, 미국 우주 발사체와 위성): 12/8 종가 57.14달러. 1년 +20%, 올해 -18%. 5/27 고점 150.23달러 대비 -62%. 3분기 매출 +73%, 수주잔고 35.7억 달러. 중형 로켓 Neutron 첫 발사는 2027년으로 지연, 적자 지속. 연 변동성 약 93%.
- 조비 에비에이션(JOBY, 미국 전기 에어택시): 12/8 종가 3.72달러. 1년 -77%, 1개월 -37%. 아직 유료 승객 운항 없음. FAA 마지막 인증 단계 진행 중, 조종사 시험비행은 2027년 상반기, 두바이 유료 운항 2027년 2분기 목표. 분기 순손실 약 2억 달러, 현금 22억 달러, 7.5억 달러 신주 발행 프로그램.
- 두산에너빌리티(034020, 한국 원전과 가스터빈): 12/8 종가 49,700원. 올해 -34%, 5/7 고점 136,400원 대비 -64%. 3분기 영업이익 +90.5%, 수주잔고 26.6조원. 체코 원전 시공 협상 결렬(기자재 공급 계약은 유지). 12/3 공급계약 공시로 +12%, 다음 날 -9.5%. 증권사 목표가 10만~12만원.
- 엔씨소프트(036570, 한국 게임): 12/8 종가 186,800원. 1년 +31%, 1개월 -10%. 6/2 고점 338,000원 대비 -45%. 3분기 매출 6,865억원, 영업이익 1,196억원으로 흑자 전환. 아이온2 글로벌 매출은 4분기부터 본격 반영. 2027년 매출 목표 3.2조~3.4조원. 증권사 목표가 28만~38만원.
- 지난 1년 다섯 종목을 같은 비중으로 들었다면: 수익률 -17%, 최대 낙폭 -44.5%. 다섯 종목끼리 평균 상관 0.1, 로켓랩과 조비는 0.60.
"""

ASK = ("개인 투자자가 위 다섯 종목을 최소 6개월 이상 장기 보유하려고 한다. "
       "네 투자 스타일대로 의견을 말해줘. 형식: 첫 줄에 한 줄 결론. 그다음 종목별로 한 줄씩(담는다, 뺀다, 비중 작게 중 하나와 이유). "
       "마지막 줄에 이 계획에서 가장 걱정되는 점 하나. 전부 8줄 이내, 캐릭터 말투로. "
       "위에 없는 숫자나 사실을 지어내지 않는다. 단어를 가운뎃점(·)으로 잇지 말고 쉼표를 쓴다.")

client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
out = Path(__file__).parent / "out"
out.mkdir(exist_ok=True)
lines = ["# 선수별 의견: 다섯 종목 장기 보유", "",
         f"일회성 실행, 모델 {MODEL}, 웹 검색 없음. 사실 정리는 run.py의 FACTS.", ""]
spent = 0.0
for pid in PIDS:
    if spent >= CAP_USD:
        lines += [f"## {L.PLAYERS[pid]['name']}", "", "(비용 상한에 걸려 건너뜀)", ""]
        continue
    resp = client.messages.create(model=MODEL, max_tokens=4000, system=L.PLAYERS[pid]["persona"],
                                  messages=[{"role": "user", "content": FACTS + "\n" + ASK}])
    u = resp.usage
    spent += u.input_tokens / 1e6 * PRICE["in"] + u.output_tokens / 1e6 * PRICE["out"]
    text = "".join(b.text for b in resp.content if b.type == "text").strip().replace("·", ", ")
    lines += [f"## {L.PLAYERS[pid]['name']}", "", text, ""]
    print(pid, resp.stop_reason, [b.type for b in resp.content], u.output_tokens, round(spent, 4))
lines += [f"추정 사용액: {spent:.3f}달러"]
(out / "opinions.md").write_text("\n".join(lines), encoding="utf-8")
print("total", round(spent, 4))
