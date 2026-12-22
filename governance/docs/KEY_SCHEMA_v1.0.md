# 안정 원천 식별자(Stable Source Identifier) 스펙 v1.0 (동결본)

- 작성·동결일: 2026-12-14 · Seo
- 성격: 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
- 연계 문서: [`TAG_RULES.md`](TAG_RULES.md)

## 1. 설계 5대 원칙

1. **불변 공식 ID 1차 키 + 표시명 별칭 분리**: 기계 매칭 1차 키(`unit_key`)는 법제처·정부24 불변 공식 ID(`law_id`, `ordin_id`, `rule_id`, `service_id`)를 사용하며, 법령명·조례명 기반 키는 `human_key`로 병기한다.
2. **식별자 vs 버전(시행판) 분리**: 개정마다 바뀌는 `mst`, `effective_date`, 공포번호는 `unit_key`에 넣지 않고 메타데이터와 `unit_sha`(정규화 원문 SHA-256 16자)에 분리한다.
3. **LLM 출력 순번(`/1`) 폐기**: 1:1 카테고리(정부24 셀)는 `_`, 1:N 카테고리(법령 의무·위임·벌칙)는 원문 문장 순번 + 정규화 코드 기반 결정적 `slot_key`를 사용한다.
4. **3계층 분리**: 원천 단위(`ledger.jsonl`) – 태그/주장(`tags.jsonl` / `view.jsonl`) – 질의 원장(선택, `inquiries.jsonl`) 및 인증 장부(`certifications.jsonl`)를 외래키로 연결한다.
5. **JSONL/SQLite 단일 진실 원천(SSOT)**: 마크다운 중간 저장 없이 JSONL과 SQLite FTS5 읽기 전용 서빙 계층으로 직결한다.

## 2. 3계층 식별자 구조

```text
[Layer 1: 원문 단위 장부 (ledger.jsonl)]
  PK: unit_key    = <SRC>:<doc_id>/<loc>
      - LAW:<law_id>/<조>[/본문 | /제<n>항 | /제<n>항/제<k>호 | /제<n>호 | /<가>목 | /부칙@<일>/<조>]
      - ORDIN:<ordin_id>/<loc>
      - ADMRUL:<rule_id>/<loc | sec:<번호경로> | para:<해시6자>>
      - G24:<service_id>/<section | card>  (section_shas, watched_sections 포함)
      - BOKJI:C:<service_id>/<loc>         (중앙부처 복지로 복지사업)
      - BOKJI:L:<service_id>/<loc>         (지자체 복지로 복지사업 · 지역 격리 대상)
      - ORDANNEX:<annex_id>/<loc>          (자치법규 별지서식 · 지역 격리 대상)
  Alias: human_key (예: 식품위생법/제37조/제3항, 대전광역시:대전광역시_농업·농촌.../제4조)
  Version: mst, effective_date, sha (unit_sha)

[Non-Binding Context Layer (v1.1 확장 · 비구속 보충 컨텍스트 전용)]
  PK: unit_key    = PRESS:<news_item_id>/<loc>
      - loc       : meta | body | para:<해시6자>
      - 고정 속성 : source_role = "context_only", non_binding = True
      - 격리 원칙 : Layer 1 규범 대조(근-1~4)·Layer 2 태그·Layer 3 인증(회-1) 투입 금지

[Layer 2: 온톨로지 태그/주장 (tags.jsonl → view.jsonl)]
  PK: identity    = <category>::<unit_key>::<slot_key>
      - 1:1 정부24 셀: slot_key = "_"
        예) g24.benefit::G24:999000000003/card::_
      - 1:N 법령 셀(apply_duty / delegation / penalty):
        slot_key = S<문장순번>.<code_norm>[@<원문오프셋순번>]
        예) apply_duty::LAW:009353/제6조/제1항::S1.신청임의
      - 기관에 물은 질의 슬롯(선택):
        slot_key = INQ-<번호>

[Layer 3: 질의 원장(선택) & 인증 장부]
  inquiries.jsonl      (PK: inq_id, status: pending_agency_reply | answered | stale)
  certifications.jsonl (append-only, FK: identity, unit_key, ref -> inq_id)
      - decision: certify | reject | dispute | supplement | out_of_scope | pending_agency_reply
      - level:    reviewed | tier_g
```

