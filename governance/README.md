# 원문 검색·인용 검사·공식 답변 계층 (`governance/`)

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

외부 패키지 없이 **Python 3.11+ 표준 라이브러리(`sqlite3` FTS5 포함)**만으로 동작합니다. 중심은 원문 검색(`source_search.py`), 그 결과를 에이전트에 주는 MCP 서버와 인용 검사(`serve.py`), 기관이 넣는 공식 답변(`replies.py`)입니다. 실제 기관 답변은 들어 있지 않습니다. 아래에서 태그·기준본·그래프를 다루는 부분은 [선택 기능인 태그](../docs/TAG_PACK.md)용입니다.

> **용어·문서 안내**: 이 문서의 규칙 코드(`회-1`, `근-1~4`, `인-1~2`, `회-2`)는 [`docs/TAG_RULES.md`](docs/TAG_RULES.md)와 아래 원칙, 단위 키(`LAW:`/`ORDIN:`/`ADMRUL:`/`G24:`/`BOKJI:`/`ORDANNEX:`/`EXPC:`/`CGM:`/`PRESS:`)와 상태 사다리(`certified_g` > `reviewed` > `checked` > `contested` > `stale` > `overridden` > `draft`/`pending_agency_reply` > `rejected`/`out_of_scope`)는 [`docs/KEY_SCHEMA_v1.0.md`](docs/KEY_SCHEMA_v1.0.md)에 정의되어 있습니다. 내부 `로컬 승격 기준본(canonical)`은 저장소 검증 관문을 통과한 데이터 묶음이며, **법령의 법적 정본(관보·국가법령정보센터)이 아닙니다.**

## 핵심 설계 원칙

1. **소관부처 공식 회신 우선(`회-1`, `certified_g`)**: 법령 해설을 임의 추론하지 않고 기관이 직접 기록한 소관부처·지자체의 공식 답변(`tier_g`)이 있으면 그것을 최상위로 삼습니다(이 저장소에는 0건). 연속 부분 회신(`dispute` → `supplement`)은 시간순으로 누적 병합(fold)되며, 원문 인용(`source_cite`)과 기관 회신 근거(`agency_cite`, `ref: <답변 번호> | <답변 요지>`)를 분리 보존합니다.
2. **결정론적 기계 근거 대조(`근-1~4`) 및 칸 받침(`인-1~2`)**: 모든 추출 태그는 불변 단위 키(`LAW:<id>/제N조/제K항`, `G24:<id>/card` 등)의 원문과 정규화 문자열 대조를 통과해야 하며, 2음절 법률명사(`허가·인가·도로·근로·동의` 등) 보호 한국어 형태소 어간 분석으로 환각 인용을 차단합니다. 칸 받침은 `ontology-guard --check-fields`와 `ontology-ingest` 경로에서 검사하고, `canonical.py`의 `manifest`·`dualcert` 승격은 인용 대조와 스키마 규칙만 관문으로 쓰며 칸 받침은 건수로만 기록합니다(이 경로의 `checked`는 칸 값이 원문에 있다는 보증이 아님).
3. **100만 행 확장 대응 저메모리 아키텍처**: `certify.compute_status`는 $O(T+C)$ 사전 해시 조인으로 동작하며, `serve.FTSIndex`는 사전 빌드된 `index.db` 내 `view_docs`·`ledger_docs`·`graph_nodes`·`graph_edges` 테이블을 SQLite 인덱스로 직접 질의해 파이썬 3중 RAM 상주를 제거합니다.
4. **무중단 원자적 승격 및 핫리로드 안전성**: 외부 사이드카 락(`.<file>.lock`)과 크래시 불완전 줄 자동 격리(`.corrupt` + `ftruncate`), 스테이징 디렉토리 기반 `promote()`, 참조 카운팅 불변 스냅샷(`_IndexSnapshot`)으로 읽기·쓰기·핫리로드 경합을 원천 차단합니다.

---

## 모듈 구성

