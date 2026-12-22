# 처음 하는 태깅 (선택 기능 안내)

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
> 이 안내서는 프로그램을 짜 본 적 없는 분을 위해 썼습니다. 명령은 복사해서 붙여 넣기만 하면 됩니다.

> 키트의 중심은 원문 검색입니다. 처음이면 [10분 시작 가이드](QUICKSTART_NON_DEV.md)를 먼저 보세요. 이 문서는 조문에서 값을 뽑아 표로 정리하려는 분만 보면 됩니다. 태그는 찾기에 꼭 필요하지 않습니다([태그 묶음 안내](TAG_PACK.md)).

## 1. 태깅이 하는 일 (한 문단)

법령·지침·매뉴얼에서 "누가, 어디에, 언제까지, 무엇을 내야 하는지" 같은 내용을 뽑아 표로 정리하고, **뽑은 내용마다 원문 한 줄을 붙여** 컴퓨터가 원문과 글자 단위로 맞춰 봅니다. 맞지 않으면 버리고, 맞는 것만 다음 단계로 넘깁니다. 마지막에는 정리된 내용을 검색하거나 옵시디언(Obsidian) 같은 메모 앱에서 지도처럼 둘러볼 수 있습니다.

## 2. 전체 흐름 (5단계 아키텍처)

이 도구는 다섯 단계가 하나로 이어져 작동합니다(**Auto Ontology → 근거 대조(Citation Guard) → 위키 환류(LLM Wiki) → 지식 지도(Graphify) → 4계층 권위 서빙(AutoRAG 2.0)**).

```
 ① Auto Ontology      ② 근거 대조(Guard)     ③ 위키 환류(Wiki)    ④ 지식 지도(Graphify)   ⑤ 4계층 서빙(AutoRAG 2.0)
 원문·커스텀 스키마 ──▶ 원문 글자 단위 비교 ──▶ 실무 경계사례 메모 ──▶ 법령·제도·기관 연결 ──▶ 1층 공식회신·법령규범
 (누가·어디에·서류)     교차 감사·기준본 승격   검토 통과분만 승격     핵심 허브(God Nodes)     2층 검증 태그(지역 격리)
                          │ 틀리면 자동 차단      (옵시디언 내보내기)                           3층 법제처 해석(참고 딱지)
                                                                                                4층 보도자료(기본 숨김)
```

| 단계 | 일상 언어로 | 빠지면 생기는 일 |
|---|---|---|
| ① Auto Ontology | 내 부처·업무에 맞는 표 양식(스키마 JSON)을 골라 원문에서 칸 값을 뽑습니다 | 매번 프로그램을 새로 짜야 합니다 |
| ② 근거 대조 (Citation Guard) | 칸마다 붙은 원문 한 줄이 실제 원문에 글자 그대로 있는지 컴퓨터가 확인하고, 통과분만 검증 기준본(canonical)으로 올립니다 | 그럴듯하지만 원문에 없는 말(지어낸 인용)이 들어옵니다 |
| ③ 위키 환류 (LLM Wiki) | 질의에 답하며 발견한 경계 사례를 메모로 남겨, 원문 대조를 통과한 것만 승격·공유합니다 | 실무 노하우가 채팅창에 흩어져 사라집니다 |
| ④ 지식 지도 (Graphify) | 법령·조문·정부24 제도·필요 서류·담당 기관을 신뢰도(인증/추출/추정)별로 선으로 잇고 핵심 연결 조문(God Nodes)을 찾습니다 | 연결된 선행 절차나 근거 조문을 놓칩니다 |
| ⑤ 4계층 서빙 (AutoRAG 2.0) | 소관부처 공식 회신 → 검증 태그 → 법제처 해석례 순으로 짧은 요약 카드(AI가 한 번에 읽는 글자 상한인 토큰 예산 안)를 만들어 답합니다 | 보도자료나 다른 지역 조례가 법령처럼 섞여 나옵니다 |

> **용어 주의**: 이 안내서의 `검증 기준본(canonical)`은 저장소 내부 품질 관문을 통과한 데이터 묶음을 뜻하며, **법령의 법적 정본(관보·국가법령정보센터)이 아닙니다.**

## 3. 그럴듯한 쓰레기(워크슬롭)를 막는 4대 안전장치

