FROM docker.m.daocloud.io/library/node:22-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# 切换国内 apt 源（群晖环境加速构建）
RUN sed -i "s|deb.debian.org|mirrors.aliyun.com|g; s|security.debian.org|mirrors.aliyun.com|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates \
       curl \
       git \
       jq \
       openssh-client \
       procps \
       python3 \
       python3-pip \
       python3-venv \
       ripgrep \
       tmux \
       tzdata \
       vim \
    && rm -rf /var/lib/apt/lists/*

# 安装 Codex CLI（其他 CLI 如 Antigravity / CodeBuddy 可挂载至持久化 /root/.local/bin）
RUN npm install -g @openai/codex --registry=https://registry.npmmirror.com \
    || npm install -g @openai/codex

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