| 모듈 / CLI 엔트리포인트 | 역할 |
|---|---|
| **`source_search.py` (`ontology-source`)** | 법령·조례·행정규칙·기관 내규를 조문으로 나누어 SQLite 파일 하나로 색인(`build`)하고, 낱말 검색(`find`, 두 글자 조각 BM25)·정규식 전수 검색(`grep`, 전체 개수와 완료 여부 표시)·전문 읽기(`read`)를 제공. 법제처 공동활용 내려받기(`fetch`)만 네트워크를 씀 |
| `citation_guard.py` (`ontology-guard`) | 조문(`law_article`·`schematag` 행)·정부24 카드 근거 장부(`ledger.jsonl`) 발급, 법제처 MCP 응답 변환(`from-mcp`), 기계 근거 대조(`근-1~5`) 및 스키마 기반 칸 받침 검증(`--check-fields`). 값에 든 기간·금액·비율은 인용에 같은 수가 있어야 받침으로 보고(`1천만원`=`1,000만원`), 숫자 중간에서 자른 인용과 이력 표기가 아닌 말이 든 `[신설 …]`·`<개정 …>` 삽입은 `fail`, 문장 경계를 넘는 생략(`…`)은 `warn`(`근-5`)으로 처리합니다. `참고:`로 시작하는 항목(단서 누락, 짧은 인용, 대체된 단위 키)은 판정을 바꾸지 않습니다. |
| **`replies.py` (`ontology-replies`)** | 기관이 가진 공식 답변을 CSV·JSONL로 넣는 곳(`data/replies/`). 형식 확인(`check`)과 조문 연결. 지어낸 예시는 [`examples/replies_sample/`](../examples/replies_sample/README.md) |
| `ingest.py` (`ontology-ingest`) | `tag/schematag.py` 입출력(`rows.jsonl` + `results.jsonl`/`final_results.jsonl`) 및 `data/confirmed/` 확정 데이터를 `governance/` 원장 포맷으로 일괄 변환하는 공식 브리지 |
| `certify.py` (`ontology-certify`) | append-only 인증 장부(`certifications.jsonl`) 기록(`add` — `tags.jsonl` 태그 대상), 상태 계산(`status` → `view.jsonl`), 품질 관문 기반 원자적 `ACTIVE` 승격(`promote`) |
| `graph.py` (`ontology-graph`) | 3단계 신뢰도(`CERTIFIED` / `EXTRACTED` / `INFERRED`) 결정론적 그래프 구축, 문서별 위임·조건 스코핑(가짜 전역 허브 차단), SQLite 직접 질의 백엔드(`SQLiteGraphBackend`) 및 오프라인 Louvain/God Nodes 분석 |
| `schema_cli.py` (`ontology-schema`) | Auto-Ontology Plug-in Spec v2 통합 CLI: 파이썬 코드 수정 없이 사용자 정의 JSON 스키마(`guards` + `graph_mapping`) 목록·성적표 조회(`list`, `list --benchmarks`)·생성(`init`)·검증(`validate`)·무비용 실원문 대조(`check`)·공통 법령 그래프 매핑(`map-graph`) |
| `serve.py` (`ontology-serve`) | **MCP 서버**(`find_articles`·`grep_articles`·`read_articles`·`search_replies`·`check_citations`)와 기관이 넣은 답변 찾기(`replies`). 태그 기능용으로 4계층 카드 검색 + SQLite FTS5 하이브리드 검색 + 세션 격리 `[eN]`/`[iN]`/`[cN]` 발급 + 최신 스냅샷 재검증 `check_citations` + 27대 승격 기준본(Tier 2 규범 태그 24종 + Tier 3 2종 + Tier 4 1종) 및 사용자 커스텀 기준본 통합 조회(`search_4tier` · `search_interp` · `lookup_interp_by_law` · `canonical_status`) + 클린 환경 graceful fallback 읽기 전용 JSON-RPC 2.0 MCP 서버 |
| `expc_ingest.py` | 법제처 공식 법령해석례(`EXPC:`) 및 중앙부처 1차 해석(`CGM:`) 정규화·법령/조문 양방향 링크·SQLite FTS5(`expc_fts`/`expc_holdings`) 구축 — 규범층 `view.jsonl`과 완전 분리된 행정청 해석층(`interp`, `non_normative=True`) 전용 |
| `digest_loop.py` (`ontology-digest`) | 답변·분석→위키 환류 루프(`draft` 격리 → `citation_guard` 재대조 통과 시 `reviewed`/`certified_g` 승격, 보도자료 `PRESS` 차단) 및 거버넌스 `ACTIVE` 기준 옵시디언 위키 내보내기(`export-obsidian`) |
| `press_ingest.py` (선택적 플러그인) | 공공누리 보도자료(`PRESS:<id>/<loc>`) 비구속 보충 컨텍스트(`source_role="context_only"`, `non_binding=True`) 전용 격리 색인 — 코어 규범 판정·최단경로·`[eN]` 인용에서 완전 분리 |
| `canonical.py` | 사후 감사 통과 배치의 로컬 기준본 승격: 관문 필터(`mech=pass ∧ cite_missing=[]`) → `certify.promote()`(감사 요약 `harmful_rate` 관문) → `index.db` FTS5·그래프 적재 검증. 대용량 기준본은 `runs/canonical/<batch>/versions/`(git 미추적), 공개 저장소에는 건수·관문·해시만 담은 `data/governance/canonical_manifest.json` |

