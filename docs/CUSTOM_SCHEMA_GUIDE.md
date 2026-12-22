# 사용자 정의 스키마 실전 안내서 (Auto-Ontology Plug-in Spec v2)

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
> 이 안내서는 타 부처·지자체·연구자·기업이 **파이썬 코드를 한 줄도 고치지 않고** JSON 스키마 파일 하나만 끼워 넣어 **태깅 → 선언적 가드 검증 → 교차 감사 → 공통 법령 그래프·위키 매핑**까지 돌리는 방법을 정리한다.

---

## 1. 왜 선언적 가드(Plug-in Spec v2)인가

기존 v1 방식에서는 새 도메인 스키마를 추가할 때마다 `governance/citation_guard.py`에 파이썬 검증 함수를 수동으로 작성해야 했다.
**Auto-Ontology Plug-in Spec v2**부터는 스키마 JSON 안에 `guards` 블록과 `graph_mapping` 블록만 선언하면, `tag/schematag.py`·`governance/citation_guard.py`·`governance/graph.py`·`ontology-schema` CLI가 이를 자동 컴파일해 결정론적으로 검증하고 기존 공통 법령 그래프에 연결한다.

> **CLI 실행 안내**: `pip install -e .`를 실행했다면 `ontology-schema`, `ontology-ingest`, `ontology-digest` 명령을 바로 쓸 수 있고, 설치 없이도 `python3 -m governance.schema_cli` 등으로 동일하게 실행된다.

```
[내 스키마.json] (fields + evidence + guards + graph_mapping)
        │
        ├─① ontology-schema validate   : 구조·정규식·필드 참조 사전 점검 ($0)
        ├─② tag/schematag.py           : 모델 추출 + 선언적 guards 자동 재검증·에스컬레이션
        ├─③ ontology-schema check      : 실원문 대비 무비용($0) 선언적 가드·매핑 일괄 점검
        ├─④ audit/yesno.py             : (내장 4종 스키마용) 이종 모델 교차 감사 / 커스텀은 이종 모델 표본 교차검증
        ├─⑤ ontology-ingest / certify  : 인증 원장 적재 및 ACTIVE 승격
        └─⑥ ontology-schema map-graph  : 기존 공통 법령 그래프(unit_key / 법령명+조문) 자동 매핑
            + ontology-digest export-obsidian : 옵시디언 위키·지식 지도 내보내기
```

---

## 2. `guards` 블록 규격 요약 (6대 자동 검증·매핑 축)

| 축 | 키 이름 | 역할 |
|---|---|---|
| ① 필수 원문 서브쿼트·길이 | `required_subquotes`, `min_quote_chars`, `max_quote_chars`, `field_max_chars` | 핵심 값마다 주 인용 `q`와 별도로 원문에서 직접 복사한 세부 인용(**서브쿼트**, 예: `q_target`)을 의무화하고, `source_text`·`q` 내 원형 일치, 지지율(`support_need`), 값 칸이 비어 있는데 서브쿼트만 채워진 불일치(**고아 서브쿼트**, `forbid_orphan`), 인용 길이 상·하한을 기계 검증 |
| ② 금지 문맥·구간·상한 차단 | `forbid_quote_regex`, `forbid_section_headers`, `allowed_section_headers`, `max_items_per_unit` | 문의처·날짜·예산선언 등 비대상 상투어 차단, `[제목]`/`[문의처]`/`[결재란]` 같은 금지 섹션 단독 인용 차단, 단위당 과잉 추출 상한(`multi_override_regex` 지원) 강제 |
| ③ 극성·분류 정합성 | `label_polarity_rules` | 특정 라벨에 대해 필수 어미·단서(`require_regex`, `require_all_regex`), 금지 어미(`forbid_regex`, 이중부정 예외 `allow_if_regex`), 최종 결론절 범위(`scope: "final_clause"`), 라벨별 필수/금지 필드(`require_fields`, `forbid_fields`) 강제 |
| ④ 법적 의무·양태 보존 (`G_MODAL_LOCK`) | `modal_preservation_rules` | 원문 필드(`source_field`)에 법정 의무(`~하여야 함/해야 함`)가 있을 때 변환·대안 필드(`target_field`, 예: `suggested_rewrite`)가 임의 표현(`~하실 수 있습니다/하시면 됩니다`)으로 약화되지 않도록 결정론적으로 잠금(`allow_target_regex` 예외 및 `when` 조건 지원) |
| ⑤ 0원 문서 사전 차단 | `pre_gate` | API 호출 전 제목·도입부에서 비대상 장르(`title_block_regex`, `lead_block_regex`, `require_action_regex` 또는 `builtin`)를 무비용($0)으로 사전 차단해 `schematag.py` 호출 비용·노이즈 절감 |
| ⑥ 공통 법령 그래프 자동 매핑 | `graph_mapping` | 불변 조문 단위 키(`unit_key`, [KEY_SCHEMA_v1.0.md](../governance/docs/KEY_SCHEMA_v1.0.md) 참조), `법령명`+`조문번호` 필드, 인용 `q` 내 `「법령명」 제N조`·`법령명 제N조` 참조를 자동 추출해 근거 장부(`EvidenceLedger`) 및 `governance.graph`의 공통 법령 노드로 자동 연결 |

