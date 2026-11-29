#!/usr/bin/env bash
# fixture 占位 lib:仅让 run_with_lib.sh 的 source 路径在静态检查下可读;
# 审计器只读文本,不执行脚本(L50 探针 static-only)。
resolve_repo() { :; }
