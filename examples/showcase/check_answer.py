#!/usr/bin/env python3
"""Read one article through the MCP tools, then check a right and a wrong sentence that cite it."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from governance import citation_guard, serve, source_search  # noqa: E402

citation_guard.use_utf8_stdio()
rows = source_search.sample_rows(ROOT / source_search.SAMPLE_DIR)
index = serve.FTSIndex(versions_dir=ROOT / serve.DEFAULT_VERSIONS_DIR)
app = serve.MCPApp(index)
app.use_source(source_search.SourceIndex(rows=rows, label="예시 자료"))

hit = app.call_tool("find_articles", {"query": "출장 결과의 정산", "n": 1})["hits"][0]
article = app.call_tool("read_articles", {"ids": [hit["id"]]})["articles"][0]
print(f"읽은 조문 [{article['ref']}] {article['name']} {article['art']}\n{article['text']}\n")
answer = "\n".join(f"출장자는 출장을 마친 날부터 {d}일 이내에 정산을 신청하여야 한다 [{article['ref']}]." for d in (14, 30))
for row in app.call_tool("check_citations", {"answer": answer})["report"]:
    print(("통과 " if row["ok"] else "문제 ") + row["sentence"], json.dumps(row["issues"], ensure_ascii=False) if row["issues"] else "")
index.close()