---

## 판정 기준 문서 (`governance/docs/`)

- **태그 판정 기준**: [`docs/TAG_RULES.md`](docs/TAG_RULES.md) — 조례 기한·수수료, 해석례 결론, 공동이용 서류, 민원기준, 별지서식의 경계 규칙과 감사 관문.
- **불변 키 규격**: [`docs/KEY_SCHEMA_v1.0.md`](docs/KEY_SCHEMA_v1.0.md).

---

## 핵심 JSONL 데이터 사전 (Data Dictionary)

### 1. `ledger.jsonl` — 정규화 원문 근거 장부
| 필드 | 타입 | 설명 |
|---|---|---|
| `eid` | `string` | 장부 내 고유 근거 번호 (`e1`, `e2`, ...) |
| `unit_key` | `string` | 불변 1차 단위 키 (`LAW:001592/제37조/제4항`, `ORDIN:9990001/제4조/본문`, `G24:999000000001/card`) |
| `human_key` | `string` | 사람이 읽기 쉬운 경로 키 (`식품위생법/제37조/제4항`, `G24:가상농가지원/card`) |
| `kind` / `src_type` | `string` | `law_article`(`LAW`), `ordin_article`(`ORDIN`), `admrul_article`(`ADMRUL`), `gov24_service`(`G24`), `bokjiro_service`(`BOKJI:C`/`BOKJI:L`), `ordin_annex`(`ORDANNEX`) |
| `doc` / `doc_id` | `string` | 문서 식별자 (`LAW:001592` / `001592`) |
| `law_name` / `article` / `unit` | `string` | 법령·서비스명, 조문 번호(`제37조`), 세부 위치(`제4항`, `제1항/제2호`, `card`, `조문전체`) |
| `effective` / `sha` | `string` | 시행·스냅숏 일자(`YYYY-MM-DD`) 및 정규화 원문 16자리 SHA-256 해시 |
| `section_shas` | `object?` | 정부24 카드 섹션별(`target`, `criteria`, `benefit`, `summary`, `apply_method` 등) 개별 해시 |
| `text` | `string` | PII 마스킹이 완료된 단위 원문 텍스트 |

### 2. `tags.jsonl` — 구조화 추출 후보·골드 태그
| 필드 | 타입 | 설명 |
|---|---|---|
| `tag_id` | `string` | 태그 식별자 (예: `delegation#37`, `apply_duty#LAW:000223:제9조@20260430#1`) |
| `identity` | `string` | 재추출에도 유지되는 3계층 불변 키 (`<category>::<unit_key>::<slot_key>`) |
| `category` | `string` | 스키마/카테고리명 (`apply_duty`, `delegation`, `g24.benefit` 또는 `schemas/*.json` 커스텀 스키마) |
| `unit_key` | `string` | 근거 장부 `ledger.jsonl`의 대상 단위 키 |
| `fields` | `object` | 스키마 정의에 따른 순수 온톨로지 구조화 값 |
| `cite` | `string` | 원문에서 복사한 근거 인용 구간 (복수 구간은 ` / `로 연결) |
| `value` / `cite_check` | `string` | 값 판정(`ok` / `wrong` / `out_of_scope` / `pending`) 및 인용 충분성(`sufficient` / `insufficient` / `pending`) |