> **생성형 요약·제안 필드 예외**: 원문 복사 값이 아니라 모델이 새로 써 주는 개선안·요약 칸(예: `suggested_rewrite`)은 해당 필드 정의에 `"from_source": false`를 붙이면 원문 받침 검사(`field_support`)에서 오탐 없이 제외된다.

### `guards` 최소 예시

```json
"guards": {
  "spec_version": "2.0",
  "min_quote_chars": 12,
  "max_quote_chars": 180,
  "required_subquotes": {
    "target_group": {
      "field": "q_target",
      "required": true,
      "must_be_in_q": true,
      "min_chars": 2,
      "max_chars": 80,
      "support_need": 0.6,
      "forbid_orphan": true
    }
  },
  "forbid_section_headers": ["[문의처]", "[참고]"],
  "forbid_quote_regex": [
    {
      "pattern": "문의하시기\\s*바랍니다",
      "code": "decl_boilerplate_inquiry",
      "detail": "단순 문의 안내는 추출 대상이 아님"
    }
  ],
  "max_items_per_unit": 4,
  "label_polarity_rules": [
    {
      "label_field": "rule_type",
      "label": "지원대상",
      "target_field": "q",
      "scope": "final_clause",
      "require_regex": "지원|지급|대상",
      "forbid_regex": "제외한다|지원하지\\s*아니한다",
      "forbid_fields": ["duplicate_program"]
    }
  ],
  "graph_mapping": {
    "enabled": true,
    "law_name_fields": ["basis_law"],
    "article_fields": ["basis_article"],
    "extract_from_text_fields": ["q"],
    "relation": "ELIGIBILITY_RULE_OF",
    "node_kind": "subsidy_rule",
    "label_field": "rule_type"
  }
}
```

---

## 3. 5단계 실전 따라 하기 (코드 수정 0줄)

> `pip install -e .`를 실행했다면 `ontology-schema` 명령을 바로 쓸 수 있고, 설치 없이도 `python3 -m governance.schema_cli`로 동일하게 실행된다.

### 1단계: 스키마 생성 및 규격 검증 ($0)

```sh
# 스타터 템플릿 생성 (--with-sample을 붙이면 즉시 check 가능한 시범 rows/results JSONL도 함께 생성)
python3 -m governance.schema_cli init --name my_policy_v1 --title "우리 기관 정책 태깅" --out schemas/my_policy_v1.json --with-sample

# 문법·중복 키·ReDoS 안전성·정규식·필드/enum 참조 무결성 검증
python3 -m governance.schema_cli validate --schema schemas/my_policy_v1.json

# 시범 데이터로 무비용($0) end-to-end 즉시 확인
python3 -m governance.schema_cli check --schema schemas/my_policy_v1.json --rows schemas/my_policy_v1_rows.jsonl --results schemas/my_policy_v1_results.jsonl --strict

# 등록된 전체 스키마(내장 + schemas/examples + ONTOLOGY_SCHEMA_DIR) 목록 및 검증 성적표 확인
python3 -m governance.schema_cli list
python3 -m governance.schema_cli list --benchmarks
```

외부 폴더에 스키마를 두고 쓰고 싶다면 `ONTOLOGY_SCHEMA_DIR=/path/to/my_schemas` 환경변수를 지정하거나 `--schema /path/to/my_schema.json`으로 경로를 직접 넘기면 된다.

### 2단계: 태깅 실행 (`tag/schematag.py`)

