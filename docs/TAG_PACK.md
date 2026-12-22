# 태그 묶음 안내 (선택)

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

키트의 중심은 [README](../README.md)의 원문 검색이다. 이 문서는 조문에서 값을 뽑아 표로 정리하는 **태그** 기능을 쓰는 사람만 보면 된다.

- 전국 조문 시험에서 태그가 찾기에 꼭 필요하다는 근거는 얻지 못했다(결과와 한계는 README). 그래서 찾기를 위한 태깅은 멈췄다.
- 이미 만든 태그는 벌칙·정의·서류처럼 정해진 값을 표로 펼쳐 볼 때 쓸 수 있다. 이 쓰임의 효과는 재지 않았다.
- 만들어 둔 큰 태그 자료는 이 저장소에 **들어 있지 않다.** 이 문서의 명령은 함께 든 작은 예시로 돌아간다. 태그 자료가 없어도 원문 검색, 내규 점검표, 인용 검사, 내규 넣기는 그대로 된다.

> **용어 주의 (`로컬 승격 기준본(canonical)` ≠ `법적 정본`)**: 이 문서에서 `승격 기준본(canonical)`·`기준 DB`는 저장소 내부 검증 관문을 통과한 데이터 묶음을 뜻한다. **법령의 법적 정본은 관보 및 국가법령정보센터 원문이며, 이 저장소의 결과는 법적 효력이 없다.**

## 무엇을 하나

1. **원문 글자 대조 가드 (`Citation Guard`)**: 스키마 JSON 하나만 바꿔 끼우면 공개 법령·자치법규·행정규칙·정부24·해석례·보도자료에서 칸 값을 뽑고, **모든 값에 원문 인용 `q`(및 세부 서브쿼트)를 강제해 코드가 글자 단위로 대조**한다. 일치하지 않거나 단서(`다만,`)를 누락하면 자동으로 강등·차단한다.
2. **비노출 교차감사 관문 (`H ≤ 5%`)**: 개발 표본을 제외한 비노출 표본에서 이종 모델 교차감사를 돌려 **진성 해로운 오류율 `H ≤ 5%`**를 통과한 배치만 승격 기준본(`canonical`)으로 올린다.
3. **4계층 권위 서빙 (`AutoRAG 2.0` + `MCP`)**: **Tier 1(기관 공식 답변·법령 규범) → Tier 2(검증 태그 기준본, 지자체 지역 격리) → Tier 3(법제처 해석례, 비규범 분리) → Tier 4(보도자료, 기본 100% 숨김)** 순서로 토큰 예산 안에 초경량 팩트카드를 제공하며, AI 도우미 연결 표준인 **MCP(Model Context Protocol)** 서버로 바로 연동된다.

<details>
<summary>등급·상태 용어 한눈에 보기 (v1 추출 등급 vs v3 거버넌스 상태)</summary>

| 구분 | 값 | 뜻 |
|---|---|---|
| **v1 추출 등급** (`tag/schematag.py`) | `채택(adopted)` · `후보(candidate)` · `기각(rejected)` · `추출 없음` | 개별 태깅 실행 결과의 기계 대조·일치 점수 등급 (`data/confirmed`는 관문 통과 확정, `data/candidate`는 미검증 후보) |
| **v3 인증 상태** (`governance/`) | `certified_g` · `reviewed` · `checked` · `draft` · `overridden` · `stale` · `rejected` | 인증 원장 상태 사다리: `certified_g`(소관부처 공식 회신 확인 최우선) > `reviewed`(사람 검토 인증) > `checked`(기계 대조·감사 통과) > `draft`(미검증 초안, 서빙 제외) / `overridden`(공식 회신으로 대체된 구판정, 서빙 차단) · `stale`(원문 개정) · `rejected`(기각, 서빙 차단) |
| **핵심 약어** | `EXPC` · `CGM` · `BOKJI` · `ORDANNEX` · `God Nodes` · `Jev` | `EXPC`: 법제처 법령해석례 / `CGM`: 중앙부처 1차 유권해석 / `BOKJI`: 복지로 복지사업(`C` 중앙·`L` 지자체) / `ORDANNEX`: 자치법규 별지서식 / `God Nodes`: 그래프에서 연결이 가장 집중된 핵심 허브 조문·기관 / `Jev`: 선택적 외부 일치 점수기(최근 8개 도메인은 `Jev=0`으로 운영) |

