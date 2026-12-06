# Образ песочницы «chebubryator3000» (ADR-0015): один Linux-образ на Windows и Linux.
# Внутри — pwsh (PowerShell 7+), bash и zsh: инструмент shell получает одинаковый контракт результата на любом хосте.
# Сборка: chebubryator3000 sandbox build   (или: docker build -f docker/sandbox.Dockerfile -t chebubryator3000-sandbox:latest docker)

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONIOENCODING=utf-8

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash zsh git curl wget ca-certificates gnupg jq ripgrep tree less procps \
        python3 python3-venv python3-pip make cmake gcc g++ libc6-dev tar zip unzip xz-utils bzip2 \
        openssh-client sqlite3 file findutils util-linux \
    && rm -rf /var/lib/apt/lists/*

# PowerShell 7+ из репозитория Microsoft
RUN set -eux; \
    install -d -m 0755 /usr/share/keyrings; \
    curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft.gpg; \
    echo "deb [signed-by=/usr/share/keyrings/microsoft.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" > /etc/apt/sources.list.d/microsoft.list; \
    apt-get update && apt-get install -y --no-install-recommends powershell; \
    rm -rf /var/lib/apt/lists/*; \
    pwsh -NoLogo -NoProfile -Command '$PSVersionTable.PSVersion.ToString()' | grep -E '^7\.'

# Непривилегированный пользователь по умолчанию; ядро при запуске подставляет uid/gid хоста (Linux)
RUN useradd --create-home --uid 1000 --shell /bin/bash chebubryator3000 \
    && mkdir -p /workspace /tmp/home && chmod 1777 /tmp && chmod 0777 /workspace /tmp/home
WORKDIR /workspace

# Сеть по умолчанию выключена ядром (--network none); env внутри строит ядро — без секретов хоста
CMD ["bash"]