1. **원문 1줄 대조(`citation_guard`)** — 모든 값에는 원문 인용이 붙어야 하고, 그 인용이 원문에 글자 그대로 있어야 합니다. 없거나 다르면 자동으로 탈락합니다.
2. **4계층 권위 순서와 기관 회신 우선(`certified_g`)** — 답변 근거는 항상 **1층 `[공식회신/법령규범]` → 2층 `[검증태그정본]`(검증 태그 기준본) → 3층 `[법제처해석 Positive/Negative/Conditional]`** 순서로 제시됩니다. 법제처 해석례는 행정청 해석층(비규범)으로 딱지를 붙여 법령·공식 회신을 덮어쓰지 못하게 막습니다.
3. **조례·지자체 지역 격리(`--region`)** — 다른 시·군·구 조례나 지자체 복지 사업이 전국 기준처럼 섞여 나오지 않도록, **지역(`--region "충남 천안시"` 등)을 직접 적었을 때만** 해당 지역 항목이 열립니다.
4. **보도자료 기본 100% 숨김(`--include-context`)** — 보도자료는 배경 설명일 뿐 법적 근거가 아니므로 기본 검색에서는 완전히 숨깁니다. 보도 내용이 필요할 때만 `--include-context`를 붙여 별도 구획으로 따로 봅니다.

**로컬 보관의 보안 강점**: 원문·결과·위키가 모두 내 PC 폴더 안에 파일로 남습니다. 외부 서버에 올리지 않아도 검색·대조·내보내기가 됩니다(태깅 단계에서 모델을 부를 때만 그 모델 서비스로 원문이 갑니다 — 비공개 자료는 로컬 모델을 쓰거나 태깅을 건너뛰세요).

## 4. 10분 따라 하기