### 3. `certifications.jsonl` — 외부 append-only 인증·회신 원장
| 필드 | 타입 | 설명 |
|---|---|---|
| `identity` / `tag_id` | `string` | 대상 불변 식별자 및 태그 ID |
| `decision` | `string` | `certify` \| `reject` \| `dispute` \| `supplement` \| `out_of_scope` \| `pending_agency_reply` |
| `level` | `string` | `tier_g`(소관부처 공식 회신, 최우선) \| `reviewed`(사람 검토자 판정) |
| `by` / `ref` | `string` | 회신 기관명·검토자명 및 공식 문서·민원 참조번호(기관이 쓰는 번호) |
| `agency_answer` | `string` | 소관부처 공식 회신 요지 |
| `agency_fields` | `object?` | `dispute`/`supplement` 시 기관 회신으로 정정·보충된 온톨로지 칸 값 |
| `value_hash` | `string` | 인증·기각 시점 `fields`의 정규화 해시 (`reject`는 해당 `value_hash`만 정밀 차단) |
| `unit_sha` / `watched_sha` | `string?` | 인증 시점 원문 해시 및 정부24 감시 섹션(실제 인용 섹션 포함) 결합 해시 |
| `answered_at` / `at` | `string` | 공식 회신 일시 및 장부 기록 일시 (ISO-8601) |
| `service_status` | `string?` | `discontinued`(`회-2`: 사업이 중단됨 → 원문 해시와 무관하게 `stale` 고정, 질의 원장 `status=stale`) |

### 4. `view.jsonl` — 서빙용 통합 상태 뷰 (`certify status` 산출물)
| 필드 | 타입 | 설명 |
|---|---|---|
| `state` | `string` | `certified_g` > `reviewed` > `checked` > `contested` > `stale` > `overridden` > `draft` / `pending_agency_reply` > `rejected` / `out_of_scope` |
| `certified` | `boolean` | `state in {"certified_g", "reviewed"}` 여부 |
| `cite` | `string` | 대표 서빙 인용 (`~회신` 골드는 `agency_cite` 우선, 일반 태그는 `source_cite`) |
| `source_cite` / `agency_cite` | `string` | 평가용 원문 인용(`source_cite`)과 서빙 1차 근거인 공식 회신(`agency_cite`, `ref: <답변 번호> \| <답변 요지>`) 분리 필드 |
| `mech` | `string?` | 기계 근거 대조 결과 (`pass` / `warn` / `fail`; `fail`이면 기존 인증도 `draft`로 보류) |
| `contested_values` | `array?` | 사람 검토자 간 충돌(`contested`) 시 양쪽 인증·기각 후보 `fields` 보존 목록 |

---

## 단계별 CLI 워크플로우 및 커스텀 스키마 확장

### 1. 신규 부처·도메인 커스텀 스키마 추가 (`schemas/<my_schema>.json`)
코드를 고치지 않고 `schemas/` 아래(또는 `ONTOLOGY_SCHEMA_DIR` 환경변수 경로)에 스키마 JSON만 추가하면 `citation_guard.field_support`, `ingest.compute_slot_key`, `certify` 감시 섹션, `graph` 기관 엣지가 모두 자동으로 연동됩니다.
- `"watched_sections": ["target", "benefit"]` → 정부24 카드 부분 개정 감지 섹션 지정
- `"slot_key": {"mode": "singleton"}` 또는 `{"mode": "indexed_enum", "field": "kind", "code_map": {...}}` → 불변 슬롯 키 규칙 지정
- `"graph": {"org_fields": ["authority"]}` → 그래프 `AGENCY:*` 및 `HANDLED_BY` 엣지 자동 추출

---

## 태그 기능: 4계층 카드 검색 (`serve.py`)

전체 파이프라인은 **Auto Ontology(`schemas/` · `schema_cli.py`) → Citation Guard(`citation_guard.py`) → LLM Wiki(`digest_loop.py`) → Graphify(`graph.py`) → AutoRAG 2.0 4계층 권위 서빙(`serve.py`)**으로 연결됩니다.

```text
Auto Ontology (schemas/*.json + guards v2)
  └─▶ Citation Guard (근-1~4 기계 인용 대조 + canonical.py 정본 승격)
        ├─▶ LLM Wiki (digest_loop.py 답변→위키 환류 · 옵시디언 내보내기)
        ├─▶ Graphify (graph.py 3단계 신뢰도 그래프 · God Nodes)
        └─▶ AutoRAG 2.0 4계층 서빙 (serve.py · 0-RAM SQLite FTS5 · 토큰 예산 팩트카드)
              ├─ Tier 1 [공식회신/법령규범] : certified_g(기관이 넣은 답변, 처음에는 0건) · reviewed · 법령 규범층 view/ledger ([eN])
              ├─ Tier 2 [검증태그정본]      : checked 통과 규범 태그 묶음(종류·건수는 canonical_manifest.json) + 커스텀 기준본 ([eN], 조례·지자체 지역 격리)
              ├─ Tier 3 [법제처해석]/[부처1차해석] : expc_holding_v20(6,854문서·7,620결론) + cgm_holding_v20(37개 부처 27,684문서·28,127결론) = 34,538문서·35,747결론 비규범 해석층 ([iN], 규범층 덮어쓰기 금지)
              └─ Tier 4 [비규범참고·보도자료]     : press_policy_meta(137,308건 · 기본 100% 숨김 · --include-context 별도 구획 [cN])
```