</details>

## 바로 해 보기

```sh
# 기대 결과: 맨 앞에 식품위생법 제39조의 영업 승계 신고 카드(예시 장부에서 나온 태그)
python3 -m governance.serve search "영업자 지위 승계 신고 기한"
# 기대 결과: 막 내려받은 PC에서는 "mode": "fallback_base_only"
python3 -m governance.serve canonical-status
# 기대 결과: 12개 스키마의 성적표, 이어서 "failed_items": 0
python3 -m governance.schema_cli list --benchmarks
python3 -m governance.schema_cli check --schema schemas/public_ux_writing_v2.json --rows schemas/examples/fixtures/public_ux_writing_v2_rows.jsonl --results schemas/examples/fixtures/public_ux_writing_v2_results.jsonl --strict
```

위 명령은 기본 예시 장부만 쓰므로 Tier 2·3은 비어 있다. 함께 들어 있는 작은 예시 정본([`examples/sample_canonical/`](../examples/sample_canonical/README.md): 법령·조례·법제처 해석례 일부)을 붙이면 4계층을 모두 써 볼 수 있다.

```sh
# 기대 결과: Tier 2에 식품위생법 시행령의 영업정지 감경 기준과 과태료, Tier 3에 법제처 해석례
python3 -m governance.serve --canonical-root examples/sample_canonical search "식품위생법 영업정지 과태료"
# 기대 결과: 태백시 공유재산 관리 조례의 납부 기한. --region을 빼면 이 조례는 나오지 않는다
python3 -m governance.serve --canonical-root examples/sample_canonical search "공유재산 사용료 납부 기한" --region "강원 태백시"
# 기대 결과: results에 법제처 해석례 1건 이상(정본을 붙이지 않으면 빈 목록이 정상)
python3 -m governance.serve --canonical-root examples/sample_canonical interp --law-key "LAW:001805/제37조"
```

## 전체 아키텍처 (Auto Ontology → Citation Guard → LLM Wiki → Graphify → AutoRAG 2.0)

외부 PyPI 패키지 의존성 없이 Python 3.11+ 표준 라이브러리(`sqlite3` FTS5 포함)만으로 5단계 파이프라인을 통합한다. 원문 근거 대조 + 초경량 팩트카드(토큰 예산 엄수) 서빙을 통해 국산·저용량 모델(Solar 등)만으로도 고품질 공공행정 답변이 나오도록 설계했다.

```text
[1. Auto Ontology]        [2. Citation Guard]      [3. LLM Wiki]            [4. Graphify]             [5. AutoRAG 2.0 4계층 서빙]
schemas/*.json (v2)  ──▶  원문 글자 대조(근-1~4) ──▶ 답변→위키 환류(digest) ──▶ 3단계 신뢰도 그래프 ──▶   Tier 1 [공식회신/법령규범]
ontology-schema           선언적 가드·교차 감사       옵시디언 내보내기          CERTIFIED/EXTRACTED       Tier 2 [검증태그정본] (지역 격리)
(커스텀 스키마 플러그인)    기준본 승격(canonical)      (draft 격리·승격)          INFERRED · God Nodes      Tier 3 [법제처해석 Pos/Neg/Cond]
                                                                                                       Tier 4 [보도자료] (기본 100% 숨김)
```

### AutoRAG 2.0 4계층 권위 서빙 (`governance/serve.py`)

> 대용량 로컬 승격 기준본(`runs/canonical/`, 27종)은 git에 포함되지 않는다. 신규 클론 환경에서는 기본 예시 장부(`data/governance/versions/ACTIVE`)만으로 오류 없이 자동 폴백한다.

