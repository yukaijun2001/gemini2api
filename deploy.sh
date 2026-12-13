#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '错误：%s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
用法：./deploy.sh [--show-key]
  无参数      拉取当前分支的上游代码，构建并启动 Docker 服务。
  --show-key  在服务器终端查看首次部署自动生成的登录密钥。

要求：Git、运行中的 Docker、Docker Compose v2.24.4+。
EOF
}

main() {
    [[ $# -le 1 ]] || fail '参数过多，请运行 ./deploy.sh --help。'
    case "${1:-}" in
        -h|--help) usage; return ;;
        ''|--show-key) ;;
        *) fail "未知参数：$1" ;;
    esac

    local root upstream status revision upstream_revision
    root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
    cd -- "$root"
    # 部署版包含账号级 Playwright worker；本地开发 compose 不会被改变。
    local -a compose=(docker compose -f docker-compose.yml -f docker-compose.deploy.yml)

    command -v docker >/dev/null || fail '未找到 Docker。'
    docker compose version >/dev/null || fail '需要 Docker Compose v2.24.4 或更新版本。'
    docker info >/dev/null || fail '无法连接 Docker daemon，请检查服务状态和当前用户的权限。'

    if [[ "${1:-}" == --show-key ]]; then
        # An existing .env (common on upgraded servers) wins over the
        # auto-generated bootstrap key; print the key that is actually active.
        if [[ -f .env ]]; then
            local env_key
            env_key=$(sed -n 's/^API_KEY=//p' .env | tail -n 1 | tr -d '\r' |
                sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
            if [[ -n "$env_key" ]]; then
                printf '%s\n' "$env_key"
                return
            fi
        fi
        "${compose[@]}" exec -T --user appuser gemini2api cat /app/data/.bootstrap-api-key ||
            fail '未能读取自动生成的密钥。旧部署如已配置 ADMIN_API_KEY 或 API_KEY，请使用原密钥。'
        return
    fi

    command -v git >/dev/null || fail '未找到 Git。'
    git symbolic-ref --quiet HEAD >/dev/null || fail '请在已检出的 Git 分支上运行脚本。'
    upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null) ||
        fail '当前分支未跟踪上游分支，请设置 upstream 后再运行。'
    status=$(git status --porcelain) || fail '无法检查 Git 工作区。'
    [[ -z "$status" ]] || fail 'Git 工作区有未提交的改动；请先处理，脚本不会覆盖本地文件。'

    printf '拉取 %s 的最新代码…\n' "$upstream"
    git pull --ff-only --no-rebase || fail '无法快进更新当前分支，未启动构建。'
    revision=$(git rev-parse HEAD)
    upstream_revision=$(git rev-parse '@{upstream}')
    [[ "$revision" == "$upstream_revision" ]] || fail '当前分支有未推送的提交，未启动构建。'

    "${compose[@]}" config --quiet || fail 'Compose 配置无效，请确认已安装 Compose v2.24.4+。'
    # Bind-mounted state dirs: create them before Compose so Docker does not
    # create root-owned directories that the unprivileged workers cannot write.
    mkdir -p data/browser_states data/cookies
    printf '构建镜像（%s）…\n' "${revision:0:12}"
    "${compose[@]}" build browser-worker gemini2api || fail '镜像构建失败，未替换正在运行的容器。'

    printf '启动服务，等待 /health 健康检查…\n'
    if ! "${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 300 browser-worker gemini2api; then
        "${compose[@]}" ps --all gemini2api browser-worker >&2 || true
        "${compose[@]}" logs --tail=80 browser-worker >&2 || true
        printf '查看日志：docker compose -f docker-compose.yml -f docker-compose.deploy.yml logs --tail=100 gemini2api\n' >&2
        fail '启动失败或健康检查未通过。'
    fi

    printf '部署完成：%s\n管理面板：http://服务器IP:10006/\n' "${revision:0:12}"
    printf '首次登录未配置密钥时，在服务器运行 ./deploy.sh --show-key 查看自动生成的密钥。\n'
}

main "$@"
