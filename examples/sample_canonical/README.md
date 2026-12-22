# 예시 정본 (sample_canonical)

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님. 법적 효력이 없습니다.

대용량 정본(`runs/canonical/`)은 저장소에 들어 있지 않습니다. 이 폴더는 내려받은 직후, 인터넷 연결 없이도 Tier 2(검증 태그)와 Tier 3(법제처 해석례) 검색을 써 볼 수 있게 정본에서 잘라 낸 작은 표본입니다.

```sh
python3 -m governance.serve --canonical-root examples/sample_canonical search "식품위생법 영업정지 과태료"
```

- 담은 것: 식품위생법·여권법·주민등록법과 그 하위 법령, 천안시·태백시 조례, 법제처 법령해석례 6건. 이름은 `sample_`로 시작합니다.
- 뺀 것: 정부24·복지로·서식·보도자료. 이용 조건을 확인하지 않았거나 표본에 필요하지 않습니다.
- 일부만 담았으므로 여기에 없다고 해서 규정이 없는 것이 아닙니다. 실제 업무에는 국가법령정보센터 원문을 확인하십시오.
- 우리 기관 자료를 넣으려면 같은 모양(`배치이름/view.jsonl`, `ledger.jsonl`)으로 폴더를 만들고 `--canonical-dir`로 가리키면 됩니다.
- 다시 만들기: `python3 tools/build_sample_canonical.py` (로컬 정본이 있어야 함)