> **키가 없다면** 이 단계를 건너뛰고, 1단계에서 함께 만들어진 시범 파일로 끝까지 해 볼 수 있다. 3단계부터 나오는 명령은 그 시범 파일(`schemas/my_policy_v1_rows.jsonl`, `schemas/my_policy_v1_results.jsonl`)을 쓰므로 그대로 붙여 넣으면 된다. 내 자료로 할 때는 `--rows my_rows.jsonl --results runs/my_policy/results.jsonl`로 바꾼다.

```sh
export UPSTAGE_API_KEY=...   # 또는 OG_API_KEY / OPENAI_API_KEY
python3 tag/schematag.py --schema schemas/my_policy_v1.json --rows my_rows.jsonl --out runs/my_policy --no-jev
```

- `schematag.py`는 스키마의 `guards` 블록을 자동 인식해 프롬프트 힌트에 반영하고, 추출 직후 `reverify()` 단계에서 선언적 가드를 자동 실행한다.
- 가드에 걸린 항목은 자동으로 에스컬레이션 모델로 재추출되거나 `reverify_fail`로 기각된다.

### 3단계: 무비용($0) 선언적 가드·매핑 일괄 검증 (`ontology-schema check`)

```sh
# 기대 결과: "passed_items": 2, "failed_items": 0
python3 -m governance.schema_cli check --schema schemas/my_policy_v1.json --rows schemas/my_policy_v1_rows.jsonl --results schemas/my_policy_v1_results.jsonl --ledger data/governance/ledger.jsonl --out runs/my_policy/guard_report.json --strict
```

- 외부 API 호출 없이($0) 스키마 적합성·원문 서브쿼트·금지 구간·극성 정합성·공통 법령 매핑 결과를 JSON 보고서로 출력한다.
- `--strict`를 붙이면 실패 항목이 1건이라도 있을 때 종료 코드 1을 반환하므로 CI 품질 관문으로 바로 쓸 수 있다.

### 4단계: 인증 원장 적재 → 사람 확인 → 승격 → 검색 ($0)

```sh
# 1) governance 인증 원장 변환 (ledger + tags + checks + view)
# schemas/ 및 schemas/examples/ 내 스키마는 자동 인식되며, 별도 외부 폴더일 때만 ONTOLOGY_SCHEMA_DIR=<폴더>를 붙인다.
# 기대 결과: "tags_emitted": 2, "mech_fail": 0(원문 대조 실패 0건), "audit_status": "not_measured"(감사를 하지 않아 오류율은 미측정)
python3 -m governance.ingest schematag --rows schemas/my_policy_v1_rows.jsonl --results schemas/my_policy_v1_results.jsonl --category my_policy_v1 --out-dir runs/my_policy_gov --run-status

# 2) 사람이 원문과 맞는지 확인한 항목을 인증한다(항목마다 한 번). --tag 값은 runs/my_policy_gov/tags.jsonl의 tag_id
# 기대 결과: '기록: … certify/reviewed'. 인용이 원문에 없으면 '인증이 적용되지 않습니다'라고 바로 알린다
python3 -m governance.certify add --cert runs/my_policy_gov/certifications.jsonl --ledger runs/my_policy_gov/ledger.jsonl --tags runs/my_policy_gov/tags.jsonl --tag 'my_policy_v1#CUSTOM:my-policy-v1:제1조@20261219#1' --level reviewed --decision certify --by 검토자이름

# 3) 상태표를 다시 만든다. 기대 결과: '태그 줄 2개: reviewed 1, draft 1'
python3 -m governance.certify status --cert runs/my_policy_gov/certifications.jsonl --ledger runs/my_policy_gov/ledger.jsonl --tags runs/my_policy_gov/tags.jsonl --out runs/my_policy_gov/view.jsonl

# 4) 승격한다. 기대 결과: '승격: runs/my_policy_gov/versions/<날짜_시각>'
python3 -m governance.certify promote --build runs/my_policy_gov --versions runs/my_policy_gov/versions

# 5) 방금 승격한 내 자료를 검색한다. 기대 결과: 첫 줄에 '[e1] 인증(사람 검토)'와 '시범 정책 지원 조례'
#    예시 조례 이름에 시·도가 없어 마지막 줄의 답변 가능 판정은 unanswerable로 나온다(바로 아래 설명)
python3 -m governance.serve search "무주택 청년 월세" --versions runs/my_policy_gov/versions
```

