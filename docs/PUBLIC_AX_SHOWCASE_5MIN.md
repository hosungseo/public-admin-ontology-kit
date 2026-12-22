# 5분 체험 (부처·지자체 AX 담당자용)

> 서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
> 결과는 참고용이고 법적 효력이 없습니다.

내려받은 폴더에서 터미널을 열고 아래 세 덩어리를 차례로 붙여 넣습니다. API 키, 추가 설치, 인터넷이 필요 없습니다. 준비물은 Python 3.11 이상입니다(윈도에서는 `python3`를 `python`으로 바꿉니다).

## ① 원문에서 찾기

```sh
python3 -m governance.source_search find "정보공개 청구하면 며칠 안에 결정하나"
python3 -m governance.source_search grep "이의신청" "[0-9]+일" --kind 법령
```

- 첫 번째: 「공공기관의 정보공개에 관한 법률」 제11조(정보공개 여부의 결정)가 목록에 나옵니다.
- 두 번째: 두 조건이 모두 맞는 조문의 **전체 개수**와 목록이 나옵니다. 빠짐없이 모아야 하는 일에 씁니다.

## ② 우리 내규 넣기

예시 내규 폴더(지어낸 규정 2개)를 우리 기관 자료라고 생각하고 색인을 만듭니다.

```sh
python3 -m governance.source_search build --folder examples/source_sample/예시기관 --org "예시기관" --out runs/showcase/index.db
python3 -m governance.source_search find "출장비 부정하게 받으면" --db runs/showcase/index.db
```

- 첫 번째: `규정 2개, 조문 16개`
- 두 번째: `여비지급규정 | 제5조의2 부당 수령의 환수`가 목록에 나옵니다. 우리 내규로 바꾸려면 `--folder`에 txt·md 폴더를 적습니다.

## ③ 근거 검사

에이전트가 답을 쓰면 문장마다 근거를 검사합니다. 아래 명령은 같은 조문을 읽고 쓴 두 문장을 검사합니다. 하나는 바르고, 하나는 기한을 14일에서 30일로 잘못 적었습니다.

```sh
python3 examples/showcase/check_answer.py
```

- `통과`: 출장자는 출장을 마친 날부터 14일 이내에 정산을 신청하여야 한다.
- `문제`: 30일로 적은 문장. `근거에 없는 숫자: 30일`

이 검사는 낱말·숫자·조 번호·부정 표현만 기계로 견줍니다. 통과가 정답이라는 뜻은 아닙니다.

## 다음

- 우리 내규와 법령을 넣는 법: [10분 시작 가이드](QUICKSTART_NON_DEV.md)
- 에이전트 연결(MCP), 시험 결과와 한계: [README](../README.md)
- 조문에서 값을 뽑아 표로 정리하는 선택 기능: [태그 묶음 안내](TAG_PACK.md)