| 권위 계층 | 권위 딱지 | 원천 (로컬 27대 승격 기준본 + 커스텀 기준본) | 핵심 불변식 |
|---|---|---|---|
| **Tier 1** 인증 규범·공식 회신 | `[공식회신/법령규범]` | `data/governance/`의 예시 장부(음식점 관련 법령 조문과 태그) · 기관이 `certify`로 직접 넣은 공식 답변(`certified_g`, 처음에는 0건) · 사람 검토(`reviewed`) | 최상위 우선순위 · `[eN]` 근거 발급 · `rejected`/`overridden` 차단 |
| **Tier 2** 검증 태그 기준본 | `[검증태그정본]` | 작성자 PC의 규범 태그 묶음(종류와 건수는 `data/governance/canonical_manifest.json`, 내려받은 키트에는 없음) + **사용자 커스텀 승격 기준본** | `checked` 이상만 노출(`draft` 차단) · **조례/지자체(`ORDIN`/`ORDANNEX`/`BOKJI:L`)는 `--region` 지정 시 일치 지역만 노출(지역 격리)** |
| **Tier 3** 행정청 해석층 | `[법제처해석 …]` / `[부처1차해석 …]` | `expc_holding_v20` (법제처 유권해석 6,854문서 · 7,620결론) + `cgm_holding_v20` (부처 1차 해석 37개 부처 27,684문서 · 28,127결론, `[부처1차해석]` 배지) = 34,538문서 · 35,747결론 | `non_normative=true` · `[iN]` 분리 발급 · **법령 규범층 덮어쓰기 금지** |
| **Tier 4** 비규범 참고층 | `[비규범참고·보도자료]` | `press_policy_meta` (보도자료 137,308건, `context_only`) | **기본 검색 100% 숨김** · 명시적 `--include-context` / `include_context=true` 시에만 별도 `context_only` 구획 노출(`[cN]`) |

- **태그의 쓰임과 한계**: 태그는 조문에서 뽑아 표로 정리한 값이다. 답의 근거는 원문이고, 찾기는 원문 검색으로 한다. 빠진 태그가 많으므로 태그가 없다고 해서 "그런 규정이 없다"고 판단하면 안 된다.
- **초경량 팩트카드 & 토큰 예산 엄수**: 모든 4계층 응답은 `max_tokens`(기본 `1200`, `--max-tokens` 조정) 안에서 Tier 1 → Tier 2 → Tier 3 → (선택) Tier 4 순으로 직렬화 토큰 상한을 강제한다.
- **클린 오픈소스 클론 Graceful Fallback**: 대용량 기준본 DB(`runs/canonical/`)는 git에 포함하지 않으며(`data/governance/canonical_manifest.json`에 건수·관문·해시만 기록), `runs/canonical/`이 없는 신규 클론 환경에서도 오류 없이 기본 예시 장부(`data/governance/versions/ACTIVE`)만으로 자동 폴백한다.

## 5분 만에 LLM 태깅 돌려 보기 (`examples/quickstart/`)
음식점 창업·운영에 걸리는 218조문(`examples/restaurant_full_rows.jsonl`)을 **API 키 하나**로 태깅한다. 모델 호출 어댑터(레인, `tag/lanes.py`)는 OpenGateway(`OG_API_KEY`, 다중 모델 게이트웨이), Upstage Solar(`UPSTAGE_API_KEY`), 또는 OpenAI 호환 엔드포인트(`OPENAI_API_KEY` + `OPENAI_BASE_URL`)를 지원한다.

```sh
export OG_API_KEY=...                      # OpenGateway 키 하나 (DeepSeek V4.1 Flash eco)
# 또는 Upstage Solar / OpenAI 호환 키 하나:
# export UPSTAGE_API_KEY=...
# export OPENAI_API_KEY=... OPENAI_BASE_URL=https://.../v1 OPENAI_MODEL=<모델>
bash examples/quickstart/run.sh            # 결과: runs/quickstart/{results.jsonl,summary.json}
```

