#!/usr/bin/env bash
# 一键验收：单元测试 + 15 万性能/内存基准
set -euo pipefail
cd "$(dirname "$0")"

echo "== 单元/属性测试 =="
python3 -m unittest discover -s tests -v

echo
echo "== 15 万台账性能与内存基准（双引擎） =="
python3 scripts/benchmark.py
