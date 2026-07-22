#!/usr/bin/env bash
# comment-new-issues.sh — Auto-comment on issues opened in the last 24 hours
# Called by .github/workflows/daily-triage.yml

set -euo pipefail

NEW_ISSUES=$(gh issue list --state open --json number,title,createdAt --limit 20 2>/dev/null | python3 -c "
import sys, json, datetime
try:
    issues = json.load(sys.stdin)
    now = datetime.datetime.now(datetime.timezone.utc)
    for i in issues:
        created = datetime.datetime.fromisoformat(i['createdAt'].replace('Z', '+00:00'))
        if (now - created).total_seconds() < 86400:
            print(i['number'])
except:
    pass
" 2>/dev/null || true)

if [[ -z "$NEW_ISSUES" ]]; then
    echo "No new issues to comment on"
    exit 0
fi

DATE_SHORT=$(date -u +%Y-%m-%d)
COMMENT="## Loop Triage — ${DATE_SHORT}

**Status**: Received, pending local harness review
**Next**: Will be triaged by the local harness on next run

---
*Auto-comment by Deploy Daily Triage (L1)*"

for num in $NEW_ISSUES; do
    echo "Commenting on issue #${num}..."
    gh issue comment "$num" --body "$COMMENT" 2>/dev/null || echo "  Failed to comment on #${num}"
done