## 3. `slot_key` 정규화 코드표

- `apply_duty.kind_code`: `신고의무`, `신청의무`, `신청임의`, `제출보고`, `통지`, `납부반납`, `기타`
- `delegation.to_code`: `대통령령`, `총리령부령`, `총리령`, `부령`, `조례`, `규칙`, `고시훈령`, `행정규칙`, `기타`
- `penalty.penalty_code`: `징역금고`, `벌금`, `형벌`, `과태료`, `과징금`, `영업정지취소`, `행정처분`, `시정명령`, `기타`
- 정부24 감시 섹션(`watched_sections`):
  - `g24.benefit`: `["benefit", "benefit_type"]`
  - `g24.cond.groups`: `["target", "criteria"]`
  - `g24.cond.recipient`: `["target", "criteria", "benefit"]`

## 4. 상태 사다리 및 `pending_agency_reply` 운용 규칙

| 상태(`state`) | `RANK` | `certified` | 서빙 노출 | 의미 |
|---|---|---|---|---|
| `certified_g` | 7 | `True` | 최우선 (1.50x) | 소관부처 공식 회신(`tier_g`) 확정 (`회-1`) |
| `reviewed` | 6 | `True` | 우선 (1.35x) | 사람 검토 확정  |
| `checked` | 5 | `False` | 일반 (1.15x) | 기계 근거 대조 + 감사 통과 |
| `contested` | 4 | `False` | 조건부 (1.00x) | 판정자 충돌(양쪽 보존) |
| `stale` | 3 | `False` | 경고 (0.85x) | 원문 개정 또는 근거 단위 삭제 |
| `overridden` | 2 | `False` | **차단 (대응 `~회신` 자동 승격)** | `회-1`에 의해 밀린 원문 판정(`EXCLUDED_STATES`로 기본 색인·서빙 제외, 대응 `certified_g` 회신 줄만 노출) |
| `draft` | 1 | `False` | 초안 (0.75x) | 미검증 초안 |
| `pending_agency_reply` | 1 | `False` | 회신대기 (0.70x) | 기관 답변을 기다리는 상태 |
| `rejected` | 0 | `False` | **완전 차단** | 기각(원문 개정 시에도 `stale` 승격 금지) |
| `out_of_scope` | 0 | `False` | **완전 차단** | 범위 밖(`범-1~5`, `받-6`) |

## 5. 확장 규격 (v1.1): 비구속 보충 컨텍스트 계층 (`PRESS`)

보도자료(`gov-press-md`)는 정책 배경·추진 경위를 설명하는 **비구속 참고 자료**이며, 법령 원문(`EXTRACTED`)이나 소관부처 공식 회신(`CERTIFIED`)을 대체·덮어쓸 수 없다.

### 5-1. `PRESS` 불변 키 규격
```text
PRESS:<news_item_id>/<loc>
  - doc_id      : 정책브리핑 공식 숫자 news_item_id (예: 156762776)
  - loc         : meta | body | para:<해시6자>
  - human_key   : <정규화부처>/<YYYY-MM-DD>/<제목슬러그>
  - 필수 메타   : pub_date(ISO YYYY-MM-DD), raw_ministry, norm_agency, agencies,
                  original_url, is_stub(bool), source_role("context_only"), non_binding(True)
```