### 준비 (1분)
- **저장소 내려받기**: 올려 둔 곳에서 압축 파일(ZIP)을 내려받아 풉니다. Git을 쓴다면 `git clone <저장소 주소>`로 받아도 됩니다. 어느 쪽이든 설치 과정은 없습니다.
- **터미널 열기**: 맥은 "터미널" 앱, 윈도는 "PowerShell"을 엽니다.
- `python3 --version` (윈도는 `python --version`)을 입력해 **3.11 이상**이 나오는지 봅니다. 없으면 [python.org](https://www.python.org)에서 설치합니다.
- 내려받은 폴더로 이동합니다: `cd public-admin-ontology-kit`

> **윈도에서 쓸 때**: 아래 명령의 `python3`를 `python`(안 되면 `py -3`)으로 바꿔 입력합니다. 나머지는 그대로 붙여 넣으면 됩니다. 한국어 윈도의 기본 글자 설정(CP949)에서도 결과가 깨지지 않도록 입출력을 UTF-8로 맞춰 두었습니다. 파일로 저장한 결과(`> 결과.txt`)는 PowerShell 7에서 여는 것이 안전합니다. 이 명령들은 맥에서 한국어 윈도 글자 설정을 흉내 내 시험했고, **실제 윈도 PC에서는 아직 돌려 보지 못했습니다.**

### 1단계: API 키 없이 바로 체험하기 — 4계층 권위 검색 & AI 도우미 연결 (1분, $0)
모델 API 키가 없어도 저장소에 든 작은 예시 장부로 **지금 당장** 검색해 볼 수 있습니다.
```sh
# 1) 터미널에서 바로 4계층 팩트카드 검색 (기본: 보도자료 숨김 · 조례 지역 격리 · 토큰 예산 1200)
#    이렇게 나오면 정상: 맨 앞에 식품위생법 제39조의 영업 승계 신고 카드
python3 -m governance.serve search "영업자 지위 승계 신고 기한"

# 2) 특정 지역 조례까지 함께 보기 (--region을 적었을 때만 그 지역이 나옴). 저장소에 든 작은 예시 정본을 붙입니다
#    이렇게 나오면 정상: 천안시 조례에서 정한 '택시'의 뜻이 맨 앞. --region을 빼고 다시 하면 0건이 정상
python3 -m governance.serve --canonical-root examples/sample_canonical search "대중교통 소외지역 택시" --region "충남 천안시"

# 3) 보도자료 배경 설명까지 별도 구획으로 같이 보기
#    이렇게 나오면 정상: '보도자료=포함' 표시(보도자료 원문은 저장소에 없어 카드는 나오지 않음)
python3 -m governance.serve search "영업정지 과태료 감경" --include-context --max-tokens 900

# 4) 내 PC에 적재된 검증 기준본 상태 확인 (대용량 로컬 DB가 없는 새 PC에서도 오류 없이 자동 동작)
#    이렇게 나오면 정상: 새 PC에서는 "mode": "fallback_base_only"
python3 -m governance.serve canonical-status

# 5) AI 도우미(Claude 데스크톱 등)와 연결하는 표준 창구(MCP: Model Context Protocol) 열기
#    이렇게 나오면 정상: 아무 글자 없이 기다립니다. AI 도우미가 부르는 창구라서 그렇고, Ctrl+C로 끝냅니다
python3 -m governance.serve mcp --versions data/governance/versions --include-repo-data
```
방금 저장소만 새로 내려받은 PC(`runs/canonical/` 폴더가 없는 상태)에서도 위 명령은 오류 없이 기본 예시 장부(`data/governance/`)만으로 작동합니다. 내가 직접 만든 커스텀 기준본 폴더가 있다면 `--canonical-dir 내기준본폴더`만 덧붙이면 2층으로 바로 합쳐져 검색됩니다.

### 2단계: 내 원문 준비하기 (2분)
부처 지침·매뉴얼·법령 조문을 한 줄에 한 조문씩 `내자료.jsonl`로 만듭니다. 형식 예는 저장소의 예제 첫 줄을 확인하세요.

```sh
# macOS / Linux / Windows PowerShell 공통 (첫 줄 보기)
python3 -c "print(open('examples/restaurant_full_rows.jsonl', encoding='utf-8').readline().strip())"
```

엑셀에서 열 이름을 `id`, `law`, `art`, `text`로 두고 `UTF-8 CSV`(`내자료.csv`)로 저장했다면 아래 한 줄로 바로 `내자료.jsonl`로 바꿀 수 있습니다.
```sh
python3 -c "import csv,json; rows=csv.DictReader(open('내자료.csv',encoding='utf-8-sig')); open('내자료.jsonl','w',encoding='utf-8').writelines(json.dumps(r,ensure_ascii=False)+'\n' for r in rows)"
```

### 3단계: 태깅 (3분, 모델 API 키 필요 — 키가 없으면 건너뛰기 가능)
```sh
# macOS / Linux:
export OG_API_KEY=발급받은키          # 키는 화면·파일에 남기지 마세요
# Windows PowerShell이라면 대신:
# $env:OG_API_KEY="발급받은키"

python3 tag/schematag.py --schema schemas/apply_duty_v03.json --rows 내자료.jsonl --out runs/my_first --no-jev
```
키가 없거나 비공개 자료라면 이 단계를 건너뛰고 저장소에 들어 있는 예제 결과(`examples/restaurant_repro/results.jsonl`)로 바로 4단계를 체험할 수 있습니다.

### 4단계: 근거 대조와 상태표 만들기 (2분, $0)
```sh
# 3단계를 직접 돌린 경우 (schematag.py는 results.jsonl을 생성합니다):
python3 -m governance.ingest schematag --rows 내자료.jsonl --results runs/my_first/results.jsonl --category apply_duty --out-dir runs/my_gov --run-status

# API 키 없이 예제 데이터로 바로 체험하는 경우:
python3 -m governance.ingest schematag --rows examples/restaurant_full_rows.jsonl --results examples/restaurant_repro/results.jsonl --category restaurant --out-dir runs/my_gov --run-status
```
`runs/my_gov/view.jsonl`의 `state` 칸을 보면 됩니다: `checked`(대조 통과) · `draft`(초안, 쓰지 말 것) · `rejected`(탈락).

### 5단계: 옵시디언 지식 지도로 보기 (1분, $0)
```sh
python3 -m governance.digest_loop export-obsidian --out 내위키 --governance data/governance
```
옵시디언에서 "폴더를 보관함으로 열기"로 `내위키`를 엽니다. 그래프 보기에서 조문 ↔ 기준본 ↔ 메모가 선으로 이어진 지도가 보입니다. 태그(`#certified_g`, `#digest`, `#draft`)로 걸러 볼 수 있습니다.

승격 정본(`runs/canonical`, 종류와 건수는 `data/governance/canonical_manifest.json`)이 있는 PC에서는 **필요한 법령만** 골라 법령 중심 위키를 만듭니다(전체를 한 번에 내보내지 않음). 새 PC에서도 아래 두 명령은 그대로 되고, 화면에 각각 `"laws": 2`가 찍힙니다:
```sh
# 법령 지정(여러 번), 주제어, 태그가 많은 상위 N개 — 하나 이상 고릅니다(아무것도 안 주면 상위 10개)
python3 -m governance.digest_loop export-obsidian --out 내위키 --law 식품위생법 --law '식품위생법 시행규칙'
python3 -m governance.digest_loop export-obsidian --out 내위키 --query 식품위생 --top-laws 5
# 보도자료(비규범)까지 붙이려면 --include-press
```
법령 노트 하나에 권위 순서대로 구획이 나뉩니다: `## 1. 공식 회신·규범 확정 (Tier 1)` → `## 2. 검증된 절차·의무·벌칙·서식·위임 (Tier 2)`(용어정의·인허가 요건·하위 행정규칙·별지서식·민원 링크 포함) → `## 3. 행정청 법령해석례 [비규범 참고] (Tier 3)` → (옵션) `## 4. 보도자료`. 기관 회신을 기다리거나 아직 초안인 태그는 `## 5. 미확정`에 따로 모읍니다(근거로 쓰지 마세요). 해석례·보도자료 노트에는 `[비규범]` 배지가 붙어 규범 근거와 섞이지 않습니다. 빈 구획은 쓰지 않고, 첫 화면은 목차 노트 `_INDEX.md`입니다. `runs/`가 없는 PC에서는 `data/governance`만으로 같은 모양의 위키가 나옵니다. 다만 기본 장부에 있는 법령만 고를 수 있습니다. 없는 법령을 적으면 `고른 법령이 0건`이라고 알리고 멈춥니다.

## 5. 일하면서 알게 된 것 되돌려 넣기 (환류)

질문에 답하다가 "이런 경계 사례가 자주 나온다" 싶으면 메모(digest)로 남깁니다. 메모는 처음에 **초안(draft)** 으로만 저장되고, 원문 한 줄이 붙어 있고 대조를 통과해야만 검토자가 승격할 수 있습니다. `--source-key`에는 `data/governance/ledger.jsonl`의 `unit_key` 값(예: `LAW:001805/제39조/제3항`)을, `--quote`에는 그 조문에서 그대로 옮긴 한 줄을 적습니다. 첫 명령이 `DG-`로 시작하는 번호를 알려 주면 둘째 명령의 `DG-xxxxxxxxxx` 자리에 넣습니다.

```sh
python3 -m governance.digest_loop submit --store runs/digests.jsonl --ledger data/governance/ledger.jsonl --title '식당을 물려받으면 언제까지 알리나' --body '자주 나오는 질문. 영업자 지위 승계 신고 기한.' --source-key 'LAW:001805/제39조/제3항' --quote '1개월 이내에 그 사실을'
python3 -m governance.digest_loop promote --store runs/digests.jsonl --ledger data/governance/ledger.jsonl --id DG-xxxxxxxxxx --by 검토자이름
# 승격된 메모는 서빙 검색/MCP에서 규범층([eN])과 분리되어 함께 조회됩니다(초안·기각·보도자료는 자동 차단)
python3 -m governance.serve search '영업자 지위 승계 신고 기한' --versions data/governance/versions --digest-store runs/digests.jsonl
```

승격이 막히는 경우(메모는 초안으로 남음):
- 원문 인용이 없거나, 인용이 원문과 다를 때
- 근거가 보도자료일 때
- `certified_g`로 올리려는데 소관부처 답변 번호가 없을 때

## 6. 자주 묻는 것
- **결과를 그대로 믿어도 되나요?** 아니요. 검증 기준본도 원문 대조와 검토를 거친 실험 결과일 뿐 법적 효력이 없습니다. 최종 확인은 국가법령정보센터 원문과 소관부처 회신으로 합니다.
- **우리 부처 내부 지침을 넣어도 되나요?** 로컬 PC 안에서만 쓰면 됩니다. 태깅 단계에서 외부 모델을 부르면 원문이 그 서비스로 가므로, 보안 등급 자료는 외부 모델에 보내지 마세요.