- 원장을 만든 직후에는 모든 항목이 `draft`라 승격되지 않는다. 2)와 3)을 건너뛰면 `promote`가 멈추고 이어서 칠 명령을 알려 준다. 인증하지 않은 항목은 승격한 뒤에도 `draft`로 남아 답변 근거로 쓰이지 않는다.
- 지자체 자료라면 자료명(`law`)에 시·도까지 적는다(예: `부산광역시 강서구 보행보조기 지원 지침`). 검색에서는 조례처럼 그 지역을 지정했을 때만 나오고, `강서구`처럼 여러 시·도에 있는 이름만 적으면 어느 지역에서도 나오지 않는다.

> **이종 모델 교차 감사 안내**: `audit/yesno.py`는 현재 내장 4종 스키마(`apply_duty`, `delegation`, `shared_docs`, `penalty`, 판정자 키는 [docs/JUDGES.md](JUDGES.md) 참조) 전용 질문표를 탑재하고 있다. 사용자 정의 스키마(`my_policy_v1`)는 3단계의 무비용 선언적 가드 검증(`ontology-schema check --strict`)을 통과한 뒤, 표본 100~150행을 추출 모델과 다른 계열 모델(예: Solar 추출 → DeepSeek Eco/Gemini 교차감사)로 점검해 진성 해로운 오류 `H ≤ 5%` 여부를 확인한다.

### 5단계: 공통 법령 그래프 매핑 및 옵시디언 위키 내보내기 ($0)

```sh
# 커스텀 스키마 태그 → 공통 법령 그래프(graph.jsonl) 자동 매핑
python3 -m governance.schema_cli map-graph --schema schemas/my_policy_v1.json --rows schemas/my_policy_v1_rows.jsonl --results schemas/my_policy_v1_results.jsonl --ledger data/governance/ledger.jsonl --out runs/my_policy_gov/mapped_graph.jsonl

# governance 통합 그래프 구축 (커스텀 스키마 graph_mapping 엣지 자동 포함)
python3 -m governance.graph build --governance runs/my_policy_gov --out-json runs/my_policy_gov/graph.json

# 옵시디언 지식 지도(위키) 내보내기. 기대 결과: runs/my_wiki 폴더에 노트가 생긴다
python3 -m governance.digest_loop export-obsidian --out runs/my_wiki --governance runs/my_policy_gov
```

---

## 4. 이종 도메인 시범 스키마 2종 바로 돌려 보기 ($0)

저장소 `schemas/examples/`에는 파이썬 검증 코드 없이 JSON 선언만으로 동작하는 시범 스키마 2종과 실원문 픽스처(`schemas/examples/fixtures/`)가 포함되어 있다.

### 시범 ① 공공 UX 라이팅 진단 (`schemas/examples/public_ux_writing_v1.json`)
- **대상**: 행정안전부 공공 UX 라이팅 지침 「행정정음」의 3대 원칙(`존중·공감` · `명확한 설명` · `완결된 행동 안내`) 및 6대 전환 기준(`명령·지시·음슴체`, `경고·처벌 최우선 배치`, `결과만 던지는 반려·기각`, `힘든 순간의 기계적 통보`, `공급자 한자어·약호·오타`, `원인 없는 오류·막연한 제한`) 기반 민원서식·안내문 진단.
- **선언적 가드 포인트**: `q_problem` 필수 서브쿼트, `[서식번호]`/`[결재란]`/`[제목]` 금지 구간 차단, 3대 원칙↔6대 기준 교차 정합 + 이미 친절한 표현(`~해 주세요`, 위로 문구 포함) 오탐 차단, `UX_ISSUE_ON_STATUTE` 법령 매핑.

```sh
python3 -m governance.schema_cli validate --schema schemas/examples/public_ux_writing_v1.json
python3 -m governance.schema_cli check --schema schemas/examples/public_ux_writing_v1.json --rows schemas/examples/fixtures/public_ux_writing_rows.jsonl --results schemas/examples/fixtures/public_ux_writing_results.jsonl --strict
python3 -m governance.schema_cli map-graph --schema schemas/examples/public_ux_writing_v1.json --rows schemas/examples/fixtures/public_ux_writing_rows.jsonl --results schemas/examples/fixtures/public_ux_writing_results.jsonl --out runs/demo_ux_graph.jsonl
```

