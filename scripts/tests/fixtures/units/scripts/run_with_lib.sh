#!/usr/bin/env bash
# fixture: 证明「脚本自带 lib/repo_paths.sh + resolve_repo」即可免 unit env(R1)。
# 只供 scripts/check_unit_repo_env.py 静态读取,永不执行。
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/../lib/repo_paths.sh" || exit 2
resolve_repo "${BASH_SOURCE[0]}"
echo "REPO=$REPO GIT_REPO=$GIT_REPO"
