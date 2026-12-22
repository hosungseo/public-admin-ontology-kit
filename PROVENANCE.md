# 자료의 출처

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

이 저장소에 든 자료가 어디서 왔는지 적는다. 라이선스는 [data/LICENSE.md](data/LICENSE.md)와 [NOTICE](NOTICE)를 따른다.

| 자료 | 온 곳 |
|---|---|
| `examples/source_sample/laws.jsonl` | 국가법령정보센터의 현행 법령 조문 294개(2026-10-31 정리) |
| `examples/restaurant_rows.jsonl`, `examples/restaurant_full_rows.jsonl` | 국가법령정보센터의 음식점 관련 법령 조문(2026-12-10 기준) |
| `examples/restaurant_repro/` | 위 조문에서 모델이 뽑은 값. 사람이 검수하지 않았다 |
| `data/governance/`의 장부 | 위 두 자료로 `governance.ingest`와 `governance.certify promote`를 돌려 만들었다. 사람이 검수하지 않았다 |
| `data/governance/expc_*.json`, `examples/sample_canonical/` 속 해석례 | 국가법령정보센터에 공개된 법령해석례의 제목·번호와 그 집계 |
| `rulecheck/data/` | 국가법령정보센터의 법령 이름과 약칭 |
| `examples/source_sample/예시기관/`, `examples/rulecheck_sample/`, `examples/replies_sample/` | 사용법을 보이려고 지어낸 것 |

자료의 정본은 관보와 국가법령정보센터다. 쓰기 전에 지금 원문을 확인한다.