- **예상 비용**: OpenGateway eco 기준 약 **$0.03** (1판 재현 실행 실측 $0.027, 30회 호출). OpenAI 호환 모델은 그 모델 단가를 따른다.
- **예상 시간**: 약 **3~7분** (재현 실행 403초는 선택적 외부 일치 점수기 Jev 162회 포함; 키 하나 모드는 Jev를 건너뛰어 더 짧다).
- 키 하나 모드(`--no-jev`)는 일치 점수를 매기지 않으므로 뽑힌 항목은 모두 **후보**다. 채택 등급까지 보려면 선택적 `JEV_API_KEY`를 더하고 `--no-jev` 없이 돌린다(최근 v2 도메인 8종은 `Jev=0` + 결정론 가드·이종 모델 교차감사만으로 운영).
- 기대 출력 일부(1판 재현 실행, `examples/restaurant_repro/`): 218행 중 항목이 나온 조문 83, 나머지는 추출 없음. 항목 하나는 이렇게 생겼다.

```json
{"id": "LAW:001805:제39조@20261008", "law": "식품위생법", "art": "제39조",
 "items": [{"kind": "기타", "stage": "변경·폐업", "fit": "음식점 직접",
   "authority": "식품의약품안전처장 또는 특별자치시장·특별자치도지사·시장·군수·구청장",
   "what": "승계 사실 1개월 내 신고",
   "q": "제1항 또는 제2항에 따라 그 영업자의 지위를 승계한 자는 총리령으로 정하는 바에 따라 1개월 이내에 그 사실을 …에게 신고하여야 한다."}]}
```

## 5분 End-to-End 파이프라인 (스키마 → 태깅 → 인용 대조 → 확인 기록 → ACTIVE 승격 → MCP 서빙)
외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리(`sqlite3` FTS5 포함)만으로 전체 생명주기가 연결된다(`pip install -e .` 설치 시 `ontology-schema`, `ontology-guard`, `ontology-ingest`, `ontology-certify`, `ontology-serve`, `ontology-graph`, `ontology-digest` CLI도 바로 쓸 수 있다). 커스텀 도메인 스키마(`guards` 선언) 제작·검증·매핑은 [CUSTOM_SCHEMA_GUIDE.md](CUSTOM_SCHEMA_GUIDE.md) 참조.

```sh
# 1) 스키마 기반 LLM 추출 (키 하나 모드 --no-jev; 채택 등급+yesno 감사까지 돌리려면 JEV_API_KEY·AUDIT_JUDGE 추가)
export OG_API_KEY=...
python3 tag/schematag.py --schema schemas/apply_duty_v03.json --rows examples/restaurant_full_rows.jsonl --out runs/apply_duty --no-jev
# (선택: JEV_API_KEY로 채택 등급을 만든 뒤 이종 모델 예/아니오 감사를 돌릴 때)
# AUDIT_JUDGE=gemini GEMINI_API_KEY=... python3 audit/yesno.py --schema apply_duty --rows examples/restaurant_full_rows.jsonl --run runs/apply_duty

# 모델 키가 없으면 1)을 건너뛰고, 2)에서 --results examples/restaurant_repro/results.jsonl --category restaurant 로 바꿔
# 저장소에 든 태깅 결과로 끝까지 해 볼 수 있다.

# 2) schematag 결과를 독립 작업 폴더(build_gov)의 governance 원장(ledger + tags + checks + view)으로 변환
#    (yesno.py를 실행했다면 --results runs/apply_duty/final_results.jsonl 지정)
python3 -m governance.ingest schematag --rows examples/restaurant_full_rows.jsonl --results runs/apply_duty/results.jsonl --category apply_duty --out-dir build_gov --run-status

# 3) (예시) 소관부처 공식 회신(tier_g) 또는 사람 검토(reviewed) 반영 후 상태 표(view.jsonl) 갱신
#    --tag 값에는 build_gov/tags.jsonl에 생성된 실제 tag_id를 넣는다.
python3 -m governance.certify add --cert build_gov/certifications.jsonl --ledger build_gov/ledger.jsonl --tags build_gov/tags.jsonl --tag <실제_tag_id> --level reviewed --decision certify --by 검토자이름
python3 -m governance.certify status --cert build_gov/certifications.jsonl --ledger build_gov/ledger.jsonl --tags build_gov/tags.jsonl --out build_gov/view.jsonl

# 4) 품질 관문(기계 인용 대조 실패율·감사 해악/오답 비율·비어 있지 않은 장부) 통과 시 ACTIVE 원자적 승격
python3 -m governance.certify promote --build build_gov --versions build_gov/versions

# 5) 방금 만든 우리 원장으로 검색 (MCP로 열 때도 --versions 에 같은 경로를 준다)
python3 -m governance.serve search "영업 신고" --versions build_gov/versions

# 6) 통합 읽기 전용 MCP 서버 기동 (저장소의 기본 예시 장부)
python3 -m governance.serve mcp --versions data/governance/versions --include-repo-data
```

