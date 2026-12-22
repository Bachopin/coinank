#!/bin/bash
# Linux 服务器每日运行脚本：生成清算图并同步到 Notion

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -d ".venv" ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
fi

mkdir -p logs

RUN_LOG="logs/run.log"
TEMP_OUTPUT_FILE="$(mktemp)"

cleanup_temp_file() {
    rm -f "$TEMP_OUTPUT_FILE"
}
trap cleanup_temp_file EXIT

echo "=== 开始运行 $(date '+%Y-%m-%d %H:%M:%S') ===" >> "$RUN_LOG"

if python3 main.py > "$TEMP_OUTPUT_FILE" 2>&1; then
    EXIT_CODE=0
else
    EXIT_CODE=$?
    {
        echo "--- 详细输出开始 ---"
        cat "$TEMP_OUTPUT_FILE"
        echo "--- 详细输出结束 ---"
    } >> "$RUN_LOG"
fi

echo "=== 运行结束 $(date '+%Y-%m-%d %H:%M:%S')，退出码: $EXIT_CODE ===" >> "$RUN_LOG"
exit "$EXIT_CODE"
