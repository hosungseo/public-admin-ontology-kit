"""공공행정온톨로지키트 거버넌스·검증·서빙·그래프 계층 (v3).

구성:
- citation_guard: 기계 근거 대조(근-1~4) + 항·호·목/정부24 근거 장부 + 인용 칸 받침 가드
- certify: 외부 append-only 인증 장부 + 회-1(소관부처 회신 우선) + 원자적 ACTIVE 승격
- graph: Graphify 패턴 결정론적 지식 그래프(3단계 신뢰도, Louvain 커뮤니티, God Nodes, 최단 경로)
- press_ingest: 보도자료(gov-press-md) 비구속 context_only(PRESS:<news_item_id>/<loc>) 수집·정규화·FTS5 적재
- serve: SQLite FTS5 하이브리드 색인 + 인증 우선 서빙 + check_answerable + 초저토큰 그래프·보충 컨텍스트 MCP

서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
"""

__version__ = "3.0.0"
DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"