## 감사 판정자 고르기
`audit/yesno.py`의 판정 모델은 환경변수로 고른다: `AUDIT_JUDGE=gemini|claude|solar`와 그 키(`GEMINI_API_KEY`·`ANTHROPIC_API_KEY`·`UPSTAGE_API_KEY`). 비우면 키가 있는 첫 판정자를 쓰고, 키가 없으면 어떤 변수가 필요한지 알리고 멈춘다. 자세한 내용은 [JUDGES.md](JUDGES.md).

## 태그 묶음의 검색 명령과 도구 (`governance/serve.py`)
`governance.serve`는 기본 장부(`data/governance/`), 로컬 27대 승격 기준본(`runs/canonical/`)과 사용자 기준본을 함께 읽는다. MCP 서버는 README의 원문 검색 도구와 같은 서버다(`mcp/server.py`는 하위 호환용).

```sh
# AutoRAG 2.0 4계층 초경량 팩트카드 검색 (기본: 보도자료 숨김 · 조례 지역 격리 · 토큰 예산 1200)
# 아래 예시는 저장소에 든 작은 예시 정본을 붙였다. 로컬에 runs/canonical/을 갖췄다면 --canonical-root 부분을 뺀다.
# 기대 결과: 영업정지 감경 기준과 과태료 카드. query는 같은 내용을 JSON으로 준다
python3 -m governance.serve --canonical-root examples/sample_canonical search "식품위생법 영업정지 과태료"
python3 -m governance.serve --canonical-root examples/sample_canonical query "식품위생법 영업정지 과태료" --max-tokens 900

# 조례·지자체 항목 조회(지역 명시 시에만 일치 지역 노출)
# 기대 결과: 첫 명령은 천안시 조례의 '택시' 뜻이 맨 앞. 둘째 명령은 지역이 없어 0건과 '[지역 안내]'가 나오면 정상
python3 -m governance.serve --canonical-root examples/sample_canonical search "대중교통 소외지역 택시" --region "충남 천안시"
python3 -m governance.serve --canonical-root examples/sample_canonical search "대중교통 소외지역 택시"

# Tier 4 비규범 보도자료 별도 구획 명시 포함 & Tier 3 법제처 해석례 직접 조회
# 기대 결과: '보도자료=포함' 표시. 보도자료 원문은 저장소에 없어 Tier 4 카드는 로컬 정본이 있을 때만 나온다
python3 -m governance.serve search "영업정지 과태료 감경" --include-context --max-tokens 900
# 기대 결과: results에 법제처 해석례 1건 이상(예시 정본을 빼면 빈 목록이 정상)
python3 -m governance.serve --canonical-root examples/sample_canonical interp --law-key "LAW:001805/제37조"
python3 -m governance.serve canonical-status    # 27대 정본 + 커스텀 정본 적재/폴백 상태 확인

# 통합 MCP 서버 기동 (커스텀 정본 폴더 추가 시 --canonical-dir <경로> 병용 가능)
python3 -m governance.serve mcp --versions data/governance/versions --include-repo-data
pytest -q                                     # 전체 테스트 스위트 실행
```