### 5-2. 비구속 격리(`context_only`, `non_binding=True`) 5대 규칙
1. **기계 근거 대조(`근-1~4`) 격리**: `EvidenceLedger`는 `PRESS:`·`source_role="context_only"`·`non_binding=True` 행을 구속력 있는 원문 검색 대상(`rows`·`by_key`·`locate()`)에서 완전히 배제한다.
2. **Layer 2/3(태그·인증·민원) 투입 금지**: `PRESS:` 단위는 `certify.py`의 `reviewed`/`tier_g` 인증·`회-1` 골드 생성 대상이 될 수 없다.
3. **SQLite FTS5 테이블 격리**: 구속력 있는 `tags_fts`·`units_fts`와 분리된 전용 `press_docs`(`CHECK(source_role='context_only' AND non_binding=1)`)·`press_fts` 테이블에만 색인한다.
4. **서빙·판정 격리**: `serve.py`의 `search` 구속 결과·`check_answerable` 답변 가능 판정·`check_citations` 근거 ID(`[eN]`) 검증에서 `PRESS`를 완전히 제외하며, 보충 컨텍스트 전용 도구(`search_press_context`, `get_press_context`) 또는 분리 필드로만 노출한다.
5. **그래프 선택적 투영(Selective Projection)**: 전체 보도자료를 `graph_nodes`에 무차별 적재하지 않고, 기존 `LAW`/`ORDIN`/`ADMRUL`/`G24` 노드와 법령·제도 매칭이 성립하는 비(非)스텁 보도자료만 `kind="press"` 노드 + `INFERRED` 엣지(`EXPLAINS`, `ANNOUNCES`, 부처 화이트리스트 통과 시 `PUBLISHED_BY`)로 연결한다. `DEFAULT_GOD_NODE_KINDS`에서 `press`를 제외하고, 최단 경로 탐색의 중간 교량으로도 사용하지 않는다.

## 6. 확장 규격 (v1.2): 공식 유권해석 근거 계층 (`EXPC` / `CGM`)

법제처 법령해석례(`expc`)와 중앙행정기관 1차 유권해석(`cgm_expc`)은 최종 사용자에게 그대로 서빙하기 위한 원문이 아니라, **태깅·감사의 판단 기준(규칙책·골드 기준점)을 확정·교정하고 현장 혼선 조문을 식별하기 위한 공식 유권해석 근거층(`source_role = "official_interpretation"`)**이다.

### 6-1. 불변 키 및 권위 등급(Authority Tier) 분리
```text
[Official Interpretation Layer (v1.2 확장 · 공식 유권해석 근거층)]
  1) 법제처 법령해석례 (정부 최종 유권해석 · authority_rank = 2)
     PK: doc_key      = EXPC:<serial_no>                (예: EXPC:344117)
     kind / src_type  = expc / EXPC
     source_layer     = official_expc
     authority_tier   = moleg_expc
     source_role      = official_interpretation

  2) 중앙부처 1차 유권해석 (소관 중앙행정기관 37개 · authority_rank = 1)
     PK: doc_key      = CGM:<target>:<serial_no>        (예: CGM:moelCgmExpc:12345)
     kind / src_type  = cgm_expc / CGM
     source_layer     = ministry_cgm_expc
     authority_tier   = ministry_cgm
     source_role      = official_interpretation
```

### 6-2. 계층 격리 및 양방향 그래프(`LAW ↔ EXPC/CGM`) 4대 규칙
1. **Layer 1 원문 대조(`근-1~4`) 분리**: `EvidenceLedger`는 `EXPC:`·`CGM:`·`source_role="official_interpretation"` 행을 primary 법령 원문 검색 대상(`rows`)과 분리(`official_interp_rows`)하여 조문 인용 대조 오염을 막는다.
2. **비구속 보도자료(`PRESS`)와의 명확한 구분**: `EXPC`/`CGM`은 `context_only`·`non_binding=True`인 보도자료와 달리 행정부 공식 유권해석이며, `moleg_expc`(rank 2) > `ministry_cgm`(rank 1)의 권위 위계를 명시한다. 단, 개별 사안 소관부처 공식 회신(`tier_g`, `회-1`)이나 법원 판결을 대체하지 않는다.
3. **양방향 참조 엣지 (`LAW ↔ EXPC/CGM`)**: 정규화된 법령·조문 인용(`related_laws` · 꺾쇠 인용 · 문서 내 약칭/같은 법 추적 · 카탈로그 트라이)을 통해 정방향 `INTERPRETS_ARTICLE` / `INTERPRETS_LAW`와 역방향 `HAS_INTERPRETATION` 엣지를 함께 생성하고, 발행 기관은 `ISSUED_BY`로 `AGENCY:<기관명>`에 연결한다.
4. **규범 그래프 비왜곡(Annotation Layer)**: `annotation_layer = True`로 표기해 기존 규범 노드의 기본 `degree`·`w_degree` 및 Louvain 커뮤니티 모듈러리티를 왜곡하지 않으며, 현장 혼선 조문 랭킹은 전용 `interpretation_god_nodes()` 및 `expc_god_nodes` 분석기로 별도 산출한다.
