#!/usr/bin/env bash
# Tag the 218 restaurant clauses with one API key (no Jev key needed; every item is graded 'candidate').
#   OpenGateway:            export OG_API_KEY=...                       (model: og:deepseek/deepseek-v4.1-flash-eco)
#   Upstage Solar:          export UPSTAGE_API_KEY=...                  (model: upstage:solar-mini-4-5)
#   any OpenAI-compatible:  export OPENAI_API_KEY=... [OPENAI_BASE_URL=...] QUICKSTART_MODEL=oai:<model>
set -euo pipefail
cd "$(dirname "$0")/../.."
if [ -n "${QUICKSTART_MODEL:-}" ]; then M="$QUICKSTART_MODEL"
elif [ -n "${OG_API_KEY:-}" ]; then M="og:deepseek/deepseek-v4.1-flash-eco"
elif [ -n "${UPSTAGE_API_KEY:-}" ]; then M="upstage:solar-mini-4-5"
elif [ -n "${OPENAI_API_KEY:-}" ]; then M="oai:${OPENAI_MODEL:-gpt-4o-mini}"
else echo "quickstart: set OG_API_KEY, UPSTAGE_API_KEY, or OPENAI_API_KEY (+ OPENAI_BASE_URL / OPENAI_MODEL)" >&2; exit 2; fi
OUT="${QUICKSTART_OUT:-runs/quickstart}"
python3 tag/schematag.py --schema schemas/restaurant.json --rows examples/restaurant_full_rows.jsonl \
  --out "$OUT" --first "$M" --escalate "$M" --no-jev --par 8 ${QUICKSTART_LIMIT:+--limit "$QUICKSTART_LIMIT"}
python3 - "$OUT" <<'PY'
import json, sys
s = json.load(open(f'{sys.argv[1]}/summary.json', encoding='utf-8'))
print('rows', s['rows'], 'grades', s['grades'], 'tags', s.get('tags'), 'seconds', s.get('seconds'))
PY