| 통합 MCP 도구 (`governance.serve`) | 하는 일 |
|---|---|
| `search_4tier` | AutoRAG 2.0 4계층 권위 순서(Tier 1→2→3, 선택적 별도 Tier 4) 초경량 팩트카드 통합 조회(지역 격리·토큰 예산 엄수) |
| `search` | 기본 원장 SQLite FTS5 하이브리드 검색 + 세션별 `[eN]` 근거 ID 발급(기관 공식 답변 우선, 기각·구판정 제외) |
| `search_interp` / `lookup_interp_by_law` | Tier 3 행정청 유권해석층(`expc_holding_v20`) 검색 및 법령/조문 키 양방향 조회(`[법제처해석 …]` / `[부처1차해석 …]`) |
| `canonical_status` | 27대 승격 정본 + 사용자 커스텀 정본 적재 현황 및 클린 클론 폴백 모드(`full`/`partial`/`fallback_base_only`) 확인 |
| `check_answerable` | 답변 전 인증 태그 유무·자동 검증·충돌·회신 대기 여부 사전 판별. `search_required`가 나오면 `search_4tier`로 이어서 찾는다 |
| `get_evidence` | 불변 단위 키(`LAW:...`, `G24:...`)의 원문 전문·출처·해시 조회 |
| `graph_neighbors` / `graph_shortest_path` / `graph_god_nodes` | 3단계 신뢰도(`CERTIFIED`/`EXTRACTED`/`INFERRED`) 기반 법령↔제도↔서류↔기관 연계 탐색 |
| `search_digests` / `get_digest` | LLM Wiki 승격 digest(`reviewed`/`certified_g`) 규범층 분리 조회 |
| `search_press_context` / `get_press_context` | Tier 4 비구속 보도자료 보충 설명 전용 격리 조회(`[eN]` 법적 근거 인용 불가) |

## 기본 장부 (`data/governance/`)

태그 기능을 바로 돌려 볼 수 있게 `examples/`의 음식점 관련 법령 조문과 태깅 결과로 만든 작은 예시다. 법령 원문은 국가법령정보센터에서 왔다. 기관 답변은 들어 있지 않다.

- `ledger.jsonl` 조문 원문, `tags.jsonl` 뽑은 값, `checks.jsonl` 원문 대조 결과, `view.jsonl` 이를 합친 상태표, `certifications.jsonl` 사람이나 기관의 확인 기록(비어 있음). 칸 설명은 [`governance/README.md`](../governance/README.md)에 있다.
- `canonical_manifest.json`은 작성자 PC에 있는 큰 기준본의 건수와 검사 기록이다. 기준본 자체는 들어 있지 않다.
- 기관이 가진 공식 답변은 이 장부가 아니라 [표로 넣는 것](../README.md#4-기관이-가진-공식-답변-선택)이 쉽다.

이 자료는 **정본이 아니다.** 법령의 정본은 관보이며, 현행 원문은 [국가법령정보센터](https://www.law.go.kr)에서 확인한다.

## 재현
키는 환경변수로만 받고, 값을 출력하지 않는다.

```sh
python3 tag/test_schematag.py                  # 시험 (키·네트워크 불필요)
python3 -m unittest tag/test_lanes.py audit/test_judges.py
python3 -m unittest discover -s mcp/tests
export OG_API_KEY=...                          # OpenGateway (추출)
export JEV_API_KEY=...                         # Jev 일치 점수
python3 tag/schematag.py --schema schemas/restaurant.json --rows examples/restaurant_full_rows.jsonl --out runs/restaurant
```
