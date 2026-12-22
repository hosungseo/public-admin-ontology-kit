# 감사 판정자 고르기

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

칸별 예/아니오 판정(`audit/yesno.py`)은 추출 모델과 다른 모델을 판정자로 쓴다. 판정자는 환경변수로 고른다. 코드는 `audit/judges.py`, 시험은 `audit/test_judges.py`(모의 응답, 키·네트워크 불필요)다.

| `AUDIT_JUDGE` | 키 | 모델 변수(기본값) |
|---|---|---|
| `gemini` | `GEMINI_API_KEY` | `GEMINI_MODEL` (`gemini-2.5-flash`) |
| `claude` | `ANTHROPIC_API_KEY` | `CLAUDE_MODEL` (`claude-sonnet-5-5`) |
| `solar` | `UPSTAGE_API_KEY` | `SOLAR_MODEL` (`solar-pro2`) |

- `AUDIT_JUDGE`를 비우면 위 순서대로 **키가 있는 첫 판정자**를 쓴다.
- 키가 하나도 없거나, 고른 판정자의 키가 없으면 바로 멈추고 어떤 변수를 넣어야 하는지 알려 준다. 키 값은 출력하지 않는다.
- 판정 기록(`yesno.jsonl`)의 `model` 칸에 `판정자:모델`이 남는다.

```sh
export AUDIT_JUDGE=claude ANTHROPIC_API_KEY=...
python3 audit/yesno.py --run runs/shared_docs --schema shared_docs --rows ROWS.jsonl
```

## 예시: 다른 판정 경로를 붙이기
초기 1판 감사의 2차 판정 일부는 별도 게이트웨이를 거친 Gemini 계열 모델로 돌렸다. 이 경로는 저장소 코드의 기본값이 아니다. 비슷한 경로를 붙이려면 `audit/judges.py`의 `JUDGES`·`CALL`에 어댑터 하나(키 변수·기본 모델·HTTP 호출)를 더하고 `test_judges.py`에 모의 응답 시험을 하나 더하면 된다.