### 시범 ② 보조금 자격·제외·중복수급 제한 (`schemas/examples/subsidy_eligibility_v1.json`)
- **대상**: 지자체·부처 보조금 조례·지침의 `지원대상` · `제외대상` · `중복수급 제한` 구조화.
- **선언적 가드 포인트**: `q_target` 필수 + `condition` 입력 시 `q_condition` 조건부 필수(`forbid_orphan: true`), `[문의처]`/`[신청방법]` 금지 구간 차단, `지원대상` 최종 결론절 부정어 차단 + `중복수급 제한` 시 `duplicate_program` 필수 강제, `ELIGIBILITY_RULE_OF` 법령 매핑.

```sh
python3 -m governance.schema_cli validate --schema schemas/examples/subsidy_eligibility_v1.json
python3 -m governance.schema_cli check --schema schemas/examples/subsidy_eligibility_v1.json --rows schemas/examples/fixtures/subsidy_eligibility_rows.jsonl --results schemas/examples/fixtures/subsidy_eligibility_results.jsonl --strict
python3 -m governance.schema_cli map-graph --schema schemas/examples/subsidy_eligibility_v1.json --rows schemas/examples/fixtures/subsidy_eligibility_rows.jsonl --results schemas/examples/fixtures/subsidy_eligibility_results.jsonl --out runs/demo_subsidy_graph.jsonl
```

---

## 5. 기존 하드코딩 스키마와의 호환성 및 안전 하드닝 규격

- 기존 내장 스키마(`apply_duty`, `delegation`, `penalty`, `g24.*`, `deadline_fee_appeal_v11`, `expc_holding_v20` 등)는 수정 없이 100% 기존 동작과 캐시 키를 유지한다.
- 새 스키마는 `guards` 블록만 선언하면 즉시 동작하며, 필요 시 기존 스키마에 `guards` 블록을 덧붙여 점진적으로 선언형으로 전환할 수도 있다.
- **ReDoS 및 정규식 안전 방어**: `guards` 내 모든 정규식은 컴파일 단계에서 정적 AST 검증을 거친다. 중첩 반복(`(a+)+`, `([가-힣]+)+`), 중복·겹치는 분기 반복(`(a|a)+`, `(.*|.+)+`), 백레퍼런스(`\1`), 과도한 반복 횟수(`>200`)·패턴 길이(`>1,000자`)는 `validate` 및 실행 시점에 즉시 차단된다.
- **유니코드 정규화(NFC) 및 특수 공백 방어**: macOS NFD 자모 분해 문자열, 비표준 공백(NBSP `\u00a0`, 전각 공백 `\u3000`), 제로폭 문자(`\u200b`, `\ufeff`)는 가드 평가 전에 자동으로 NFC·표준 공백으로 정규화되어 극성 가드·금지 정규식 우회나 오탐을 방지한다.
- **엄격한 스키마 사전 검증**: `ontology-schema validate`는 JSON 중복 키, `version`/`instructions` 누락, `evidence.field`와 `fields` 이름 충돌, 빈 서브쿼트 선언, `forbid_section_headers`↔`allowed_section_headers` 충돌, `label_polarity_rules`의 `enum` 오타를 실행 전에 한국어 오류 메시지로 즉시 안내한다.
- **`--strict` 행/항목 동시 실패 판정**: `ontology-schema check --strict`는 가드 실패 항목(`failed_items > 0`)뿐 아니라 원문 행 미매칭(`source_row_not_found`, `failed_rows > 0`)이나 비객체 항목(`invalid_item_type`), 항목이 없는 결과 행(`missing_items`, `not_run` 포함), 결과가 없는 원문 행(`result_row_missing`)이 1건이라도 있거나 결과 파일이 비어 있으면 종료 코드 1을 반환한다. 모델이 답했지만 기각된 행은 `rejected_rows`로 세어 보여 주기만 한다.
- **예약 필드 이름과 가드 키 오타**: `id`·`type`·`schema`·`grade`·`passed_guard`는 그래프 노드가 쓰는 이름이라 `fields`에 쓸 수 없다. `guards` 안의 모르는 키는 적용되지 않으므로 `validate`가 경고로 알린다.
- **떨어진 구간 인용**: `evidence.multi_span: true`를 선언한 스키마에서만 `schematag.py`가 ` / `로 이은 근거 인용을 구간별(각 4자 이상)로 원문과 대조한다. 선언하지 않으면 인용 전체가 연속된 원문이어야 한다.
