#!/usr/bin/env bash
# 本地一键复现 CI 检查（禾巷外卖）。
# 与 .github/workflows/ci.yml 步骤一致：mvn -B -DskipTests package → mvn -B test。
# 用法（Windows 上先开 WSL）：bash scripts/ci-local.sh
# 在一次性 Maven 容器里执行，本机无需安装 JDK/Maven；.m2 依赖缓存在具名卷里，第二次跑会快很多。
set -euo pipefail
cd "$(dirname "$0")/.."

M2_CACHE=sky-take-out-maven-cache

echo "== [1/2] 构建门禁：mvn -B -DskipTests package =="
docker run --rm -v "$(pwd)":/repo -w /repo -v "$M2_CACHE":/root/.m2 \
  maven:3.9-eclipse-temurin-17 \
  mvn -q -B -s docker/maven-settings.xml -DskipTests package

echo "== [2/2] 单元测试：mvn -B test（纯 Mockito，不连 MySQL/Redis） =="
docker run --rm -v "$(pwd)":/repo -w /repo -v "$M2_CACHE":/root/.m2 \
  maven:3.9-eclipse-temurin-17 \
  mvn -q -B -s docker/maven-settings.xml test

echo "== CI 本地复现全部通过 =="