### 4계층 핵심 불변식 및 폴백 규칙
1. **권위 순서 불변식**: `results` 배열은 항상 `Tier 1 → Tier 2 → Tier 3`의 단조 증가 순서를 지키며, Tier 1 내부에서는 `certified_g > reviewed > checked > 원문` 순으로 정렬됩니다. Tier 2에서는 `draft`/`rejected`/`mech=fail` 행을 노출하지 않습니다.
2. **조례·지자체 지역 격리 불변식**: `ORDIN:*`, `ORDANNEX:*`, `BOKJI:L:*` 및 조례·지자체 스코프 항목은 `--region` / `region` 파라미터를 명시하지 않으면 100% 격리되며, 지정 시 광역·기초 행정구역이 일치하는 항목만 노출합니다(예: `부산 중구`와 `서울 중구` 교차 오염 차단; 전국 법률명 `주민조례발안에 관한 법률`은 오차단 없음).
3. **행정청 해석층(Tier 3) 비규범 격리**: 모든 `interp` 레코드는 `[법제처해석 Positive]`, `[법제처해석 Negative]`, `[법제처해석 Conditional]`(EXPC) 또는 `[부처1차해석 …]`(CGM, EXPC보다 낮은 `authority_rank`) 권위 딱지와 `non_normative=True`를 명시하고 `[iN]` 참조로 분리 발급되며, `check_citations`에서도 법령 규범층 `[eN]` 대체를 차단합니다.
4. **보도자료(Tier 4) 기본 100% 숨김**: 기본 검색에서는 `press_policy_meta` DB를 열지 않으며 `context_only`를 완전히 숨깁니다. `--include-context` / `include_context=True`를 명시했을 때만 `results` 밖의 별도 `context_only` 구획으로 `[cN]` 참조와 비구속 고지를 함께 반환합니다.
5. **저용량 모델용 초경량 팩트카드 & 토큰 예산 엄수**: 모든 4계층 응답은 `max_tokens`(기본 `1200`, 범위 `120~8000`) 안에서 `used_tokens <= max_tokens`를 수학적으로 보장하며, 예산 부족 시 하위 계층부터 절삭해 Tier 1 우선권을 보호합니다.
6. **클린 클론 Graceful Fallback & 사용자 커스텀 정본 자동 적재**: `runs/canonical/`이 없는 신규 클론 환경에서는 오류 없이 `canonical_status.mode="fallback_base_only"`로 전환되어 기본 예시 장부(`data/governance/versions/ACTIVE`)만으로 동작합니다. `runs/canonical/<custom>/versions/ACTIVE`에 승격한 사용자 정본이나 `--canonical-dir <경로>`로 넘긴 폴더는 매니페스트 등록 없이도 자동 감지·서빙됩니다.

### 2. 검증 및 서빙 실행
```sh
# 전체 회귀 테스트 및 기계 인용 가드 자체 시험
pytest -q
python3 -m governance.citation_guard --self-test

# 공개 위생 점검(워킹트리 + data/ PII + Git 커밋 히스토리 전수 검사)
bash tools/check_public.sh --history

# AutoRAG 2.0 4계층 CLI 조회 (27대 정본 + 커스텀 정본 자동 감지, 클린 환경 자동 폴백)
python3 -m governance.serve canonical-status
python3 -m governance.serve search "영업정지 과태료 감경"
python3 -m governance.serve search "신청서 성명 주소 첨부 서류" --region "충남 천안시"
python3 -m governance.serve search "소상공인 지원 사업" --include-context --max-tokens 900
python3 -m governance.serve query "영업정지 과태료 감경" --canonical-dir runs/my_custom_canonical
python3 -m governance.serve interp --law-key "LAW:001823/제2조"

# 읽기 전용 MCP 서버 실행 (원문 검색 · 기관 답변 · 인용 검사, 태그 도구 포함)
python3 -m governance.serve mcp --versions data/governance/versions --include-repo-data
```
